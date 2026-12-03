"""Pano: bekleyen onayları gösterir, kararları kuyruğa yazar. Sadece standart kütüphane kullanır.

- Giriş: DASHBOARD_TOKEN (Authorization: Bearer ...). Çerez yok, bu yüzden CSRF riski yok.
- Bu sunucu işlem YAPMAZ ve denetim kaydına yazmaz; kararı kuyruğa koyar. İşlemi agent'ın ana döngüsü uygular.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any

from . import resolutions
from .config import Config
from .store import Store

log = logging.getLogger("agent.dashboard")
MIN_TOKEN_LEN = 16
RE_RESOLVE = re.compile(r"^/api/approvals/(\d+)/(resolve|retry)$")


class Throttle:
    """Çok sayıda yanlış şifre denemesini yavaşlatır (5 dakikada 10 yanlış -> 429)."""
    def __init__(self, limit: int = 10, window: float = 300.0):
        self.limit, self.window, self.fails, self.lock = limit, window, [], threading.Lock()

    def blocked(self) -> bool:
        with self.lock:
            now = time.monotonic()
            self.fails = [t for t in self.fails if now - t < self.window]
            return len(self.fails) >= self.limit

    def fail(self) -> None:
        with self.lock:
            self.fails.append(time.monotonic())


class Dashboard:
    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store, self.throttle = cfg, store, Throttle()
        self.lock = threading.Lock()                     # tek bağlantı: istekler sırayla
        self._audit_cache: tuple[float, Any] = (0.0, None)

    # ---- veri ----
    def summary(self) -> dict:
        s = self.store
        pend = s.q("SELECT kind, count(*)::int n FROM approvals WHERE status='pending' GROUP BY 1 ORDER BY 1")
        queued = s.one("SELECT count(*)::int n FROM approvals WHERE action_state='queued'")["n"]
        failed = s.one("SELECT count(*)::int n FROM approvals WHERE action_state='failed'")["n"]
        orders = {r["status"]: r["n"] for r in s.q("SELECT status, count(*)::int n FROM order_state GROUP BY 1")}
        mode = self.cfg.mode
        events = {r["verdict"] or "-": r["n"] for r in s.q(
            "SELECT verdict, count(*)::int n FROM event_log WHERE mode=%s GROUP BY 1", (mode,))}
        last = s.one("SELECT max(processed_at) t FROM event_log WHERE mode=%s", (mode,))["t"]
        now = time.monotonic()
        if now - self._audit_cache[0] > 60 or self._audit_cache[1] is None:     # zincir taraması pahalı: dakikada bir
            ok, n, msg = s.verify_audit()
            self._audit_cache = (now, {"ok": ok, "rows": n, "message": msg})
        return {"mode": mode, "pending": pend, "pending_total": sum(r["n"] for r in pend), "queued": queued,
                "failed": failed, "llm": {"enabled": self.cfg.llm_enabled, "model": self.cfg.llm_model}, "orders": orders, "events": events,
                "last_processed": last.isoformat() if last else None, "audit": self._audit_cache[1]}

    def approvals(self, scope: str, limit: int) -> list[dict]:
        if scope == "resolved":
            rows = self.store.q("SELECT * FROM approvals WHERE status<>'pending' ORDER BY resolved_at DESC NULLS LAST, id DESC LIMIT %s", (limit,))
        else:
            rows = self.store.q("SELECT * FROM approvals WHERE status='pending' ORDER BY id DESC LIMIT %s", (limit,))
        out = []
        for r in rows:
            out.append({
                "id": r["id"], "kind": r["kind"], "ref": r["ref"], "event_id": r["event_id"], "status": r["status"],
                "summary": r["summary"], "details": r["details"], "created_at": r["created_at"].isoformat(),
                "resolved_at": r["resolved_at"].isoformat() if r["resolved_at"] else None,
                "resolved_by": r["resolved_by"], "decision": r["decision"],
                "action_state": r["action_state"], "action_result": r["action_result"],
                "actions": resolutions.available_actions(r),
                "ai": (r["details"] or {}).get("ai") if isinstance(r["details"], dict) else None,
            })
        return out

    def events(self, limit: int) -> list[dict]:
        rows = self.store.q("SELECT event_id, type, actor_role, aggregate_id, event_ts, verdict, reasons, outcome FROM event_log "
                            "WHERE mode=%s ORDER BY event_id DESC LIMIT %s", (self.cfg.mode, limit))
        for r in rows:
            r["event_ts"] = r["event_ts"].isoformat()
        return rows

    def resolve(self, approval_id: int, decision: str, by: str) -> tuple[int, dict]:
        row = self.store.approval(approval_id)
        if row is None:
            return 404, {"error": "not_found"}
        if row["status"] != "pending":
            return 409, {"error": "already_resolved"}
        if decision not in ("approve", "reject", "ack") or not resolutions.is_allowed(row, decision):
            return 400, {"error": "decision_not_allowed", "allowed": [a["decision"] for a in resolutions.available_actions(row)]}
        if not self.store.request_resolution(approval_id, decision, by):
            return 409, {"error": "already_resolved"}
        return 202, {"ok": True, "message": "karar kuyruğa alındı; agent birkaç saniye içinde uygular"}

    def retry(self, approval_id: int) -> tuple[int, dict]:
        if not self.store.retry_resolution(approval_id):
            return 409, {"error": "not_failed"}
        return 202, {"ok": True}


def make_handler(dash: Dashboard, page: bytes):
    class H(BaseHTTPRequestHandler):
        server_version = "agent-pano"

        def log_message(self, *a):          # her isteği günlüğe yazma
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: Any) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode())

        def _authed(self) -> bool:
            if dash.throttle.blocked():
                self._json(429, {"error": "too_many_attempts"})
                return False
            got = self.headers.get("Authorization", "")
            want = "Bearer " + dash.cfg.dashboard_token
            if hmac.compare_digest(got.encode(), want.encode()):
                return True
            dash.throttle.fail()
            self._json(401, {"error": "unauthorized"})
            return False

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path in ("/", "/index.html"):
                return self._send(200, page, "text/html; charset=utf-8")
            if path == "/health":
                return self._json(200, {"ok": True})
            if not path.startswith("/api/"):
                return self._json(404, {"error": "not_found"})
            if not self._authed():
                return
            params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            limit = max(1, min(int(params.get("limit", "100")) if params.get("limit", "100").isdigit() else 100, 500))
            try:
                with dash.lock:
                    if path == "/api/summary":
                        return self._json(200, dash.summary())
                    if path == "/api/approvals":
                        return self._json(200, dash.approvals(params.get("scope", "pending"), limit))
                    if path == "/api/events":
                        return self._json(200, dash.events(limit))
            except Exception as e:  # noqa: BLE001
                log.exception("pano isteği başarısız")
                return self._json(500, {"error": "internal_error", "detail": type(e).__name__})
            self._json(404, {"error": "not_found"})

        def do_POST(self):
            m = RE_RESOLVE.match(self.path)
            if not m:
                return self._json(404, {"error": "not_found"})
            if not self._authed():
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 10_000)) or b"{}")
                with dash.lock:
                    if m.group(2) == "retry":
                        code, obj = dash.retry(int(m.group(1)))
                    else:
                        code, obj = dash.resolve(int(m.group(1)), str(body.get("decision")), "pano")
                self._json(code, obj)
            except (ValueError, json.JSONDecodeError):
                self._json(400, {"error": "bad_request"})
            except Exception as e:  # noqa: BLE001
                log.exception("pano isteği başarısız")
                self._json(500, {"error": "internal_error", "detail": type(e).__name__})
    return H


def start(cfg: Config, dsn: str) -> ThreadingHTTPServer | None:
    """Pano açıksa ayrı iş parçacığında başlatır. Token yoksa/zayıfsa açılmaz."""
    if not cfg.dashboard_token:
        log.info("DASHBOARD_TOKEN tanımlı değil: pano kapalı")
        return None
    if len(cfg.dashboard_token) < MIN_TOKEN_LEN:
        log.error("DASHBOARD_TOKEN en az %d karakter olmalı: pano kapalı", MIN_TOKEN_LEN)
        return None
    page = resources.files("agent").joinpath("dashboard.html").read_bytes()
    dash = Dashboard(cfg, Store(dsn, wait_s=10))       # kendi bağlantısı: ana döngüyle paylaşılmaz
    srv = ThreadingHTTPServer(("0.0.0.0", cfg.dashboard_port), make_handler(dash, page))
    threading.Thread(target=srv.serve_forever, daemon=True, name="pano").start()
    log.info("pano açık: http://localhost:%d", cfg.dashboard_port)
    return srv
