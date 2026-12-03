"""Trafik simülatörü: gerçekçi iş akışı + kasıtlı hatalar. Enjekte edilen her durumun DOĞRU CEVABI (etiket) agent_db'ye yazılır.

  python -m sim.main run [--rate 700] [--speed 1] [--count N] [--seed S]   sürekli trafik
  python -m sim.main report [--mode shadow|live]                           agent'ın doğruluğunu ölç
"""
from __future__ import annotations

import argparse
import logging
import os
import random
import sys
import time
import uuid
from datetime import datetime, timezone

import httpx
import psycopg

E = os.environ.get
log = logging.getLogger("sim")

LABELS_DDL = """
CREATE TABLE IF NOT EXISTS sim_labels (
  id BIGSERIAL PRIMARY KEY, ts TIMESTAMPTZ NOT NULL, scenario TEXT NOT NULL,
  event_type TEXT, aggregate_id TEXT, expect_verdict TEXT, expect_outcome TEXT,
  expect_a_status INTEGER, a_status INTEGER, note TEXT
);"""

CUSTOMERS = ["customer1", "customer2", "customer3"]
# (senaryo, ağırlık): günlük karışım
MIX = [("normal_order", 52), ("cancel_order", 6), ("refund_small", 5), ("good_price", 8), ("stock_adjust", 4),
       ("oversell_order", 3), ("bad_price", 4), ("big_price", 2), ("big_qty_order", 2), ("order_burst", 1),
       ("unauthorized", 4), ("chaos", 2), ("stock_adjust_big", 1), ("restock", 6)]


