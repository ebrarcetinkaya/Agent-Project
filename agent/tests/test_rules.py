import pytest

from agent import rules
from agent.config import Thresholds

T = Thresholds()


# ---------- yetki ----------
@pytest.mark.parametrize("role,action,expected", [
    ("editor", "product.price", True),
    ("viewer", "product.price", False),
    ("customer", "product.price", False),
    ("editor", "product.price_bulk", False),
    ("manager", "product.price_bulk", True),
    ("customer", "order.create", True),
    ("viewer", "order.create", False),
    ("editor", "user.manage", False),
    ("owner", "user.manage", True),
    (None, "order.create", False),
    ("owner", "bilinmeyen.islem", False),
])
def test_permissions(role, action, expected):
    assert rules.can(role, action) is expected


def test_refund_action_threshold():
    assert rules.refund_action(100_000, T) == "refund.small"      # tam 1.000 TL hâlâ küçük
    assert rules.refund_action(100_001, T) == "refund.large"
    assert not rules.can("editor", rules.refund_action(200_000, T))
    assert rules.can("manager", rules.refund_action(200_000, T))


# ---------- fiyat ----------
@pytest.mark.parametrize("old,new,verdict,reason", [
    (24900, 0, "rollback", "non_positive_price"),
    (24900, -5, "rollback", "non_positive_price"),
    (24900, None, "rollback", "non_positive_price"),
    (24900, 60_000_000, "rollback", "price_above_cap"),
    (24900, 249_001, "rollback", "price_spike_over_10x"),
    (24900, 2_489, "rollback", "price_drop_over_10x"),
    (24900, 100, "rollback", "price_drop_over_10x"),
    (24900, 24900 * 10, "human", "large_price_change"),            # tam 10 kat: geri alma sınırı aşılmadı
    (24900, 39_900, "human", "large_price_change"),                # +%60
    (24900, 8_900, "human", "large_price_change"),                 # -%64
    (24900, 26_900, "ok", None),                                   # +%8
    (24900, 12_450, "ok", None),                                   # tam -%50 sınırda: insana gitmez
    (24900, 12_449, "human", "large_price_change"),
])
def test_price_rules(old, new, verdict, reason):
    v, reasons, _ = rules.evaluate_price_change(old, new, T)
    assert v == verdict
    assert (reason in reasons) if reason else reasons == []


def test_price_new_product_without_old():
    assert rules.evaluate_price_change(None, 24900, T)[0] == "ok"
    assert rules.evaluate_price_change(None, 0, T)[0] == "rollback"


# ---------- sipariş ----------
def _order(items, total=None, user=6, status="placed"):
    total = total if total is not None else sum(i["qty"] * i["unit_price_cents"] for i in items)
    return {"items": items, "total_cents": total, "user_id": user, "status": status}


ITEMS = [{"product_id": 1, "sku": "A", "qty": 2, "unit_price_cents": 1000},
         {"product_id": 3, "sku": "C", "qty": 1, "unit_price_cents": 500}]


def test_order_consistency_ok():
    payload = {"items": ITEMS[::-1], "total_cents": 2500, "customer_id": 6}   # sıra önemli değil
    assert rules.order_consistency(payload, _order(ITEMS)) == []


def test_order_consistency_detects_tampering():
    payload = {"items": ITEMS, "total_cents": 2500, "customer_id": 6}
    assert "order_missing_in_source" in rules.order_consistency(payload, None)
    assert "total_mismatch_event_vs_source" in rules.order_consistency({**payload, "total_cents": 1}, _order(ITEMS))
    assert "total_not_sum_of_lines" in rules.order_consistency(payload, _order(ITEMS, total=9999))
    assert "customer_mismatch" in rules.order_consistency({**payload, "customer_id": 7}, _order(ITEMS))
    other = [{**ITEMS[0], "qty": 3}, ITEMS[1]]
    assert "items_mismatch" in rules.order_consistency(payload, _order(other))
    assert "order_already_cancelled_in_source" in rules.order_consistency(payload, _order(ITEMS, status="cancelled"))


def test_order_rules():
    prices = {1: 1000, 3: 500}
    assert rules.evaluate_order(ITEMS, prices, 1, T) == []
    assert rules.evaluate_order(ITEMS, prices, 10, T) == []                     # dakikada tam 10: sorun yok
    assert rules.evaluate_order(ITEMS, prices, 11, T) == ["order_rate_exceeded"]
    big = [{**ITEMS[0], "qty": 101}]
    assert rules.evaluate_order(big, prices, 1, T) == ["bulk_quantity"]
    assert rules.evaluate_order([{**ITEMS[0], "qty": 100}], prices, 1, T) == []  # tam 100: sorun yok
    cheap = [{**ITEMS[0], "unit_price_cents": 100}]                              # güncel fiyatın %90 altı
    assert rules.evaluate_order(cheap, prices, 1, T) == ["order_price_deviation"]
    assert "non_positive_unit_price" in rules.evaluate_order([{**ITEMS[0], "unit_price_cents": 0}], prices, 1, T)
    assert "unknown_product" in rules.evaluate_order(ITEMS, {1: 1000}, 1, T)


def test_reserve_lines_merges_duplicates():
    items = [{"product_id": 2, "qty": 1}, {"product_id": 1, "qty": 2}, {"product_id": 2, "qty": 4}]
    assert rules.reserve_lines(items) == [{"product_id": 1, "qty": 2}, {"product_id": 2, "qty": 5}]
