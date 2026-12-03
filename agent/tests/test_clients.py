import httpx
import pytest

from agent.clients import InventoryClient, Transient
from agent.config import Config


def make(handler, attempts=3):
    cfg = Config(inventory_token="t" * 24, retry_attempts=attempts, retry_base_delay=0.0)
    http = httpx.Client(base_url="http://inv", transport=httpx.MockTransport(handler), headers={"x-service-token": "x"})
    return InventoryClient(cfg, http=http, sleep=lambda s: None)


def test_retries_5xx_then_succeeds_and_keeps_same_idempotency_key():
    calls = []

    def handler(req):
        calls.append(req.headers.get("idempotency-key"))
        return httpx.Response(503, json={"error": "x"}) if len(calls) < 3 else httpx.Response(200, json={"quantity": 9})

    r = make(handler).adjust("evt1-stock-1", 1, -1, "order", "order:1:reserve")
    assert r.ok and r.body["quantity"] == 9
    assert calls == ["evt1-stock-1"] * 3      # her denemede AYNI anahtar: işlem iki kez uygulanmaz


def test_raises_transient_after_exhausting_retries():
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(504, json={"error": "chaos_response_lost"})

    with pytest.raises(Transient):
        make(handler).adjust("k", 1, -1, "order")
    assert len(n) == 3


def test_connection_error_is_transient():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(Transient):
        make(handler).get_stock(1)


def test_4xx_is_returned_not_retried():
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(409, json={"error": "insufficient_stock", "available": 2})

    r = make(handler).adjust("k", 1, -5, "order")
    assert (r.status, r.error(), r.body["available"]) == (409, "insufficient_stock", 2)
    assert len(n) == 1


def test_replay_header_is_exposed():
    r = make(lambda req: httpx.Response(200, json={}, headers={"idempotent-replay": "true"})).adjust("k", 1, -1, "x")
    assert r.replay is True
