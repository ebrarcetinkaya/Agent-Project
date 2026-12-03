"""Pano uçtan uca: gerçek servisler + gerçek veritabanı. test_e2e'den SONRA çalışır (dosya adı bu yüzden test_z_)."""
import os
import threading
from http.server import ThreadingHTTPServer
from importlib import resources

import httpx
import pytest

from agent.config import Thresholds
from agent.dashboard import Dashboard, make_handler
from agent.pipeline import build
from agent.store import Store
from test_e2e import (A, E, cfg, chaos, drain, http as svc_http, new_product, order, price, state, stock, svc, user_id)  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get("E2E") != "1", reason="E2E=1 gerekli")
TOKEN = "pano-test-token-0123456789"
PORT = 4995


@pytest.fixture(scope="module")
def env():
    store = Store(E("AGENT_DB_URL"))
    agent = build(cfg("live", thresholds=Thresholds(orders_per_minute=1000), dashboard_token=TOKEN), store)
    dash = Dashboard(agent.cfg, Store(E("AGENT_DB_URL")))
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), make_handler(dash, resources.files("agent").joinpath("dashboard.html").read_bytes()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"store": store, "agent": agent, "dash": dash}
    srv.shutdown()


def api(method, path, token=TOKEN, **kw):
    return httpx.request(method, f"http://127.0.0.1:{PORT}{path}", headers={"Authorization": f"Bearer {token}"} if token else {}, timeout=10, **kw)


def pending_for(env, et, key, value):
    for a in api("GET", "/api/approvals?scope=pending&limit=500").json():
        d = (a["details"] or {}).get("data") or {}
        if (a["details"] or {}).get("event_type") == et and d.get(key) == value:
            return a
    raise AssertionError(f"bekleyen kayıt bulunamadı: {et} {key}={value}")


def apply(env):
    drain(env["agent"])
    return env["agent"].run_resolutions()


def test_auth_and_page(env):
    assert api("GET", "/", token=None).status_code == 200 and b"Agent Panosu" in api("GET", "/", token=None).content
    assert api("GET", "/api/summary", token=None).status_code == 401
    assert api("GET", "/api/summary", token="yanlis").status_code == 401
    assert api("POST", "/api/approvals/1/resolve", token=None, json={"decision": "ack"}).status_code == 401
    s = api("GET", "/api/summary").json()
    assert s["mode"] == "live" and s["audit"]["ok"] is True


def test_approve_held_order_runs_the_whole_flow(env):
    pid = new_product(1000, 500)
    drain(env["agent"])
    oid = order("customer3", [(pid, 101)])
    drain(env["agent"])
    assert state(env, oid) == "held" and stock(pid) == 500
    row = pending_for(env, "order.created", "order_id", oid)
    assert [a["decision"] for a in row["actions"]] == ["approve", "reject"]
    assert api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "approve"}).status_code == 202
    assert api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "reject"}).status_code == 409   # ikinci karar yok
    assert apply(env) >= 1
    assert state(env, oid) == "completed" and stock(pid) == 399
    assert svc("bil", "GET", f"/invoices/{oid}").json()["status"] == "issued"
    assert svc("noti", "GET", f"/shipments/{oid}").json()["status"] == "created"
    done = env["store"].approval(row["id"])
    assert (done["status"], done["action_state"]) == ("approved", "done")
    kinds = [r["kind"] for r in env["store"].q("SELECT kind FROM audit_log WHERE kind='human_decision' AND message LIKE %s", (f"onay #{row['id']} %",))]
    assert kinds == ["human_decision"]
    assert env["agent"].h.verify_order_snapshot(oid, "completed", env["store"].get_order_state(oid)["steps"]) == []
    assert env["store"].verify_audit()[0]


def test_reject_held_order_cancels_it_without_touching_stock(env):
    pid = new_product(1000, 500)
    drain(env["agent"])
    oid = order("customer3", [(pid, 150)])
    drain(env["agent"])
    row = pending_for(env, "order.created", "order_id", oid)
    assert api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "reject"}).status_code == 202
    apply(env)
    assert state(env, oid) == "cancelled" and stock(pid) == 500
    a_order = svc_http.get(E("A_URL") + f"/agent/orders/{oid}", headers={"x-agent-token": E("AGENT_TOKEN")}).json()
    assert a_order["status"] == "cancelled"
    assert svc("bil", "GET", f"/invoices/{oid}").status_code == 404
    assert "order_cancelled" in {n["template"] for n in svc("noti", "GET", "/notifications", params={"order_id": oid}).json()}
    assert env["store"].approval(row["id"])["action_state"] == "done"
    assert drain(env["agent"]) == 0          # A'daki iptal olayı agent'ı tekrar tetiklemez


def test_approving_a_no_longer_held_order_is_skipped(env):
    pid = new_product(1000, 500)
    drain(env["agent"])
    oid = order("customer3", [(pid, 120)])
    drain(env["agent"])
    row = pending_for(env, "order.created", "order_id", oid)
    assert A("editor1", "POST", f"/orders/{oid}/cancel").status_code == 200           # bu arada iptal edildi
    drain(env["agent"])
    assert api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "approve"}).status_code == 202
    apply(env)
    done = env["store"].approval(row["id"])
    assert done["action_state"] == "skipped" and stock(pid) == 500 and state(env, oid) == "cancelled"


