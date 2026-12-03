"""Stoğu aşan sipariş: insana sorulmadan reddedilir (B'nin stoğuna önceden bakılır)."""
from types import SimpleNamespace

from agent.handlers import Decision, Handlers


class FakeInv:
    def __init__(self, stock):
        self.stock = stock

    def get_stock(self, pid):
        return {"quantity": self.stock[pid]} if pid in self.stock else None


def handlers(stock):
    h = object.__new__(Handlers)
    h.inv = FakeInv(stock)
    return h


def test_shortage_found_when_requested_exceeds_stock():
    h = handlers({1: 100})
    assert h._stock_shortage([{"product_id": 1, "qty": 150}]) == {"product_id": 1, "requested": 150, "available": 100}


def test_split_lines_of_same_product_are_summed():
    h = handlers({1: 100})
    lines = [{"product_id": 1, "qty": 60}, {"product_id": 1, "qty": 60}]
    assert h._stock_shortage(lines)["requested"] == 120


def test_no_shortage_when_enough_or_unknown():
    assert handlers({1: 100})._stock_shortage([{"product_id": 1, "qty": 100}]) is None
    assert handlers({})._stock_shortage([{"product_id": 9, "qty": 5}]) is None   # bilinmiyorsa engelleme: son söz B'de


def test_reject_for_stock_cancels_order_and_records_reason():
    h = handlers({})
    calls = {}
    saved = []
    h.store = SimpleNamespace(get_order_state=lambda oid: None)
    h._save = lambda oid, status, steps: saved.append((status, dict(steps)))

    def fake_finish(ev, d, steps):
        calls["steps"] = dict(steps)
        return "rejected:insufficient_stock"
    h._finish_oversell = fake_finish
    dec = Decision("reject", ["insufficient_stock"], data={
        "order_id": 7, "customer_id": 3, "total_cents": 100, "reserve_lines": [{"product_id": 1, "qty": 150}],
        "oversell_detail": {"product_id": 1, "requested": 150, "available": 100}, "also_flagged": ["bulk_quantity"]})
    assert h._reject(({"id": 5, "type": "order.created"}), dec) == "rejected:insufficient_stock"
    assert calls["steps"]["oversold"] and calls["steps"]["rejected_by"] == "agent_stock_precheck"
    assert calls["steps"]["also_flagged"] == ["bulk_quantity"]
    assert saved[0][0] == "processing"


def test_reject_for_stock_is_idempotent_after_finish():
    h = handlers({})
    h.store = SimpleNamespace(get_order_state=lambda oid: {"status": "rejected", "steps": {}})
    dec = Decision("reject", ["insufficient_stock"], data={"order_id": 7})
    assert h._reject({"id": 5, "type": "order.created"}, dec) == "already_rejected"
