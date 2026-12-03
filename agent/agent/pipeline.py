"""Ana döngü: olayları sırayla okur, karar verir, uygular, kapatır."""
from __future__ import annotations

import logging
import time

from .clients import AClient, BillingClient, InventoryClient, NotifyClient, Permanent, Transient
from .config import Config
from .handlers import Handlers
from .store import Store

log = logging.getLogger("agent.pipeline")


def build(cfg: Config, store: Store | None = None) -> "Agent":
    store = store or Store(cfg.db_url)
    h = Handlers(cfg, store, AClient(cfg), InventoryClient(cfg), BillingClient(cfg), NotifyClient(cfg))
    return Agent(cfg, store, h)


class Agent:
    def __init__(self, cfg: Config, store: Store, handlers: Handlers):
        self.cfg, self.store, self.h = cfg, store, handlers
        self._last_reconcile = time.monotonic()      # ilk mutabakat başlangıçta değil, aralık dolunca

    @property
    def shadow(self) -> bool:
        return self.cfg.mode == "shadow"

    @staticmethod
    def _agg(ev: dict) -> str | None:
        """Aynı nesneye ait olaylar sırayla işlenmeli (sipariş oluştu -> iptal). Takılan bir olay sadece kendi nesnesini bekletir."""
        prefix = ev["type"].split(".")[0]
        if prefix in ("security", "auth") or ev.get("aggregate_id") is None:
            return None
        return f"{'product' if prefix == 'stock' else prefix}:{ev['aggregate_id']}"

    def run_once(self) -> int:
        """Bekleyen olayları bir tur işler. Kaç olayın ilerletildiğini döner."""
        after = self.store.get_cursor("shadow") if self.shadow else 0
        events = self.h.a.outbox(after, self.cfg.batch_size)
        blocked: set[str] = set()
        advanced = 0
        for ev in events:
            agg = self._agg(ev)
            if agg and agg in blocked:
                continue
            if not self.shadow and self.store.waiting(ev["id"]):
                if agg:
                    blocked.add(agg)
                continue
            if self.process(ev):
                advanced += 1
            else:
                if self.shadow:
                    break                  # imleç hatalı olayı atlamasın
                if agg:
                    blocked.add(agg)
        return advanced

    def process(self, ev: dict) -> bool:
        mode = self.cfg.mode
        self.store.log_event(mode, ev)
        try:
            dec = self.h.decide(ev)
        except Exception as e:  # noqa: BLE001  (geçici hata ya da beklenmeyen hata: olay yeniden denenir)
            return self._failed(ev, e)
        self.store.set_verdict(mode, ev["id"], dec.verdict, dec.reasons, dec.plan)
        self.h.audit("decision", f"{dec.verdict}: {', '.join(dec.reasons) or '-'}", ev,
                     event_type=ev["type"], verdict=dec.verdict, reasons=dec.reasons, plan=dec.plan, data=dec.data)
        for w in dec.warnings:
            self.h.audit("warning", w, ev)
        if self.shadow:
            self.h.commit_baseline(ev, dec)
            self.store.set_outcome(mode, ev["id"], f"shadow:{dec.verdict}")
            self.store.set_cursor(mode, ev["id"])
            return True
        try:
            outcome = self.h.execute(ev, dec)
            self.h.a.ack(ev["id"], outcome)
        except Exception as e:  # noqa: BLE001
            return self._failed(ev, e)
        self.h.commit_baseline(ev, dec)
        self.store.set_outcome(mode, ev["id"], outcome)
        self.store.clear_failure(ev["id"])
        self.h.audit("ack", outcome, ev)
        return True

    def _failed(self, ev: dict, err: Exception) -> bool:
        mode = self.cfg.mode
        prev = self.store.attempts(ev["id"])
        attempts = self.store.record_failure(ev["id"], f"{type(err).__name__}: {err}",
                                             self.cfg.attempt_backoff_base_s * (2 ** prev))
        self.h.audit("error", f"{type(err).__name__}: {err}", ev, attempt=attempts)
        log.warning("olay %s işlenemedi (deneme %s): %s", ev["id"], attempts, err)
        if attempts < self.cfg.max_event_attempts:
            return False
        if self.shadow:
            self.store.set_outcome(mode, ev["id"], "shadow:error")
            self.store.set_cursor(mode, ev["id"])
            self.store.clear_failure(ev["id"])
            return True
        try:
            outcome = self.h.escalate(ev, f"{type(err).__name__}: {err}")
            self.h.a.ack(ev["id"], outcome)
        except Exception as e2:  # noqa: BLE001   (A bile yanıt vermiyorsa sonraki turda tekrar denenir)
            log.error("olay %s insana devredilemedi: %s", ev["id"], e2)
            return False
        self.store.set_outcome(mode, ev["id"], outcome)
        self.store.clear_failure(ev["id"])
        return True

    def run_resolutions(self) -> int:
        """Panodan gelen kararları uygular (sadece bu döngü yapar, böylece normal akışla çakışmaz)."""
        n = 0
        for row in self.store.queued_resolutions():
            try:
                state, msg = self.h.resolve(row)
            except (Transient, Permanent) as e:
                state, msg = "failed", f"{type(e).__name__}: {e} (Pano'dan 'Yeniden dene' ile tekrarlanabilir)"
            except Exception as e:  # noqa: BLE001
                log.exception("karar uygulanamadı: onay %s", row["id"])
                state, msg = "failed", f"beklenmeyen hata: {type(e).__name__}: {e}"
            self.store.finish_resolution(row["id"], state, msg)
            self.store.audit(self.cfg.mode, "human_decision",
                             f"onay #{row['id']} ({row['kind']}) {row['decision']} -> {state}: {msg}", row.get("event_id"),
                             {"approval_id": row["id"], "decision": row["decision"], "by": row["resolved_by"],
                              "state": state, "result": msg})
            n += 1
        return n

    def reconcile(self) -> list[tuple[int, list[str]]]:
        """A, B, C, D'yi baştan karşılaştırır. Sapma bulursa onay kuyruğuna yazar."""
        self._last_reconcile = time.monotonic()
        found = self.h.reconcile()
        for oid, issues in found:
            self.store.add_approval("reconcile_mismatch", f"order:{oid}", None,
                                    f"mutabakat: sipariş {oid} tutarsız: {', '.join(issues)}", {"order_id": oid, "issues": issues})
        self.store.audit(self.cfg.mode, "reconcile", f"mutabakat tamamlandı: {len(found)} sapma", None,
                         {"mismatches": [{"order_id": o, "issues": i} for o, i in found]})
        return found

    def reconcile_due(self) -> bool:
        return not self.shadow and time.monotonic() - self._last_reconcile >= self.cfg.reconcile_interval_s