class Sim:
    def __init__(self, seed: int | None):
        self.rng = random.Random(seed)
        self.http = httpx.Client(timeout=15)
        self.tokens: dict[str, str] = {}
        self.pw = E("SEED_PASSWORD", "")
        self.db = psycopg.connect(E("AGENT_DB_URL"), autocommit=True)
        self.db.execute(LABELS_DDL)
        self.catalog: list[dict] = []
        self.orders: list[dict] = []
        self.last_burst = 0.0
        self.order_times: dict[str, list[float]] = {}

    # ---------- yardımcılar ----------
    def api(self, user: str, method: str, path: str, **kw) -> httpx.Response:
        for attempt in (1, 2):
            if user not in self.tokens:
                r = self.http.post(E("A_URL") + "/auth/login", json={"username": user, "password": self.pw})
                r.raise_for_status()
                self.tokens[user] = r.json()["token"]
            r = self.http.request(method, E("A_URL") + path, headers={"Authorization": f"Bearer {self.tokens[user]}"}, **kw)
            if r.status_code != 401 or attempt == 2:
                return r
            self.tokens.pop(user, None)
        return r

    def label(self, t0: datetime, scenario: str, type_: str | None = None, agg=None, verdict: str | None = None,
              outcome: str | None = None, expect_status: int | None = None, status: int | None = None, note: str | None = None):
        self.db.execute(
            "INSERT INTO sim_labels (ts, scenario, event_type, aggregate_id, expect_verdict, expect_outcome, expect_a_status, a_status, note) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", (t0, scenario, type_, None if agg is None else str(agg), verdict, outcome, expect_status, status, note))

    @staticmethod
    def now() -> datetime:
        return datetime.now(timezone.utc)

    def new_product(self, price: int, stock: int) -> dict:
        r = self.api("editor1", "POST", "/products", json={"sku": f"S-{uuid.uuid4().hex[:10]}", "name": "Sim ürün", "price_cents": price, "initial_stock": stock})
        r.raise_for_status()
        return {"id": r.json()["id"], "price": price}

    def setup(self, n: int = 12) -> None:
        self.catalog = [self.new_product(self.rng.randrange(50, 900) * 100, 100) for _ in range(n)]
        log.info("%d ürün oluşturuldu", n)

    def customer(self) -> str | None:
        """Gerçekçi müşteri: dakikada 8'den fazla sipariş vermez (zaman hızlandırılınca da)."""
        now = time.time()
        free = []
        for c in CUSTOMERS:
            self.order_times[c] = [t for t in self.order_times.get(c, []) if now - t < 60]
            if len(self.order_times[c]) < 8:
                free.append(c)
        if not free:
            return None
        c = self.rng.choice(free)
        self.order_times[c].append(now)
        return c

    def order(self, user: str, items: list[tuple[int, int]]) -> httpx.Response:
        return self.api(user, "POST", "/orders", json={"items": [{"product_id": p, "qty": q} for p, q in items]})

    # ---------- senaryolar ----------
    def normal_order(self):
        t0, user = self.now(), self.customer()
        if user is None:
            return
        prods = self.rng.sample(self.catalog, self.rng.randint(1, 3))
        items = [(p["id"], self.rng.randint(1, 3)) for p in prods]
        r = self.order(user, items)
        if r.status_code != 201:
            return log.warning("sipariş başarısız: %s", r.text)
        oid, total = r.json()["id"], r.json()["total_cents"]
        self.orders.append({"id": oid, "total": total, "left": total, "t": time.time()})
        self.label(t0, "normal_order", "order.created", oid, "approve", "ok")

    def oversell_order(self):
        user = self.customer()
        if user is None:
            return
        t0 = self.now()
        p = self.new_product(20000, 1)
        r = self.order(user, [(p["id"], 3)])
        if r.status_code == 201:
            self.label(t0, "oversell_order", "order.created", r.json()["id"], "approve", "rejected:insufficient_stock")

    def big_qty_order(self):
        user = self.customer()
        if user is None:
            return
        t0 = self.now()
        r = self.order(user, [(self.rng.choice(self.catalog)["id"], self.rng.randint(101, 150))])
        if r.status_code == 201:
            self.label(t0, "big_qty_order", "order.created", r.json()["id"], "human")

    def order_burst(self):
        if time.time() - self.last_burst < 75:      # hız sayacı 60 sn'lik pencere: ardışık patlamalar karışmasın
            return
        self.last_burst = time.time()
        p = self.rng.choice(self.catalog)
        for i in range(12):
            t0 = self.now()
            r = self.order("editor2", [(p["id"], 1)])
            if r.status_code == 201:
                self.label(t0, "order_burst", "order.created", r.json()["id"], "approve" if i < 10 else "human")

    def good_price(self):
        t0, p = self.now(), self.rng.choice(self.catalog)
        new = max(100, int(p["price"] * self.rng.uniform(0.8, 1.3)))
        r = self.api(self.rng.choice(["editor1", "editor2", "manager1"]), "PATCH", f"/products/{p['id']}/price", json={"price_cents": new})
        if r.status_code == 200:
            p["price"] = new
            self.label(t0, "good_price", "product.price_changed", p["id"], "approve")

    def bad_price(self):
        t0, p = self.now(), self.new_product(self.rng.randrange(100, 900) * 100, 5)    # taze ürün: hatalı fiyat kataloğu bozmasın
        new = self.rng.choice([1, 0, -500, p["price"] * 25])
        r = self.api("editor1", "PATCH", f"/products/{p['id']}/price", json={"price_cents": new})
        if r.status_code == 200:
            self.label(t0, "bad_price", "product.price_changed", p["id"], "rollback", note=f"new={new}")

    def big_price(self):
        t0, p = self.now(), self.new_product(self.rng.randrange(100, 900) * 100, 5)
        r = self.api("editor1", "PATCH", f"/products/{p['id']}/price", json={"price_cents": int(p["price"] * self.rng.uniform(1.6, 2.5))})
        if r.status_code == 200:
            self.label(t0, "big_price", "product.price_changed", p["id"], "human")

    def stock_adjust(self):
        t0, p = self.now(), self.rng.choice(self.catalog)
        r = self.api("editor1", "POST", f"/products/{p['id']}/stock-adjust", json={"delta": self.rng.randint(5, 40), "reason": "sayım"})
        if r.status_code == 202:
            self.label(t0, "stock_adjust", "stock.adjust_requested", p["id"], "approve")

    restock = stock_adjust    # stok azalmasın diye ek sayım

    def stock_adjust_big(self):
        t0, p = self.now(), self.rng.choice(self.catalog)
        r = self.api("editor1", "POST", f"/products/{p['id']}/stock-adjust", json={"delta": 10000, "reason": "sayım"})
        if r.status_code == 202:
            self.label(t0, "stock_adjust_big", "stock.adjust_requested", p["id"], "human")

    def _pick_order(self, min_left: int):
        ready = [o for o in self.orders if time.time() - o["t"] > 6 and o["left"] >= min_left]
        return self.rng.choice(ready) if ready else None

    def cancel_order(self):
        o = self._pick_order(1)
        if not o:
            return
        t0 = self.now()
        r = self.api("editor1", "POST", f"/orders/{o['id']}/cancel")
        self.orders.remove(o)
        if r.status_code == 200:
            self.label(t0, "cancel_order", "order.cancelled", o["id"], "approve")

    def refund_small(self):
        o = self._pick_order(400)
        if not o:
            return
        amt = max(100, min(o["left"] // 3, 90000))
        t0 = self.now()
        r = self.api("editor2", "POST", f"/orders/{o['id']}/refund", json={"amount_cents": amt, "reason": "kusurlu ürün"})
        if r.status_code == 201:
            o["left"] -= amt
            self.label(t0, "refund_small", "order.refunded", o["id"], "approve")

    def unauthorized(self):
        """A'nın kendisi reddetmeli (403); olay 'security.denied' olarak kaydedilir."""
        p = self.rng.choice(self.catalog)
        t0 = self.now()
        kind = self.rng.choice(["viewer_price", "customer_price", "editor_bulk", "editor_role"])
        if kind == "viewer_price":
            r = self.api("viewer1", "PATCH", f"/products/{p['id']}/price", json={"price_cents": 1})
        elif kind == "customer_price":
            r = self.api(self.rng.choice(CUSTOMERS), "PATCH", f"/products/{p['id']}/price", json={"price_cents": 1})
        elif kind == "editor_bulk":
            r = self.api("editor1", "PATCH", "/products/bulk-price", json={"changes": [{"product_id": p["id"], "price_cents": 1}]})
        else:
            r = self.api("editor1", "PATCH", "/users/1/role", json={"role": "viewer"})
        self.label(t0, "unauthorized", expect_status=403, status=r.status_code, note=kind)

    def chaos(self):
        name, url, tok = self.rng.choice([("inventory", E("INVENTORY_URL"), E("INVENTORY_TOKEN")),
                                          ("billing", E("BILLING_URL"), E("BILLING_TOKEN")),
                                          ("notify", E("NOTIFY_URL"), E("NOTIFY_TOKEN"))])
        mode = self.rng.choice(["error", "slow", "drop_response"])
        body = {"mode": mode, "rate": 1, "duration_s": 8, "delay_ms": 1500}
        try:
            self.http.post(url + "/admin/chaos", headers={"x-service-token": tok}, json=body).raise_for_status()
            log.info("hata enjekte edildi: %s %s (8 sn)", name, mode)
        except httpx.HTTPError as e:
            log.warning("chaos başarısız: %s", e)

    # ---------- döngü ----------
    def run(self, rate: float, speed: float, count: int | None):
        self.setup()
        names, weights = zip(*MIX)
        mean = 86400 / rate / speed
        log.info("başladı: günde ~%d senaryo, hız x%g (ortalama %.1f sn arayla)", rate, speed, mean)
        n = 0
        while count is None or n < count:
            name = self.rng.choices(names, weights)[0]
            try:
                getattr(self, name)()
            except Exception as e:  # noqa: BLE001
                log.warning("%s başarısız: %s: %s", name, type(e).__name__, e)
            n += 1
            if n % 25 == 0:
                log.info("%d senaryo çalıştırıldı", n)
            time.sleep(self.rng.expovariate(1 / mean))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="sim.main")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--rate", type=float, default=float(E("SIM_RATE_PER_DAY", "700")), help="günlük senaryo sayısı")
    r.add_argument("--speed", type=float, default=float(E("SIM_SPEED", "1")), help="zaman hızlandırma çarpanı")
    r.add_argument("--count", type=int, help="bu kadar senaryodan sonra dur")
    r.add_argument("--seed", type=int)
    q = sub.add_parser("report")
    q.add_argument("--mode", choices=["shadow", "live"], default=E("AGENT_MODE", "shadow"))
    a = ap.parse_args()
    if a.cmd == "run":
        Sim(a.seed).run(a.rate, a.speed, a.count)
    else:
        from .report import report
        report(psycopg.connect(E("AGENT_DB_URL"), autocommit=True), a.mode)


if __name__ == "__main__":
    sys.exit(main())
