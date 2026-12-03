"""Agent'ı sürekli çalıştırır: python -m agent.main"""
from __future__ import annotations

import logging
import signal
import time

from .config import Config
from . import advisor, dashboard
from .pipeline import build

log = logging.getLogger("agent")
_stop = False


def _handle(*_):
    global _stop
    _stop = True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)      # her HTTP isteğini günlüğe yazmasın
    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    cfg = Config.from_env()
    agent = build(cfg)
    agent.store.audit(cfg.mode, "startup", f"agent başladı (mod: {cfg.mode})", None, {})
    log.info("agent başladı, mod=%s", cfg.mode)
    if cfg.mode == "shadow":
        log.info("GÖLGE MODU: hiçbir sisteme yazılmaz, olaylar kapatılmaz; sadece kararlar kaydedilir.")
    dashboard.start(cfg, cfg.db_url)
    advisor.start(cfg, cfg.db_url)
    while not _stop:
        n = 0
        try:
            n = agent.run_once()
            if cfg.mode == "live":
                n += agent.run_resolutions()
            if agent.reconcile_due():
                found = agent.reconcile()
                if found:
                    log.warning("mutabakat: %d sapma bulundu", len(found))
        except Exception as e:  # noqa: BLE001  (bir servis kapalıysa döngü ölmez, sonra tekrar dener)
            log.warning("tur başarısız: %s: %s", type(e).__name__, e)
            time.sleep(cfg.poll_interval)
            continue
        if n:
            log.info("%d olay işlendi", n)
        else:
            time.sleep(cfg.poll_interval)
    agent.store.audit(cfg.mode, "shutdown", "agent durduruldu", None, {})


if __name__ == "__main__":
    main()
