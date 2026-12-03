"""Uçtan uca test: GERÇEK A, B, C, D servisleri ve gerçek Postgres ile agent'ı sınar.

Sadece E2E=1 ise çalışır. Gerekli ortam değişkenleri:
  A_URL INVENTORY_URL BILLING_URL NOTIFY_URL AGENT_TOKEN INVENTORY_TOKEN BILLING_TOKEN NOTIFY_TOKEN
  AGENT_DB_URL (boş bir agent_db), A_DB_URL (A'nın veritabanı; "elle araya girilmiş" olay simülasyonu için), SEED_PASSWORD
Testler sırayla çalışır ve aynı veritabanını paylaşır (dosya sırası önemlidir).
"""
import os
import uuid

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clients import AClient
from agent.config import Config, Thresholds
from agent.pipeline import build
from agent.store import Store

pytestmark = pytest.mark.skipif(os.environ.get("E2E") != "1", reason="E2E=1 gerekli")

E = os.environ.get
PW = E("SEED_PASSWORD", "")


def cfg(mode="live", **kw):
    return Config(
        mode=mode, a_url=E("A_URL"), inventory_url=E("INVENTORY_URL"), billing_url=E("BILLING_URL"),
        notify_url=E("NOTIFY_URL"), agent_token=E("AGENT_TOKEN"), inventory_token=E("INVENTORY_TOKEN"),
        billing_token=E("BILLING_TOKEN"), notify_token=E("NOTIFY_TOKEN"), db_url=E("AGENT_DB_URL"),
        attempt_backoff_base_s=0.0, retry_base_delay=0.0, retry_attempts=2, http_timeout=4.0,
        max_event_attempts=3, **kw)


# ---------- yardımcılar ----------
_tokens: dict[str, str] = {}
_ids: dict[str, int] = {}
http = httpx.Client(timeout=10)


def token(user):
    if user not in _tokens:
        r = http.post(E("A_URL") + "/auth/login", json={"username": user, "password": PW})
        assert r.status_code == 200, r.text
        _tokens[user] = r.json()["token"]
    return _tokens[user]


def A(user, method, path, **kw):
    return http.request(method, E("A_URL") + path, headers={"Authorization": f"Bearer {token(user)}"}, **kw)


def svc(name, method, path, **kw):
    url, tok = {"inv": (E("INVENTORY_URL"), E("INVENTORY_TOKEN")), "bil": (E("BILLING_URL"), E("BILLING_TOKEN")),
                "noti": (E("NOTIFY_URL"), E("NOTIFY_TOKEN"))}[name]
    return http.request(method, url + path, headers={"x-service-token": tok, "Idempotency-Key": str(uuid.uuid4())}, **kw)


def user_id(name):
    if name not in _ids:
        # agent uçları üzerinden kullanıcı id'si bul (seed sırası: owner1=1 ...)
        order = ["owner1", "manager1", "editor1", "editor2", "viewer1", "customer1", "customer2", "customer3"]
        _ids[name] = order.index(name) + 1
    return _ids[name]


@pytest.fixture(scope="module")
def ctx():
    store = Store(E("AGENT_DB_URL"))
    live = build(cfg("live", thresholds=Thresholds(orders_per_minute=1000)), store)
    return {"store": store, "live": live, "adb": psycopg.connect(E("A_DB_URL"), autocommit=True)}


def drain(agent, rounds=30):
    total = 0
    for _ in range(rounds):
        n = agent.run_once()
        total += n
        if n == 0:
            break
    return total


def rounds(agent, n):
    """Tam n tur çalıştırır (drain ilerleme olmayınca durur; hatalı turları saymak için bu lazım)."""
    for _ in range(n):
        agent.run_once()


def new_product(price=10000, stock=10, sku=None):
    r = A("editor1", "POST", "/products", json={"sku": sku or f"T-{uuid.uuid4().hex[:8]}", "name": "Test", "price_cents": price, "initial_stock": stock})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def stock(pid):
    r = svc("inv", "GET", f"/stock/{pid}")
    return r.json()["quantity"] if r.status_code == 200 else None


