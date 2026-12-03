"""Ayarlar. Eşik değerleri burada tek yerde durur; kurallar bunları okur."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Thresholds:
    price_max_cents: int = 50_000_000        # 500.000 TL üstü fiyat geri alınır
    price_ratio_rollback: int = 10           # fiyat 10 katından fazla artarsa ya da 10'da birinin altına düşerse geri al
    price_human_pct: int = 50                # %50'den büyük değişim insana devredilir
    bulk_human_count: int = 10               # tek toplu işlemde 10'dan fazla ürün insana devredilir
    order_max_qty: int = 100                 # tek siparişte 100'den fazla adet şüpheli
    orders_per_minute: int = 10              # bir müşteriden dakikada 10'dan fazla sipariş şüpheli
    order_price_deviation_pct: int = 50      # sipariş fiyatı güncel fiyattan %50'den fazla saparsa şüpheli
    refund_editor_limit_cents: int = 100_000  # bunun üstündeki iadeyi sadece yönetici/sahip yapabilir (A ile aynı)
    stock_adjust_human_abs: int = 1000       # |stok düzeltmesi| bunu aşarsa insana devredilir
    denied_alert_count: int = 5              # 10 dakikada 5 reddedilen erişim denemesi -> alarm
    denied_window_s: int = 600
    login_fail_alert_count: int = 10         # 10 dakikada 10 hatalı giriş -> alarm


def _env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if v is None or v == "":
        raise RuntimeError(f"{name} ortam değişkeni tanımlı değil")
    return v


@dataclass(frozen=True)
class Config:
    mode: str = "shadow"                      # shadow: sadece karar kaydeder, hiçbir şeye yazmaz | live: uygular
    a_url: str = "http://orders-admin:3001"
    inventory_url: str = "http://inventory:3002"
    billing_url: str = "http://billing:3003"
    notify_url: str = "http://notify-shipping:3004"
    agent_token: str = ""
    inventory_token: str = ""
    billing_token: str = ""
    notify_token: str = ""
    db_url: str = ""
    poll_interval: float = 2.0
    batch_size: int = 200
    max_event_attempts: int = 5
    attempt_backoff_base_s: float = 5.0       # 5, 10, 20, 40 sn ...
    http_timeout: float = 5.0
    retry_attempts: int = 3
    retry_base_delay: float = 0.3
    reconcile_interval_s: float = 300.0
    dashboard_token: str = ""                 # boşsa pano kapalı
    dashboard_port: int = 3005
    llm_enabled: bool = False                 # yapay zekâ danışmanı (Ollama). Varsayılan kapalı.
    llm_url: str = "http://host.docker.internal:11434"
    llm_model: str = "qwen2.5:3b"
    llm_timeout: float = 180.0                # yerel model CPU'da yavaş olabilir
    llm_interval: float = 5.0
    thresholds: Thresholds = field(default_factory=Thresholds)

    @classmethod
    def from_env(cls) -> "Config":
        mode = os.environ.get("AGENT_MODE", "shadow").lower()
        if mode not in ("shadow", "live"):
            raise RuntimeError("AGENT_MODE 'shadow' ya da 'live' olmalı")
        return cls(
            mode=mode,
            a_url=os.environ.get("A_URL", cls.a_url),
            inventory_url=os.environ.get("INVENTORY_URL", cls.inventory_url),
            billing_url=os.environ.get("BILLING_URL", cls.billing_url),
            notify_url=os.environ.get("NOTIFY_URL", cls.notify_url),
            agent_token=_env("AGENT_TOKEN"),
            inventory_token=_env("INVENTORY_TOKEN"),
            billing_token=_env("BILLING_TOKEN"),
            notify_token=_env("NOTIFY_TOKEN"),
            db_url=_env("AGENT_DB_URL"),
            poll_interval=float(os.environ.get("POLL_INTERVAL", "2")),
            dashboard_token=os.environ.get("DASHBOARD_TOKEN", ""),
            dashboard_port=int(os.environ.get("DASHBOARD_PORT", "3005")),
            llm_enabled=os.environ.get("LLM_ENABLED", "false").lower() in ("1", "true", "yes"),
            llm_url=os.environ.get("LLM_URL", cls.llm_url),
            llm_model=os.environ.get("LLM_MODEL", cls.llm_model),
            llm_timeout=float(os.environ.get("LLM_TIMEOUT", "180")),
        )
