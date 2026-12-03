"""A, B, C, D servisleri için istemciler.

Her istek geçici hatalarda (bağlantı hatası, zaman aşımı, 5xx) birkaç kez yeniden denenir.
Yazma isteklerinde Idempotency-Key gönderildiği için yeniden deneme güvenlidir: işlem iki kez uygulanmaz.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from .config import Config


class Transient(Exception):
    """Geçici hata (servis kapalı, yavaş, yanıt kayıp). Olay sonra tekrar denenir."""


class Permanent(Exception):
    """Beklenmeyen kalıcı hata (ör. yanlış token, şema uyuşmazlığı). İnsana bildirilir."""


@dataclass
class Resp:
    status: int
    body: Any
    replay: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def error(self) -> str | None:
        return self.body.get("error") if isinstance(self.body, dict) else None


class BaseClient:
    name = "service"

    def __init__(self, base_url: str, headers: dict[str, str], cfg: Config,
                 http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep):
        self.cfg = cfg
        self.sleep = sleep
        self.http = http or httpx.Client(base_url=base_url, headers=headers, timeout=cfg.http_timeout)

    def request(self, method: str, path: str, *, json: Any = None, key: str | None = None,
                params: dict | None = None) -> Resp:
        headers = {"Idempotency-Key": key} if key else {}
        last = "?"
        for attempt in range(self.cfg.retry_attempts):
            try:
                r = self.http.request(method, path, json=json, params=params, headers=headers)
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}: {e}"
            else:
                if r.status_code in (500, 502, 503, 504):
                    last = f"HTTP {r.status_code}"
                else:
                    try:
                        body = r.json()
                    except ValueError:
                        body = None
                    return Resp(r.status_code, body, r.headers.get("idempotent-replay") == "true")
            if attempt < self.cfg.retry_attempts - 1:
                self.sleep(self.cfg.retry_base_delay * (2 ** attempt))
        raise Transient(f"{self.name} {method} {path}: {last}")


class AClient(BaseClient):
    name = "orders-admin"

    def __init__(self, cfg: Config, **kw):
        super().__init__(cfg.a_url, {"x-agent-token": cfg.agent_token}, cfg, **kw)

    def outbox(self, after: int, limit: int) -> list[dict]:
        r = self.request("GET", "/agent/outbox", params={"after": after, "limit": limit})
        if not r.ok:
            raise Permanent(f"outbox okunamadı: {r.status} {r.body}")
        for ev in r.body:
            ev["id"] = int(ev["id"])        # BIGINT, JSON'da metin olarak gelir
        return r.body

    def ack(self, event_id: int, outcome: str) -> None:
        r = self.request("POST", f"/agent/outbox/{event_id}/ack", json={"outcome": outcome[:500]})
        if r.status not in (200, 404):   # 404: zaten kapatılmış
            raise Permanent(f"ack başarısız: {r.status} {r.body}")

    def _get(self, path: str) -> dict | None:
        r = self.request("GET", path)
        if r.status == 404:
            return None
        if not r.ok:
            raise Permanent(f"GET {path}: {r.status} {r.body}")
        return r.body

    def user(self, uid: int) -> dict | None:
        return self._get(f"/agent/users/{uid}")

    def product(self, pid: int) -> dict | None:
        return self._get(f"/agent/products/{pid}")

    def order(self, oid: int) -> dict | None:
        return self._get(f"/agent/orders/{oid}")

    def set_price(self, pid: int, price_cents: int, reason: str) -> Resp:
        return self.request("PUT", f"/agent/products/{pid}/price", json={"price_cents": price_cents, "reason": reason[:300]})

    def cancel_order(self, oid: int, reason: str) -> Resp:
        return self.request("POST", f"/agent/orders/{oid}/cancel", json={"reason": reason[:300]})


class _ServiceClient(BaseClient):
    def __init__(self, base_url: str, token: str, cfg: Config, **kw):
        super().__init__(base_url, {"x-service-token": token}, cfg, **kw)


class InventoryClient(_ServiceClient):
    name = "inventory"

    def __init__(self, cfg: Config, **kw):
        super().__init__(cfg.inventory_url, cfg.inventory_token, cfg, **kw)

    def create_stock(self, key: str, product_id: int, sku: str, initial: int) -> Resp:
        return self.request("POST", "/stock", key=key, json={"product_id": product_id, "sku": sku, "initial_stock": initial})

    def adjust(self, key: str, product_id: int, delta: int, reason: str, ref: str | None = None) -> Resp:
        body: dict[str, Any] = {"product_id": product_id, "delta": delta, "reason": reason[:100]}
        if ref:
            body["ref"] = ref
        return self.request("POST", "/stock/adjust", key=key, json=body)

    def get_stock(self, product_id: int) -> dict | None:
        r = self.request("GET", f"/stock/{product_id}")
        return r.body if r.ok else None

    def movements(self, ref: str) -> list[dict]:
        r = self.request("GET", "/movements", params={"ref": ref})
        if not r.ok:
            raise Permanent(f"movements: {r.status} {r.body}")
        return r.body


class BillingClient(_ServiceClient):
    name = "billing"

    def __init__(self, cfg: Config, **kw):
        super().__init__(cfg.billing_url, cfg.billing_token, cfg, **kw)

    def create_invoice(self, key: str, order_id: int, customer_id: int | None, lines: list[dict], total: int) -> Resp:
        body: dict[str, Any] = {"order_id": order_id, "lines": lines, "total_cents": total}
        if customer_id is not None:
            body["customer_id"] = customer_id
        return self.request("POST", "/invoices", key=key, json=body)

    def void_invoice(self, key: str, order_id: int, reason: str) -> Resp:
        return self.request("POST", f"/invoices/{order_id}/void", key=key, json={"reason": reason[:200]})

    def credit_note(self, key: str, order_id: int, refund_id: int, amount: int, reason: str | None) -> Resp:
        body: dict[str, Any] = {"order_id": order_id, "refund_id": refund_id, "amount_cents": amount}
        if reason:
            body["reason"] = reason[:200]
        return self.request("POST", "/credit-notes", key=key, json=body)

    def get_invoice(self, order_id: int) -> dict | None:
        r = self.request("GET", f"/invoices/{order_id}")
        return r.body if r.ok else None


class NotifyClient(_ServiceClient):
    name = "notify-shipping"

    def __init__(self, cfg: Config, **kw):
        super().__init__(cfg.notify_url, cfg.notify_token, cfg, **kw)

    def notify(self, key: str, order_id: int, customer_id: int | None, template: str,
               dedupe_key: str, data: dict | None = None) -> Resp:
        body: dict[str, Any] = {"order_id": order_id, "template": template, "dedupe_key": dedupe_key, "data": data or {}}
        if customer_id is not None:
            body["customer_id"] = customer_id
        return self.request("POST", "/notifications", key=key, json=body)

    def create_shipment(self, key: str, order_id: int, items: list[dict]) -> Resp:
        return self.request("POST", "/shipments", key=key, json={"order_id": order_id, "items": items})

    def cancel_shipment(self, key: str, order_id: int) -> Resp:
        return self.request("POST", f"/shipments/{order_id}/cancel", key=key)

    def get_shipment(self, order_id: int) -> dict | None:
        r = self.request("GET", f"/shipments/{order_id}")
        return r.body if r.ok else None

    def notifications(self, order_id: int) -> list[dict]:
        r = self.request("GET", "/notifications", params={"order_id": order_id})
        if not r.ok:
            raise Permanent(f"notifications: {r.status} {r.body}")
        return r.body