def order(user, items):
    r = A(user, "POST", "/orders", json={"items": [{"product_id": p, "qty": q} for p, q in items]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def state(ctx, oid):
    row = ctx["store"].get_order_state(oid)
    return row["status"] if row else None


def pending_events():
    r = http.get(E("A_URL") + "/agent/outbox", headers={"x-agent-token": E("AGENT_TOKEN")}, params={"limit": 500})
    return r.json()


def approvals(ctx, kind=None):
    rows = ctx["store"].approvals("pending")
    return [r for r in rows if kind is None or r["kind"] == kind]


def price(pid):
    return http.get(E("A_URL") + f"/agent/products/{pid}", headers={"x-agent-token": E("AGENT_TOKEN")}).json()["price_cents"]


def audit_kinds(ctx, event_id):
    return [r["kind"] for r in ctx["store"].q("SELECT kind FROM audit_log WHERE event_id=%s ORDER BY id", (event_id,))]


def event_for(ctx, type_, aggregate_id, mode="live"):
    return ctx["store"].one("SELECT * FROM event_log WHERE mode=%s AND type=%s AND aggregate_id=%s ORDER BY event_id DESC LIMIT 1",
                            (mode, type_, str(aggregate_id)))


# =====================================================================
# 1. Gölge modu: hiçbir şeye yazmaz
# =====================================================================
def test_shadow_mode_writes_nothing(ctx):
    shadow = build(cfg("shadow"), ctx["store"])
    before = len(pending_events())
    assert before >= 6                                    # 6 başlangıç ürünü bekliyor
    n = drain(shadow)
    assert n == before
    assert len(pending_events()) == before                # hiçbir olay kapatılmadı
    assert svc("inv", "GET", "/stock").json() == []       # B'ye hiçbir şey yazılmadı
    assert svc("bil", "GET", "/revenue").json()["invoice_count"] == 0
    rows = ctx["store"].q("SELECT verdict, count(*)::int n FROM event_log WHERE mode='shadow' AND type='product.created' GROUP BY 1")
    assert rows == [{"verdict": "approve", "n": 6}]
    assert drain(shadow) == 0                             # imleç ilerledi: aynı olaylar tekrar işlenmez


# =====================================================================
# 2. Canlı mod: ürün/stok kayıtları
# =====================================================================
def test_live_creates_stock_for_new_products(ctx):
    assert drain(ctx["live"]) >= 6
    stocks = svc("inv", "GET", "/stock").json()
    assert len(stocks) == 6 and all(s["quantity"] == 100 for s in stocks)
    assert pending_events() == []
    assert drain(ctx["live"]) == 0                        # idempotent: ikinci tur bir şey yapmaz


# =====================================================================
# 3. Mutlu yol: sipariş
# =====================================================================
def test_order_happy_path(ctx):
    pid = new_product(10000, 10)
    drain(ctx["live"])
    assert stock(pid) == 10
    oid = order("customer1", [(pid, 2)])
    drain(ctx["live"])
    assert stock(pid) == 8
    inv = svc("bil", "GET", f"/invoices/{oid}").json()
    assert inv["total_cents"] == 20000 and inv["status"] == "issued"
    assert svc("noti", "GET", f"/shipments/{oid}").json()["status"] == "created"
    assert [n["template"] for n in svc("noti", "GET", "/notifications", params={"order_id": oid}).json()] == ["order_confirmed"]
    assert state(ctx, oid) == "completed"
    assert pending_events() == []
    assert ctx["live"].h.verify_order_snapshot(oid, "completed", ctx["store"].get_order_state(oid)["steps"]) == []
    ev = event_for(ctx, "order.created", oid)
    assert ev["outcome"] == "ok"
    kinds = audit_kinds(ctx, ev["event_id"])
    assert kinds[0] == "decision" and "verified" in kinds and kinds[-1] == "ack"
    ctx["completed_order"] = (oid, pid)


def test_two_lines_same_product_merge(ctx):
    pid = new_product(1000, 10)
    drain(ctx["live"])
    oid = order("customer1", [(pid, 2), (pid, 3)])
    drain(ctx["live"])
    assert stock(pid) == 5 and state(ctx, oid) == "completed"


# =====================================================================
# 4. Oversell: stok yetmez, kısmen düşülen geri bırakılır
# =====================================================================
def test_oversell_rolls_back_partial_reservation(ctx):
    p1, p2 = new_product(1000, 5), new_product(2000, 1)
    drain(ctx["live"])
    oid = order("customer2", [(p1, 2), (p2, 3)])
    drain(ctx["live"])
    assert stock(p1) == 5 and stock(p2) == 1              # p1 düşülüp geri bırakıldı
    assert http.get(E("A_URL") + f"/agent/orders/{oid}", headers={"x-agent-token": E("AGENT_TOKEN")}).json()["status"] == "cancelled"
    assert svc("bil", "GET", f"/invoices/{oid}").status_code == 404
    assert [n["template"] for n in svc("noti", "GET", "/notifications", params={"order_id": oid}).json()] == ["order_cancelled"]
    assert state(ctx, oid) == "rejected"
    assert event_for(ctx, "order.created", oid)["outcome"] == "rejected:insufficient_stock"
    assert pending_events() == []                         # agent'ın kendi iptali tekrar işlenmedi


# =====================================================================
# 5. İptal
# =====================================================================
def test_cancel_completed_order_unwinds_everything(ctx):
    oid, pid = ctx["completed_order"]
    assert A("editor1", "POST", f"/orders/{oid}/cancel").status_code == 200
    drain(ctx["live"])
    assert stock(pid) == 10
    assert svc("bil", "GET", f"/invoices/{oid}").json()["status"] == "voided"
    assert svc("noti", "GET", f"/shipments/{oid}").json()["status"] == "cancelled"
    assert {n["template"] for n in svc("noti", "GET", "/notifications", params={"order_id": oid}).json()} == {"order_confirmed", "order_cancelled"}
    assert state(ctx, oid) == "cancelled"
    assert svc("bil", "GET", "/revenue").status_code == 200


def test_order_cancelled_before_agent_processes_it(ctx):
    pid = new_product(1000, 10)
    drain(ctx["live"])
    oid = order("customer1", [(pid, 1)])
    assert A("editor1", "POST", f"/orders/{oid}/cancel").status_code == 200   # agent daha görmeden iptal
    before = len(approvals(ctx))
    drain(ctx["live"])
    assert len(approvals(ctx)) == before                    # alarm yok: zararsız yarış durumu
    assert stock(pid) == 10 and svc("bil", "GET", f"/invoices/{oid}").status_code == 404
    assert event_for(ctx, "order.created", oid)["verdict"] == "ignore"
    assert state(ctx, oid) == "cancelled" and pending_events() == []


def test_cancel_after_shipment_goes_to_human(ctx):
    pid = new_product(5000, 10)
    drain(ctx["live"])
    oid = order("customer1", [(pid, 1)])
    drain(ctx["live"])
    assert svc("noti", "POST", f"/shipments/{oid}/handover").status_code == 200
    assert A("editor1", "POST", f"/orders/{oid}/cancel").status_code == 200
    drain(ctx["live"])
    assert stock(pid) == 9                                 # mal çıktı: stok geri EKLENMEDİ
    assert svc("bil", "GET", f"/invoices/{oid}").json()["status"] == "issued"
    assert any(a["ref"] == f"order:{oid}:cancel_after_shipment" for a in approvals(ctx, "review"))
    assert state(ctx, oid) == "completed"


# =====================================================================
# 6. İade
# =====================================================================
def test_refunds(ctx):
    pid = new_product(60000, 10)
    drain(ctx["live"])
    oid = order("customer1", [(pid, 2)])                  # 120.000 kuruş = 1.200 TL
    drain(ctx["live"])
    # editör 1.200 TL iade edemez: A reddeder, olay kaydedilir
    r = A("editor1", "POST", f"/orders/{oid}/refund", json={"amount_cents": 120000, "reason": "x"})
    assert r.status_code == 403
    # yönetici tam iade + stoğa ekle
    r = A("manager1", "POST", f"/orders/{oid}/refund", json={"amount_cents": 120000, "reason": "iade", "restock": True})
    assert r.status_code == 201
    drain(ctx["live"])
    inv = svc("bil", "GET", f"/invoices/{oid}").json()
    assert inv["credited_cents"] == 120000
    assert stock(pid) == 10                                # 8 + 2 geri eklendi
    assert "refund_issued" in {n["template"] for n in svc("noti", "GET", "/notifications", params={"order_id": oid}).json()}
    assert ctx["live"].h.verify_order_snapshot(oid, "completed", ctx["store"].get_order_state(oid)["steps"]) == []

    # küçük kısmi iade (editör yapabilir)
    oid2 = order("customer1", [(pid, 1)])
    drain(ctx["live"])
    assert A("editor1", "POST", f"/orders/{oid2}/refund", json={"amount_cents": 5000, "reason": "kusur"}).status_code == 201
    drain(ctx["live"])
    assert svc("bil", "GET", f"/invoices/{oid2}").json()["credited_cents"] == 5000

    # kısmi iade + stoğa ekle: ne kadarının döneceği belli değil -> insan
    assert A("editor1", "POST", f"/orders/{oid2}/refund", json={"amount_cents": 1000, "reason": "y", "restock": True}).status_code == 201
    drain(ctx["live"])
    assert svc("bil", "GET", f"/invoices/{oid2}").json()["credited_cents"] == 5000   # uygulanmadı
    assert any("partial_refund_restock_unclear" in a["summary"] for a in approvals(ctx, "review"))


# =====================================================================
# 7. Fiyat denetimi
# =====================================================================
def test_price_rollback_and_review(ctx):
    pid = new_product(10000, 1)
    drain(ctx["live"])
    # 1 kuruşa düşürme: 10 katından fazla düşüş -> geri al
    assert A("editor1", "PATCH", f"/products/{pid}/price", json={"price_cents": 1}).status_code == 200
    drain(ctx["live"])
    assert price(pid) == 10000
    assert event_for(ctx, "product.price_changed", pid)["outcome"].startswith("rolled_back:price_drop_over_10x")
    # negatif
    assert A("editor1", "PATCH", f"/products/{pid}/price", json={"price_cents": -500}).status_code == 200
    drain(ctx["live"])
    assert price(pid) == 10000
    # +%60: geri alınmaz, insana devredilir
    assert A("editor1", "PATCH", f"/products/{pid}/price", json={"price_cents": 16000}).status_code == 200
    drain(ctx["live"])
    assert price(pid) == 16000
    assert any("price_changed: large_price_change" in a["summary"] for a in approvals(ctx, "review"))
    # makul değişiklik: sessizce onaylanır
    before = len(approvals(ctx))
    assert A("editor1", "PATCH", f"/products/{pid}/price", json={"price_cents": 17000}).status_code == 200
    drain(ctx["live"])
    assert price(pid) == 17000 and len(approvals(ctx)) == before


def test_rollback_skipped_if_price_changed_meanwhile(ctx):
    pid = new_product(10000, 1)
    drain(ctx["live"])
    A("editor1", "PATCH", f"/products/{pid}/price", json={"price_cents": 1})
    A("editor2", "PATCH", f"/products/{pid}/price", json={"price_cents": 11000})   # agent çalışmadan başkası düzeltti
    drain(ctx["live"])
    assert price(pid) == 11000                              # düzeltme "11000 kat sıçrama" sanılıp hatalı fiyata geri alınmadı
    assert any("bu arada değişmiş" in a["summary"] for a in approvals(ctx, "review"))


def test_bulk_price_change(ctx):
    pids = [new_product(10000, 1) for _ in range(11)]
    drain(ctx["live"])
    changes = [{"product_id": p, "price_cents": 10500} for p in pids]
    changes[0]["price_cents"] = 1                           # biri hatalı
    r = A("manager1", "PATCH", "/products/bulk-price", json={"changes": changes})
    assert r.status_code == 200
    bid = r.json()["batch_id"]
    drain(ctx["live"])
    assert price(pids[0]) == 10000                          # hatalı olan tek başına geri alındı
    assert all(price(p) == 10500 for p in pids[1:])         # diğerlerine dokunulmadı
    assert len([a for a in approvals(ctx) if a["ref"] == f"batch:{bid}"]) == 1       # 11 olay, TEK onay kaydı
    # editör toplu değişiklik yapamaz
    assert A("editor1", "PATCH", "/products/bulk-price", json={"changes": changes[:2]}).status_code == 403


# =====================================================================
# 8. Yetkisiz / sahte olaylar (A atlanarak veritabanına yazılmış gibi)
# =====================================================================
def inject(ctx, type_, aggregate_id, actor_id, actor_role, payload, actor_type="user"):
    with ctx["adb"].cursor() as cur:
        cur.execute("INSERT INTO outbox (type, aggregate_id, actor_type, actor_id, actor_role, payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                    (type_, str(aggregate_id), actor_type, actor_id, actor_role, Jsonb(payload)))
        return cur.fetchone()[0]


def test_unauthorized_price_change_is_rolled_back_with_alert(ctx):
    pid = new_product(10000, 1)
    drain(ctx["live"])
    with ctx["adb"].cursor() as cur:
        cur.execute("UPDATE products SET price_cents = 7700 WHERE id = %s", (pid,))      # "viewer" fiyatı değiştirmiş gibi
    eid = inject(ctx, "product.price_changed", pid, user_id("viewer1"), "viewer",
                 {"product_id": pid, "sku": "X", "old_price_cents": 10000, "new_price_cents": 7700, "batch_size": 1})
    drain(ctx["live"])
    assert price(pid) == 10000
    assert any(a["kind"] == "security_alert" and a["event_id"] == eid for a in approvals(ctx))
    assert "role_not_permitted" in ctx["store"].one("SELECT reasons FROM event_log WHERE event_id=%s AND mode='live'", (eid,))["reasons"]


def test_forged_events_are_flagged(ctx):
    # olmayan siparişe ait sahte olay
    eid = inject(ctx, "order.created", 99999, user_id("customer1"), "customer",
                 {"order_id": 99999, "customer_id": user_id("customer1"), "items": [{"product_id": 1, "sku": "x", "qty": 1, "unit_price_cents": 1}], "total_cents": 1})
    # var olmayan kullanıcı
    eid2 = inject(ctx, "stock.adjust_requested", 1, 4242, "editor", {"product_id": 1, "sku": "x", "delta": 5, "reason": "x"})
    # yetkisiz rolle stok düzeltme
    eid3 = inject(ctx, "stock.adjust_requested", 1, user_id("customer1"), "customer", {"product_id": 1, "sku": "x", "delta": 5, "reason": "x"})
    before = stock(1)
    drain(ctx["live"])
    assert stock(1) == before                               # hiçbiri uygulanmadı
    alerts = {a["event_id"] for a in approvals(ctx, "security_alert")}
    assert {eid, eid2, eid3} <= alerts
    assert pending_events() == []


def test_repeated_denied_access_raises_single_alert(ctx):
    pid = new_product(10000, 1)
    for _ in range(7):
        assert A("viewer1", "PATCH", f"/products/{pid}/price", json={"price_cents": 1}).status_code == 403
    drain(ctx["live"])
    alerts = [a for a in approvals(ctx, "security_alert") if "repeated_denied_access" in a["summary"]]
    assert len(alerts) == 1                                 # 7 denemede tek alarm (5. denemede)


def test_repeated_login_failures_alert(ctx):
    for _ in range(11):
        assert http.post(E("A_URL") + "/auth/login", json={"username": "owner1", "password": "yanlis"}).status_code == 401
    drain(ctx["live"])
    assert len([a for a in approvals(ctx, "security_alert") if "repeated_login_failures" in a["summary"]]) == 1


# =====================================================================
# 9. Stok düzeltme ve kullanıcı olayları
# =====================================================================
def test_stock_adjustments(ctx):
    pid = new_product(1000, 3)
    drain(ctx["live"])
    assert A("editor1", "POST", f"/products/{pid}/stock-adjust", json={"delta": 20, "reason": "sayım"}).status_code == 202
    drain(ctx["live"])
    assert stock(pid) == 23
    assert A("editor1", "POST", f"/products/{pid}/stock-adjust", json={"delta": -500, "reason": "fire"}).status_code == 202
    drain(ctx["live"])
    assert stock(pid) == 23                                 # eksiye düşecekti: reddedildi
    assert A("editor1", "POST", f"/products/{pid}/stock-adjust", json={"delta": 5000, "reason": "sayım"}).status_code == 202
    drain(ctx["live"])
    assert stock(pid) == 23                                 # çok büyük: insana devredildi, uygulanmadı
    assert any("large_stock_adjustment" in a["summary"] for a in approvals(ctx, "review"))
    assert A("viewer1", "POST", f"/products/{pid}/stock-adjust", json={"delta": 1, "reason": "x"}).status_code == 403


def test_user_events(ctx):
    r = A("owner1", "POST", "/users", json={"username": "yeni_sahip", "password": "uzunbirsifre1", "role": "owner"})
    assert r.status_code == 201
    uid = r.json()["id"]
    assert A("owner1", "PATCH", f"/users/{user_id('customer3')}/role", json={"role": "editor"}).status_code == 200      # sıradan: onay
    assert A("owner1", "PATCH", f"/users/{user_id('viewer1')}/role", json={"role": "manager"}).status_code == 200       # yükselme: insan
    assert A("owner1", "PATCH", f"/users/{uid}/active", json={"active": False}).status_code == 200
    drain(ctx["live"])
    summaries = " | ".join(a["summary"] for a in approvals(ctx, "review"))
    assert "new_owner_created" in summaries and "privilege_change_to_manager" in summaries
    assert "customer3" not in summaries and "privilege_change_to_editor" not in summaries
    assert pending_events() == []
    _tokens.pop("viewer1", None)


# =====================================================================
# 10. Dayanıklılık: kayıp yanıt, servis çökmesi, telafi
# =====================================================================
def chaos(name, **body):
    url, tok = {"inv": (E("INVENTORY_URL"), E("INVENTORY_TOKEN")), "bil": (E("BILLING_URL"), E("BILLING_TOKEN")),
                "noti": (E("NOTIFY_URL"), E("NOTIFY_TOKEN"))}[name]
    assert http.post(url + "/admin/chaos", headers={"x-service-token": tok}, json=body).status_code == 200


def test_lost_response_does_not_double_apply(ctx):
    pid = new_product(10000, 10)
    drain(ctx["live"])
    chaos("inv", mode="drop_response", rate=1, duration_s=120)      # B işlemi YAZAR ama yanıtı kaybolur
    oid = order("customer1", [(pid, 3)])
    ctx["live"].run_once()
    assert len(pending_events()) == 1                               # olay kapatılmadı, tekrar denenecek
    chaos("inv", mode="none")
    drain(ctx["live"])
    assert stock(pid) == 7                                          # 3 kez değil, TEK kez düşüldü
    assert state(ctx, oid) == "completed" and pending_events() == []
    kinds = audit_kinds(ctx, event_for(ctx, "order.created", oid)["event_id"])
    assert "error" in kinds and kinds[-1] == "ack"


def test_service_down_escalates_with_compensation(ctx):
    pid = new_product(10000, 10)
    drain(ctx["live"])
    chaos("bil", mode="error", rate=1, duration_s=120)              # fatura servisi çöktü
    oid = order("customer1", [(pid, 4)])
    rounds(ctx["live"], 4)                                          # 3 deneme sonra insana devret
    chaos("bil", mode="none")
    assert pending_events() == []                                   # olay kapatıldı (kuyruk tıkanmaz)
    assert stock(pid) == 10                                         # düşülen stok geri bırakıldı (telafi)
    assert state(ctx, oid) == "failed"
    assert any(a["kind"] == "event_stuck" for a in approvals(ctx))
    assert svc("bil", "GET", f"/invoices/{oid}").status_code == 404


def test_one_stuck_order_does_not_block_others(ctx):
    p = new_product(10000, 10)
    drain(ctx["live"])
    chaos("noti", mode="error", rate=1, duration_s=120)             # kargo/bildirim servisi çöktü
    stuck = order("customer1", [(p, 1)])
    unrelated_product = new_product(500, 5)                         # ürün olayı D'ye bağlı değil
    rounds(ctx["live"], 2)
    assert stock(unrelated_product) == 5                            # D çökük olsa da başka olaylar ilerledi
    assert state(ctx, stuck) == "processing"
    chaos("noti", mode="none")
    drain(ctx["live"])
    assert state(ctx, stuck) == "completed"                         # servis dönünce kaldığı yerden tamamlandı
    assert stock(p) == 9                                            # stok yine TEK kez düşüldü


# =====================================================================
# 11. Şüpheli sipariş: hız sınırı, toplu adet, yanlış fiyat
# =====================================================================
def test_order_rate_limit_holds_extra_orders(ctx):
    pid = new_product(1000, 100)
    drain(ctx["live"])
    strict = build(cfg("live"), ctx["store"])                       # varsayılan eşikler: dakikada en fazla 10 sipariş
    ids = [order("editor2", [(pid, 1)]) for _ in range(12)]
    drain(strict)
    states = [state(ctx, o) for o in ids]
    assert states.count("completed") == 10 and states.count("held") == 2
    assert states[-2:] == ["held", "held"]
    assert stock(pid) == 90                                         # tutulan siparişler stoğa dokunmadı
    # tutulan sipariş iptal edilirse geri alınacak bir şey yoktur
    assert A("editor1", "POST", f"/orders/{ids[-1]}/cancel").status_code == 200
    drain(strict)
    assert state(ctx, ids[-1]) == "cancelled" and stock(pid) == 90


def test_bulk_quantity_and_wrong_price_orders_are_held(ctx):
    pid = new_product(1000, 500)
    drain(ctx["live"])
    big = order("customer3", [(pid, 101)])
    drain(ctx["live"])
    assert state(ctx, big) == "held" and stock(pid) == 500
    # fiyat hatası geri alınmadan önce verilen sipariş
    A("editor1", "PATCH", f"/products/{pid}/price", json={"price_cents": 5})         # hatalı fiyat
    cheap = order("customer1", [(pid, 1)])                                           # hatalı fiyattan sipariş
    drain(ctx["live"])
    assert price(pid) == 1000                                                        # fiyat geri alındı
    assert state(ctx, cheap) == "held"                                               # hatalı fiyatlı sipariş insana gitti
    assert any("order_price_deviation" in a["summary"] for a in approvals(ctx, "review"))


# =====================================================================
# 12. Mutabakat ve denetim kaydı
# =====================================================================
def test_reconcile_finds_drift_and_audit_chain_detects_tampering(ctx):
    live = ctx["live"]
    assert live.reconcile() == []                                   # her şey tutarlı
    # birisi faturayı agent'a haber vermeden iptal etti
    oid, _ = ctx["completed_order"]
    pid = new_product(1000, 5)
    drain(live)
    o = order("customer1", [(pid, 1)])
    drain(live)
    assert svc("bil", "POST", f"/invoices/{o}/void", json={"reason": "elle"}).status_code == 200
    found = dict(live.reconcile())
    assert "invoice_not_issued" in found[o]
    assert any(a["kind"] == "reconcile_mismatch" and a["ref"] == f"order:{o}" for a in approvals(ctx))
    live.reconcile()
    assert len([a for a in approvals(ctx, "reconcile_mismatch") if a["ref"] == f"order:{o}"]) == 1   # tekrar kayıt açmaz

    ok, n, msg = ctx["store"].verify_audit()
    assert ok and n > 100, msg
    # kayıt değiştirilirse ya da silinirse zincir bozulur
    victim = ctx["store"].one("SELECT id, message FROM audit_log WHERE id = (SELECT min(id) + 50 FROM audit_log)")
    ctx["store"].x("UPDATE audit_log SET message = 'gizlendi' WHERE id = %s", (victim["id"],))
    assert ctx["store"].verify_audit()[0] is False
    ctx["store"].x("UPDATE audit_log SET message = %s WHERE id = %s", (victim["message"], victim["id"]))   # sonraki testler için onar
    assert ctx["store"].verify_audit()[0] is True
