"""Panodaki düğmelerin mantığı (veritabanı gerektirmez)."""
from agent.resolutions import available_actions, is_allowed


def row(kind="review", et="order.created", reasons=("bulk_quantity",), data=None, status="pending"):
    return {"kind": kind, "status": status, "details": {"event_type": et, "reasons": list(reasons), "data": data or {}}}


def names(r):
    return [a["decision"] for a in available_actions(r)]


def test_held_order_can_be_approved_or_rejected():
    assert names(row()) == ["approve", "reject"]
    assert names(row(reasons=("order_rate_exceeded", "order_price_deviation"))) == ["approve", "reject"]


def test_risky_order_reasons_cannot_be_approved():
    for reason in ("non_positive_unit_price", "unknown_product"):
        assert names(row(reasons=("bulk_quantity", reason))) == ["reject", "ack"]


def test_price_and_stock():
    assert names(row(et="product.price_changed", reasons=("large_price_change",))) == ["approve", "reject"]
    assert names(row(et="stock.adjust_requested", reasons=("large_stock_adjustment",))) == ["approve", "reject"]


def test_bulk_price_change_cannot_be_rejected_from_panel():
    r = row(et="product.price_changed", reasons=("bulk_price_change",), data={"batch_size": 12})
    assert names(r) == ["approve", "ack"] and not is_allowed(r, "reject")


def test_alerts_refunds_and_unknown_are_ack_only():
    assert names(row(kind="security_alert", et="security.denied", reasons=("repeated_denied_access",))) == ["ack"]
    assert names(row(et="order.refunded", reasons=("partial_refund_restock_unclear",))) == ["ack"]
    assert names(row(kind="reconcile_mismatch", et=None)) == ["ack"]
    assert names({"kind": "event_stuck", "status": "pending", "details": {}}) == ["ack"]
    assert not is_allowed(row(kind="security_alert", et="order.created"), "approve")


def test_resolved_rows_have_no_actions():
    assert available_actions(row(status="approved")) == []