def test_price_reject_restores_and_approve_keeps(env):
    p1, p2 = new_product(10000, 1), new_product(10000, 1)
    drain(env["agent"])
    for p in (p1, p2):
        assert A("editor1", "PATCH", f"/products/{p}/price", json={"price_cents": 16000}).status_code == 200
    drain(env["agent"])
    r1, r2 = pending_for(env, "product.price_changed", "product_id", p1), pending_for(env, "product.price_changed", "product_id", p2)
    assert api("POST", f"/api/approvals/{r1['id']}/resolve", json={"decision": "reject"}).status_code == 202
    assert api("POST", f"/api/approvals/{r2['id']}/resolve", json={"decision": "approve"}).status_code == 202
    apply(env)
    assert price(p1) == 10000 and price(p2) == 16000
    assert env["store"].get_baseline("live", p1) == 10000
    assert drain(env["agent"]) == 0


def test_price_reject_is_skipped_if_price_changed_again(env):
    p = new_product(10000, 1)
    drain(env["agent"])
    A("editor1", "PATCH", f"/products/{p}/price", json={"price_cents": 16000})
    drain(env["agent"])
    row = pending_for(env, "product.price_changed", "product_id", p)
    A("editor2", "PATCH", f"/products/{p}/price", json={"price_cents": 15000})         # başkası tekrar değiştirdi
    drain(env["agent"])
    api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "reject"})
    apply(env)
    assert price(p) == 15000 and env["store"].approval(row["id"])["action_state"] == "skipped"


def test_large_stock_adjust_approve_and_reject(env):
    p1, p2 = new_product(1000, 3), new_product(1000, 3)
    drain(env["agent"])
    for p in (p1, p2):
        assert A("editor1", "POST", f"/products/{p}/stock-adjust", json={"delta": 5000, "reason": "sayım"}).status_code == 202
    drain(env["agent"])
    r1, r2 = pending_for(env, "stock.adjust_requested", "product_id", p1), pending_for(env, "stock.adjust_requested", "product_id", p2)
    api("POST", f"/api/approvals/{r1['id']}/resolve", json={"decision": "approve"})
    api("POST", f"/api/approvals/{r2['id']}/resolve", json={"decision": "reject"})
    apply(env)
    assert stock(p1) == 5003 and stock(p2) == 3
    # yeniden oynatma güvenli: aynı karar ikinci kez uygulanamaz
    assert api("POST", f"/api/approvals/{r1['id']}/resolve", json={"decision": "approve"}).status_code == 409
    assert apply(env) == 0 and stock(p1) == 5003


def test_alerts_only_accept_ack_and_bad_input_is_rejected(env):
    A("editor1", "PATCH", "/products/999999/price", json={"price_cents": 100})          # yetkili kullanıcı ama olmayan ürün: gürültü
    rows = [a for a in api("GET", "/api/approvals?scope=pending&limit=500").json() if a["kind"] == "security_alert"]
    if not rows:                                                                         # önceki testlerden alarm kalmadıysa üret
        for _ in range(5):
            A("viewer1", "PATCH", f"/products/{new_product()}/price", json={"price_cents": 100})
        drain(env["agent"])
        rows = [a for a in api("GET", "/api/approvals?scope=pending&limit=500").json() if a["kind"] == "security_alert"]
    assert rows, "test için güvenlik alarmı gerekli"
    r = rows[0]
    assert api("POST", f"/api/approvals/{r['id']}/resolve", json={"decision": "approve"}).status_code == 400
    assert api("POST", f"/api/approvals/{r['id']}/resolve", json={"decision": "rm -rf"}).status_code == 400
    assert api("POST", f"/api/approvals/{r['id']}/resolve", content="{bozuk").status_code == 400
    assert api("POST", "/api/approvals/99999999/resolve", json={"decision": "ack"}).status_code == 404
    assert api("POST", f"/api/approvals/{r['id']}/resolve", json={"decision": "ack"}).status_code == 202
    apply(env)
    done = env["store"].approval(r["id"])
    assert (done["status"], done["action_state"]) == ("approved", "done") and "incelendi" in done["action_result"]


def test_failed_resolution_can_be_retried(env):
    pid = new_product(1000, 500)
    drain(env["agent"])
    oid = order("customer3", [(pid, 130)])
    drain(env["agent"])
    row = pending_for(env, "order.created", "order_id", oid)
    api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "approve"})
    chaos("inv", mode="error", rate=1, duration_s=120)                                  # B bozuk: stok düşülemez
    try:
        apply(env)
    finally:
        chaos("inv", mode="none")
    failed = env["store"].approval(row["id"])
    assert failed["action_state"] == "failed" and stock(pid) == 500
    assert api("POST", f"/api/approvals/{row['id']}/retry").status_code == 202
    apply(env)
    assert env["store"].approval(row["id"])["action_state"] == "done" and state(env, oid) == "completed" and stock(pid) == 370
    assert env["store"].verify_audit()[0]


def test_approved_order_without_enough_stock_is_cancelled_not_failed(env):
    pid = new_product(1000, 5)
    drain(env["agent"])
    oid = order("customer3", [(pid, 101)])                 # çok büyük adet: insana gider; stok da yetmez
    drain(env["agent"])
    row = pending_for(env, "order.created", "order_id", oid)
    api("POST", f"/api/approvals/{row['id']}/resolve", json={"decision": "approve"})
    apply(env)
    done = env["store"].approval(row["id"])
    assert done["action_state"] == "skipped" and "stok yetersiz" in done["action_result"]
    assert state(env, oid) == "rejected" and stock(pid) == 5
    assert svc_http.get(E("A_URL") + f"/agent/orders/{oid}", headers={"x-agent-token": E("AGENT_TOKEN")}).json()["status"] == "cancelled"
