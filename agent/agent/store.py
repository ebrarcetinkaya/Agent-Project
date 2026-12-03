"""Agent'ın kendi veritabanı (agent_db): denetim kaydı, olay günlüğü, onay kuyruğu, sipariş durumu."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

log = logging.getLogger("agent.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
  id        BIGSERIAL PRIMARY KEY,
  ts        TIMESTAMPTZ NOT NULL,
  mode      TEXT NOT NULL,
  event_id  BIGINT,
  kind      TEXT NOT NULL,
  message   TEXT NOT NULL,
  data      JSONB NOT NULL DEFAULT '{}'::jsonb,
  body      TEXT NOT NULL,          -- hash'lenen kanonik metin
  prev_hash TEXT NOT NULL,
  hash      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_event_idx ON audit_log (event_id);

CREATE TABLE IF NOT EXISTS event_log (
  event_id     BIGINT NOT NULL,
  mode         TEXT NOT NULL,
  type         TEXT NOT NULL,
  actor_type   TEXT,
  actor_id     INTEGER,
  actor_role   TEXT,
  subject      TEXT,                -- hız sayımı için: kullanıcı id'si ya da kullanıcı adı
  aggregate_id TEXT,
  event_ts     TIMESTAMPTZ NOT NULL,
  verdict      TEXT,
  reasons      JSONB,
  plan         JSONB,
  outcome      TEXT,
  processed_at TIMESTAMPTZ,
  PRIMARY KEY (event_id, mode)
);
CREATE INDEX IF NOT EXISTS event_log_rate_idx ON event_log (mode, type, subject, event_ts);

CREATE TABLE IF NOT EXISTS approvals (
  id          BIGSERIAL PRIMARY KEY,
  kind        TEXT NOT NULL,
  ref         TEXT NOT NULL,
  event_id    BIGINT,
  status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
  summary     TEXT NOT NULL,
  details     JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  resolved_at TIMESTAMPTZ,
  resolved_by TEXT,
  UNIQUE (kind, ref)
);

-- Pano: karar ve uygulama durumu (eski kurulumlarda kolonlar sonradan eklenir)
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS decision TEXT;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS action_state TEXT;     -- queued | done | skipped | failed
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS action_result TEXT;

CREATE TABLE IF NOT EXISTS order_state (
  order_id   INTEGER PRIMARY KEY,
  status     TEXT NOT NULL CHECK (status IN ('processing','completed','held','rejected','cancelled','failed')),
  steps      JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS event_attempts (
  event_id    BIGINT PRIMARY KEY,
  attempts    INTEGER NOT NULL DEFAULT 0,
  last_error  TEXT,
  next_try_at TIMESTAMPTZ
);

-- Agent'ın bildiği "son kabul edilmiş" fiyat. Hatalı bir fiyatı başkası düzeltirse, düzeltme "sıçrama" sanılmasın diye.
CREATE TABLE IF NOT EXISTS price_baseline (
  mode        TEXT NOT NULL,
  product_id  INTEGER NOT NULL,
  price_cents INTEGER NOT NULL,
  PRIMARY KEY (mode, product_id)
);

CREATE TABLE IF NOT EXISTS agent_cursor (
  mode          TEXT PRIMARY KEY,
  last_event_id BIGINT NOT NULL DEFAULT 0
);
"""


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _parse_ts(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Store:
    def __init__(self, dsn: str, wait_s: float = 60.0):
        self.dsn = dsn
        self.conn: psycopg.Connection | None = None
        deadline = time.monotonic() + wait_s
        while True:
            try:
                self._connect()
                break
            except psycopg.OperationalError as e:
                if time.monotonic() > deadline:
                    raise
                log.warning("agent_db hazır değil, bekleniyor: %s", e)
                time.sleep(2)
        self.conn.execute(SCHEMA)

    def _connect(self) -> None:
        self.conn = psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)

    def _run(self, fn):
        """Bağlantı koptuysa bir kez yeniden bağlanıp dener."""
        try:
            return fn(self.conn)
        except psycopg.OperationalError:
            self._connect()
            return fn(self.conn)

    def q(self, sql: str, params: tuple | list = ()) -> list[dict]:
        return self._run(lambda c: c.execute(sql, params).fetchall())

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        return self._run(lambda c: c.execute(sql, params).fetchone())

    def x(self, sql: str, params: tuple | list = ()) -> None:
        self._run(lambda c: c.execute(sql, params))

    # ---------- denetim kaydı (hash zinciri) ----------

    def audit(self, mode: str, kind: str, message: str, event_id: int | None = None, data: dict | None = None) -> None:
        data = data or {}
        ts = datetime.now(timezone.utc)

        def work(c: psycopg.Connection):
            with c.transaction():
                c.execute("SELECT pg_advisory_xact_lock(727001)")
                last = c.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
                prev = last["hash"] if last else "GENESIS"
                body = canonical({"ts": ts.isoformat(), "mode": mode, "event_id": event_id,
                                  "kind": kind, "message": message, "data": data})
                h = hashlib.sha256((prev + body).encode()).hexdigest()
                c.execute(
                    "INSERT INTO audit_log (ts, mode, event_id, kind, message, data, body, prev_hash, hash) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (ts, mode, event_id, kind, message, Jsonb(data), body, prev, h),
                )
        self._run(work)

    def verify_audit(self) -> tuple[bool, int, str]:
        """(sağlam mı, kontrol edilen satır, açıklama). Zincirde herhangi bir değişiklik/silme yakalanır."""
        prev = "GENESIS"
        n = 0
        for row in self.q("SELECT id, mode, event_id, kind, message, body, prev_hash, hash FROM audit_log ORDER BY id"):
            n += 1
            if row["prev_hash"] != prev:
                return False, n, f"zincir koptu (id={row['id']}): önceki satır silinmiş ya da değiştirilmiş"
            if hashlib.sha256((row["prev_hash"] + row["body"]).encode()).hexdigest() != row["hash"]:
                return False, n, f"içerik değiştirilmiş (id={row['id']})"
            b = json.loads(row["body"])
            if (b["kind"], b["message"], b["event_id"], b["mode"]) != (row["kind"], row["message"], row["event_id"], row["mode"]):
                return False, n, f"sütunlar içerikle uyuşmuyor (id={row['id']})"
            prev = row["hash"]
        return True, n, "zincir sağlam"

    # ---------- olay günlüğü ----------

    def log_event(self, mode: str, ev: dict) -> None:
        actor_id = ev.get("actor_id")
        payload = ev.get("payload") or {}
        subject = str(payload["username"]) if ev["type"] == "auth.login_failed" and "username" in payload \
            else (str(actor_id) if actor_id is not None else None)
        self.x(
            "INSERT INTO event_log (event_id, mode, type, actor_type, actor_id, actor_role, subject, aggregate_id, event_ts) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (event_id, mode) DO NOTHING",
            (ev["id"], mode, ev["type"], ev.get("actor_type"), actor_id, ev.get("actor_role"),
             subject, ev.get("aggregate_id"), _parse_ts(ev["created_at"])),
        )

    def set_verdict(self, mode: str, event_id: int, verdict: str, reasons: list, plan: list) -> None:
        self.x("UPDATE event_log SET verdict=%s, reasons=%s, plan=%s WHERE event_id=%s AND mode=%s",
               (verdict, Jsonb(reasons), Jsonb(plan), event_id, mode))

    def set_outcome(self, mode: str, event_id: int, outcome: str) -> None:
        self.x("UPDATE event_log SET outcome=%s, processed_at=now() WHERE event_id=%s AND mode=%s",
               (outcome, event_id, mode))

    def count_events(self, mode: str, type_: str, subject: str | None, ts: str | datetime, window_s: int) -> int:
        """Aynı konu (kullanıcı) için son 'window_s' saniyedeki olay sayısı (bu olay dahil). Olayın kendi zamanına göre."""
        if subject is None:
            return 0
        t = _parse_ts(ts)
        row = self.one(
            "SELECT count(*)::int AS n FROM event_log WHERE mode=%s AND type=%s AND subject=%s "
            "AND event_ts <= %s AND event_ts > %s - make_interval(secs => %s)",
            (mode, type_, subject, t, t, window_s),
        )
        return row["n"]

    def has_event(self, mode: str, type_: str, aggregate_id: str) -> bool:
        return self.one("SELECT 1 AS x FROM event_log WHERE mode=%s AND type=%s AND aggregate_id=%s LIMIT 1",
                        (mode, type_, aggregate_id)) is not None

    # ---------- fiyat tabanı ----------

    def get_baseline(self, mode: str, product_id: int) -> int | None:
        row = self.one("SELECT price_cents FROM price_baseline WHERE mode=%s AND product_id=%s", (mode, product_id))
        return row["price_cents"] if row else None

    def set_baseline(self, mode: str, product_id: int, price_cents: int) -> None:
        self.x("INSERT INTO price_baseline (mode, product_id, price_cents) VALUES (%s,%s,%s) "
               "ON CONFLICT (mode, product_id) DO UPDATE SET price_cents = EXCLUDED.price_cents",
               (mode, product_id, price_cents))

    # ---------- imleç ve deneme sayacı ----------

    def get_cursor(self, mode: str) -> int:
        row = self.one("SELECT last_event_id FROM agent_cursor WHERE mode=%s", (mode,))
        return row["last_event_id"] if row else 0

    def set_cursor(self, mode: str, event_id: int) -> None:
        self.x("INSERT INTO agent_cursor (mode, last_event_id) VALUES (%s,%s) "
               "ON CONFLICT (mode) DO UPDATE SET last_event_id = GREATEST(agent_cursor.last_event_id, EXCLUDED.last_event_id)",
               (mode, event_id))

    def waiting(self, event_id: int) -> bool:
        """Başarısız olup geri çekilme (backoff) süresini bekleyen olay mı?"""
        row = self.one("SELECT 1 AS x FROM event_attempts WHERE event_id=%s AND next_try_at > now()", (event_id,))
        return row is not None

    def attempts(self, event_id: int) -> int:
        row = self.one("SELECT attempts FROM event_attempts WHERE event_id=%s", (event_id,))
        return row["attempts"] if row else 0

    def record_failure(self, event_id: int, error: str, backoff_s: float) -> int:
        row = self.one(
            "INSERT INTO event_attempts (event_id, attempts, last_error, next_try_at) "
            "VALUES (%s, 1, %s, now() + make_interval(secs => %s)) "
            "ON CONFLICT (event_id) DO UPDATE SET attempts = event_attempts.attempts + 1, last_error = EXCLUDED.last_error, "
            "next_try_at = EXCLUDED.next_try_at RETURNING attempts",
            (event_id, error[:500], backoff_s),
        )
        return row["attempts"]

    def clear_failure(self, event_id: int) -> None:
        self.x("DELETE FROM event_attempts WHERE event_id=%s", (event_id,))

    # ---------- onay kuyruğu ----------

    def add_approval(self, kind: str, ref: str, event_id: int | None, summary: str, details: dict) -> bool:
        """Aynı (kind, ref) için tekrar kayıt açmaz. Yeni açıldıysa True."""
        row = self.one(
            "INSERT INTO approvals (kind, ref, event_id, summary, details) VALUES (%s,%s,%s,%s,%s) "
            "ON CONFLICT (kind, ref) DO NOTHING RETURNING id",
            (kind, ref, event_id, summary[:500], Jsonb(details)),
        )
        return row is not None

    def approvals(self, status: str | None = "pending") -> list[dict]:
        if status:
            return self.q("SELECT * FROM approvals WHERE status=%s ORDER BY id", (status,))
        return self.q("SELECT * FROM approvals ORDER BY id")

    def approval(self, approval_id: int) -> dict | None:
        return self.one("SELECT * FROM approvals WHERE id=%s", (approval_id,))

    def request_resolution(self, approval_id: int, decision: str, by: str) -> bool:
        """Panodan gelen karar: sadece KUYRUĞA yazar (denetim kaydına yazmaz, işlem yapmaz). Bekleyen kayıt için bir kez geçerli."""
        status = "rejected" if decision == "reject" else "approved"
        row = self.one(
            "UPDATE approvals SET status=%s, decision=%s, resolved_by=%s, resolved_at=now(), action_state='queued' "
            "WHERE id=%s AND status='pending' RETURNING id", (status, decision, by[:60], approval_id))
        return row is not None

    def retry_resolution(self, approval_id: int) -> bool:
        row = self.one("UPDATE approvals SET action_state='queued', action_result=NULL "
                       "WHERE id=%s AND action_state='failed' RETURNING id", (approval_id,))
        return row is not None

    def queued_resolutions(self, limit: int = 20) -> list[dict]:
        return self.q("SELECT * FROM approvals WHERE action_state='queued' ORDER BY id LIMIT %s", (limit,))

    def finish_resolution(self, approval_id: int, state: str, result: str) -> None:
        self.x("UPDATE approvals SET action_state=%s, action_result=%s WHERE id=%s", (state, result[:500], approval_id))

    # ---------- yapay zekâ notu (sadece danışmanlık; karar/durum alanlarına dokunmaz) ----------

    def ai_candidate(self) -> dict | None:
        """Notu henüz olmayan en yeni bekleyen kayıt (yeni olan insanın önüne önce gelir)."""
        return self.one("SELECT * FROM approvals WHERE status='pending' AND kind IN ('review','security_alert') "
                        "AND NOT (details ? 'ai') ORDER BY id DESC LIMIT 1")

    def set_ai(self, approval_id: int, ai: dict) -> None:
        self.x("UPDATE approvals SET details = jsonb_set(details, '{ai}', %s::jsonb, true) WHERE id=%s", (Jsonb(ai), approval_id))

    def order_history(self, subject: str, before_event_id: int) -> dict:
        """Aynı kullanıcının bu olaydan önceki siparişleri: kaçı sorunsuz işlendi, kaçı insana devredildi."""
        row = self.one(
            "SELECT count(*) FILTER (WHERE outcome='ok')::int AS ok, count(*) FILTER (WHERE verdict='human')::int AS held "
            "FROM event_log WHERE mode=%s AND type='order.created' AND subject=%s AND event_id < %s",
            ("live", subject, before_event_id))
        return {"ok": row["ok"], "held": row["held"]}

    # ---------- sipariş durumu ----------

    def get_order_state(self, order_id: int) -> dict | None:
        return self.one("SELECT order_id, status, steps FROM order_state WHERE order_id=%s", (order_id,))

    def save_order_state(self, order_id: int, status: str, steps: dict) -> None:
        self.x("INSERT INTO order_state (order_id, status, steps) VALUES (%s,%s,%s) "
               "ON CONFLICT (order_id) DO UPDATE SET status=EXCLUDED.status, steps=EXCLUDED.steps, updated_at=now()",
               (order_id, status, Jsonb(steps)))

    def recent_orders(self, statuses: tuple[str, ...], limit: int) -> list[dict]:
        return self.q("SELECT order_id, status, steps FROM order_state WHERE status = ANY(%s) "
                      "ORDER BY updated_at DESC LIMIT %s", (list(statuses), limit))
