"""Saf kural fonksiyonları: girdi alır, sonuç döner; ağ ya da veritabanına dokunmaz.

Güvenlik ve tutarlılık kararları burada, düz kodla verilir (LLM'e bırakılmaz) ve kolayca test edilir.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from .config import Thresholds

# A servisindeki tablonun BAĞIMSIZ kopyası: agent, A'ya körü körüne güvenmez, yetkiyi kendi tablosuyla yeniden doğrular.
PERMISSIONS: dict[str, tuple[str, ...]] = {
    "product.create": ("owner", "manager", "editor"),
    "product.price": ("owner", "manager", "editor"),
    "product.price_bulk": ("owner", "manager"),
    "stock.adjust": ("owner", "manager", "editor"),
    "order.create": ("owner", "manager", "editor", "customer"),
    "order.cancel": ("owner", "manager", "editor"),
    "refund.small": ("owner", "manager", "editor"),
    "refund.large": ("owner", "manager"),
    "user.manage": ("owner",),
}

# Kullanıcı değil sistem (başlangıç verisi) tarafından yazılabilen olaylar.
SYSTEM_EVENTS = ("product.created", "user.created")


def can(role: str | None, action: str) -> bool:
    return role in PERMISSIONS.get(action, ())


def refund_action(amount_cents: int, t: Thresholds) -> str:
    return "refund.large" if amount_cents > t.refund_editor_limit_cents else "refund.small"


def evaluate_price_change(old: int | None, new: int | None, t: Thresholds) -> tuple[str, list[str], dict]:
    """('ok' | 'rollback' | 'human', nedenler, ek bilgi)"""
    if new is None or new <= 0:
        return "rollback", ["non_positive_price"], {}
    if new > t.price_max_cents:
        return "rollback", ["price_above_cap"], {}
    if old is not None and old > 0:
        if new > old * t.price_ratio_rollback:
            return "rollback", ["price_spike_over_10x"], {}
        if new * t.price_ratio_rollback < old:
            return "rollback", ["price_drop_over_10x"], {}
        pct = abs(new - old) * 100 / old
        if pct > t.price_human_pct:
            return "human", ["large_price_change"], {"change_pct": round(pct, 1)}
    return "ok", [], {}


def order_consistency(payload: dict[str, Any], order: dict[str, Any] | None) -> list[str]:
    """Olaydaki sipariş ile A'daki gerçek kayıt birbirini tutuyor mu?"""
    if order is None:
        return ["order_missing_in_source"]
    problems: list[str] = []
    key = lambda i: (i["product_id"], i["qty"], i["unit_price_cents"])  # noqa: E731
    if Counter(map(key, payload.get("items", []))) != Counter(map(key, order.get("items", []))):
        problems.append("items_mismatch")
    if payload.get("total_cents") != order.get("total_cents"):
        problems.append("total_mismatch_event_vs_source")
    computed = sum(i["qty"] * i["unit_price_cents"] for i in order.get("items", []))
    if computed != order.get("total_cents"):
        problems.append("total_not_sum_of_lines")
    if payload.get("customer_id") != order.get("user_id"):
        problems.append("customer_mismatch")
    if order.get("status") == "cancelled":
        problems.append("order_already_cancelled_in_source")
    return problems


def evaluate_order(lines: Iterable[dict[str, Any]], current_prices: dict[int, int | None],
                   orders_in_window: int, t: Thresholds) -> list[str]:
    """Siparişte insan gözü gerektiren bir şey var mı? Boş liste = temiz."""
    lines = list(lines)
    reasons: set[str] = set()
    if sum(l["qty"] for l in lines) > t.order_max_qty:
        reasons.add("bulk_quantity")
    if orders_in_window > t.orders_per_minute:
        reasons.add("order_rate_exceeded")
    for l in lines:
        unit = l["unit_price_cents"]
        if unit <= 0:
            reasons.add("non_positive_unit_price")
        cur = current_prices.get(l["product_id"])
        if cur is None:
            reasons.add("unknown_product")
        elif cur > 0 and abs(unit - cur) * 100 / cur > t.order_price_deviation_pct:
            reasons.add("order_price_deviation")
    return sorted(reasons)


def reserve_lines(items: Iterable[dict[str, Any]]) -> list[dict[str, int]]:
    """Aynı üründen birden fazla satır varsa toplar (stok tek hareket olarak düşer)."""
    totals: dict[int, int] = {}
    for i in items:
        totals[i["product_id"]] = totals.get(i["product_id"], 0) + i["qty"]
    return [{"product_id": pid, "qty": q} for pid, q in sorted(totals.items())]
