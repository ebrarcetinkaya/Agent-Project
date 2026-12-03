"""Olay işleyicileri.

Her olay iki aşamadan geçer:
  decide(ev)   -> Decision   Sadece okur (A'dan okuma + kurallar). Gölge modunda da çalışır.
  execute(...)               B/C/D'ye yazar, doğrular. Sadece canlı modda çalışır.

Karar türleri (verdict):
  approve   uygula
  reject    uygulama (istek reddedilir), gerekirse alarm
  rollback  A'daki hatalı değişikliği geri al
  human     insana devret (onay kuyruğuna yazılır, otomatik bir şey yapılmaz)
  ignore    sadece kaydet
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from . import resolutions, rules
from .clients import AClient, BillingClient, InventoryClient, NotifyClient, Permanent, Transient
from .config import Config
from .store import Store

log = logging.getLogger("agent.handlers")


@dataclass
class Decision:
    verdict: str
    reasons: list[str] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    alert: bool = False                       # güvenlik alarmı mı (yetkisiz/sahte/saldırı belirtisi)
    warnings: list[str] = field(default_factory=list)   # engellemeyen uyarılar


def _name(event_type: str) -> str:
    return event_type.replace(".", "_")


class Handlers:
    def __init__(self, cfg: Config, store: Store, a: AClient, inv: InventoryClient,
                 bil: BillingClient, noti: NotifyClient):
        self.cfg, self.t, self.store = cfg, cfg.thresholds, store
        self.a, self.inv, self.bil, self.noti = a, inv, bil, noti

    @property
    def mode(self) -> str:
        return self.cfg.mode

    def audit(self, kind: str, message: str, ev: dict | None = None, **data: Any) -> None:
        self.store.audit(self.mode, kind, message, ev["id"] if ev else None, data)

    # =====================================================================
    # Yetki
    # =====================================================================

    def authorize(self, ev: dict, action: str) -> tuple[bool, list[str], dict]:
        """Değişikliği yapan kişi bu işlemi yapmaya yetkili mi? (Agent A'ya körü körüne güvenmez.)"""
        atype = ev.get("actor_type")
        if atype == "system":
            if ev["type"] in rules.SYSTEM_EVENTS:
                return True, [], {}
            return False, ["system_actor_not_allowed"], {}
        if atype != "user" or ev.get("actor_id") is None:
            return False, ["missing_actor"], {}
        user = self.a.user(ev["actor_id"])
        if user is None:
            return False, ["unknown_actor"], {}
        role = ev.get("actor_role")
        if not rules.can(role, action):
            return False, ["role_not_permitted"], {"role": role, "action": action}
        info: dict[str, Any] = {"actor_role_now": user["role"], "actor_active_now": user["active"]}
        # Engellemeyen uyarı: olaydaki rol ile kullanıcının güncel rolü farklı ve rol değişikliği kaydı yok.
        if user["role"] != role and not self.store.has_event(self.mode, "user.role_changed", str(ev["actor_id"])):
            info["warnings"] = ["actor_role_mismatch"]
        return True, [], info

    # =====================================================================
    # KARAR aşaması
    # =====================================================================

    def decide(self, ev: dict) -> Decision:
        fn = getattr(self, "decide_" + _name(ev["type"]), None)
        if fn is None:
            return Decision("ignore", ["unknown_event_type"])
        dec = fn(ev)
        dec.data.setdefault("actor", {"type": ev.get("actor_type"), "id": ev.get("actor_id"), "role": ev.get("actor_role")})
        return dec

    def _with_info(self, dec: Decision, info: dict) -> Decision:
        dec.warnings += info.get("warnings", [])
        for k in ("actor_role_now", "actor_active_now"):
            if k in info:
                dec.data[k] = info[k]
        return dec

    def decide_product_created(self, ev: dict) -> Decision:
        p = ev["payload"]
        data = {"product_id": p["product_id"], "sku": p.get("sku"), "price_cents": p.get("price_cents")}
        ok, why, info = self.authorize(ev, "product.create")
        if not ok:
            return Decision("human", why, data=data, alert=True)
        verdict, reasons, _ = rules.evaluate_price_change(None, p.get("price_cents"), self.t)
        if verdict != "ok":
            return Decision("human", ["invalid_initial_price"] + reasons, data=data)
        data["initial_stock"] = p.get("initial_stock") or 0
        return self._with_info(Decision("approve", plan=["create_stock_record"], data=data), info)

    def decide_product_price_changed(self, ev: dict) -> Decision:
        p = ev["payload"]
        batch = p.get("batch_size") or 1
        baseline = self.store.get_baseline(self.mode, p["product_id"])
        # Kuralları olaydaki "eski fiyata" değil, agent'ın bildiği son KABUL EDİLMİŞ fiyata göre uygula:
        # biri hatalı fiyatı girip başkası düzelttiyse, düzeltme "sıçrama" gibi görünmesin.
        old = baseline if baseline is not None else p.get("old_price_cents")
        data = {"product_id": p["product_id"], "old": p.get("old_price_cents"), "restore_to": old,
                "new": p.get("new_price_cents"), "batch_id": p.get("batch_id"), "batch_size": batch}
        ok, why, info = self.authorize(ev, "product.price_bulk" if batch > 1 else "product.price")
        if not ok:
            return Decision("rollback", why, ["restore_price"], data, alert=True)
        verdict, reasons, extra = rules.evaluate_price_change(old, data["new"], self.t)
        data.update(extra)
        if verdict == "rollback":
            return self._with_info(Decision("rollback", reasons, ["restore_price"], data), info)
        if batch > self.t.bulk_human_count:
            data["approval_ref"] = f"batch:{data['batch_id']}"
            return self._with_info(Decision("human", ["bulk_price_change"] + reasons, data=data), info)
        if verdict == "human":
            return self._with_info(Decision("human", reasons, data=data), info)
        return self._with_info(Decision("approve", data=data), info)

    def commit_baseline(self, ev: dict, dec: Decision) -> None:
        """Olay başarıyla işlendikten sonra, fiyatın yeni 'kabul edilmiş' değerini kaydeder (geri alınan fiyatlar hariç)."""
        if ev["type"] == "product.created" and dec.verdict == "approve":
            self.store.set_baseline(self.mode, dec.data["product_id"], dec.data["price_cents"])
        elif ev["type"] == "product.price_changed" and dec.verdict in ("approve", "human") and dec.data.get("new") is not None:
            self.store.set_baseline(self.mode, dec.data["product_id"], dec.data["new"])

    def decide_stock_adjust_requested(self, ev: dict) -> Decision:
        p = ev["payload"]
        data = {"product_id": p["product_id"], "delta": p["delta"], "reason": p.get("reason")}
        ok, why, info = self.authorize(ev, "stock.adjust")
        if not ok:
            return Decision("reject", why, data=data, alert=True)
        if abs(p["delta"]) > self.t.stock_adjust_human_abs:
            return self._with_info(Decision("human", ["large_stock_adjustment"], data=data), info)
        return self._with_info(Decision("approve", plan=["apply_stock_adjustment"], data=data), info)

    def decide_order_created(self, ev: dict) -> Decision:
        p = ev["payload"]
        oid = p["order_id"]
        data: dict[str, Any] = {"order_id": oid, "customer_id": p.get("customer_id")}
        ok, why, info = self.authorize(ev, "order.create")
        if not ok:
            return Decision("human", why, data=data, alert=True)
        order = self.a.order(oid)
        problems = rules.order_consistency(p, order)
        if problems == ["order_already_cancelled_in_source"]:
            # Sipariş, agent işlemeden önce iptal edilmiş: zararsız yarış durumu. Sonraki order.cancelled olayı "geri alınacak bir şey yok" der.
            return Decision("ignore", ["cancelled_before_processing"], data=data)
        if problems:
            return Decision("human", problems, data=data, alert=True)
        lines = order["items"]
        prices: dict[int, int | None] = {}
        for pid in {l["product_id"] for l in lines}:
            prod = self.a.product(pid)
            prices[pid] = prod["price_cents"] if prod else None
        in_window = self.store.count_events(self.mode, "order.created", str(ev.get("actor_id")), ev["created_at"], 60)
        reasons = rules.evaluate_order(lines, prices, in_window, self.t)
        data.update(total_cents=order["total_cents"], lines=lines, orders_last_minute=in_window)
        short = self._stock_shortage(lines)
        if short:
            # Stok açıkça yetmiyor: insana sormanın anlamı yok. Başka bir işaret varsa da kayda yazılır.
            data.update(reserve_lines=rules.reserve_lines(lines), oversell_detail=short, also_flagged=reasons)
            return self._with_info(Decision("reject", ["insufficient_stock"], data=data), info)
        if reasons:
            return self._with_info(Decision("human", reasons, data=data), info)
        data["reserve_lines"] = rules.reserve_lines(lines)
        plan = ["reserve_stock", "create_invoice", "create_shipment", "send_confirmation", "verify"]
        return self._with_info(Decision("approve", plan=plan, data=data), info)

    def _stock_shortage(self, lines: list[dict]) -> dict | None:
        """İstenen adet B'deki mevcut stoğu aşan ilk ürünü döner (yoksa None). Son söz yine B'nin oversell korumasındadır."""
        for l in rules.reserve_lines(lines):
            st = self.inv.get_stock(l["product_id"])
            if st is not None and st.get("quantity") is not None and l["qty"] > int(st["quantity"]):
                return {"product_id": l["product_id"], "requested": l["qty"], "available": int(st["quantity"])}
        return None

    def decide_order_cancelled(self, ev: dict) -> Decision:
        p = ev["payload"]
        data = {"order_id": p["order_id"]}
        ok, why, info = self.authorize(ev, "order.cancel")
        if not ok:
            return Decision("human", why, data=data, alert=True)
        return self._with_info(Decision(
            "approve", plan=["cancel_shipment", "release_stock", "void_invoice", "send_cancellation", "verify"], data=data), info)

    def decide_order_refunded(self, ev: dict) -> Decision:
        p = ev["payload"]
        oid, amount = p["order_id"], p["amount_cents"]
        data: dict[str, Any] = {"order_id": oid, "refund_id": p["refund_id"], "amount_cents": amount,
                                "restock": bool(p.get("restock"))}
        ok, why, info = self.authorize(ev, rules.refund_action(amount, self.t))
        if not ok:
            return Decision("human", why, data=data, alert=True)
        order = self.a.order(oid)
        if order is None:
            return Decision("human", ["order_missing_in_source"], data=data, alert=True)
        if order["refunded_cents"] > order["total_cents"] or amount > order["total_cents"]:
            return Decision("human", ["refund_exceeds_order_total"], data=data, alert=True)
        full = amount == order["total_cents"]
        data["full_refund"] = full
        if data["restock"] and not full:
            return self._with_info(Decision("human", ["partial_refund_restock_unclear"], data=data), info)
        plan = ["credit_note"] + (["restock"] if data["restock"] else []) + ["send_refund_notice", "verify"]
        return self._with_info(Decision("approve", plan=plan, data=data), info)

    def decide_user_created(self, ev: dict) -> Decision:
        p = ev["payload"]
        data = {"user_id": p["user_id"], "role": p["role"]}
        ok, why, info = self.authorize(ev, "user.manage")
        if not ok:
            return Decision("human", why, data=data, alert=True)
        if p["role"] == "owner" and ev.get("actor_type") != "system":
            return self._with_info(Decision("human", ["new_owner_created"], data=data), info)
        return self._with_info(Decision("approve", data=data), info)

    def decide_user_role_changed(self, ev: dict) -> Decision:
        p = ev["payload"]
        data = {"user_id": p["user_id"], "old_role": p["old_role"], "new_role": p["new_role"]}
        ok, why, info = self.authorize(ev, "user.manage")
        if not ok:
            return Decision("human", why, data=data, alert=True)
        risky = [r for r, cond in (("privilege_change_to_" + p["new_role"], p["new_role"] in ("owner", "manager")),
                                   ("self_role_change", ev.get("actor_id") == p["user_id"])) if cond]
        if risky:
            return self._with_info(Decision("human", risky, data=data), info)
        return self._with_info(Decision("approve", data=data), info)

    def decide_user_active_changed(self, ev: dict) -> Decision:
        p = ev["payload"]
        data = {"user_id": p["user_id"], "active": p["active"]}
        ok, why, info = self.authorize(ev, "user.manage")
        if not ok:
            return Decision("human", why, data=data, alert=True)
        return self._with_info(Decision("approve", data=data), info)

    def decide_security_denied(self, ev: dict) -> Decision:
        p = ev["payload"]
        n = self.store.count_events(self.mode, "security.denied", str(ev.get("actor_id")),
                                    ev["created_at"], self.t.denied_window_s)
        data = {"action": p.get("action"), "denied_in_window": n}
        if n == self.t.denied_alert_count:   # sadece eşiğe ulaşıldığı anda bir kez alarm
            data["approval_ref"] = f"denied:{ev.get('actor_id')}:{ev['id']}"
            return Decision("human", ["repeated_denied_access"], data=data, alert=True)
        return Decision("ignore", ["denied_recorded"], data=data)

    def decide_auth_login_failed(self, ev: dict) -> Decision:
        user = str(ev["payload"].get("username"))
        n = self.store.count_events(self.mode, "auth.login_failed", user, ev["created_at"], self.t.denied_window_s)
        data = {"username": user, "failed_in_window": n}
        if n == self.t.login_fail_alert_count:
            data["approval_ref"] = f"login:{user}:{ev['id']}"
            return Decision("human", ["repeated_login_failures"], data=data, alert=True)
        return Decision("ignore", ["login_failure_recorded"], data=data)

    # =====================================================================
    # UYGULAMA aşaması (sadece canlı mod)
    # =====================================================================

    def execute(self, ev: dict, dec: Decision) -> str:
        """Kararı uygular ve olayın sonucunu (ack metni) döner. Geçici hatada Transient fırlatır."""
        v = dec.verdict
        if v == "ignore":
            return "ignored:" + ",".join(dec.reasons)
        if v == "reject":
            return self._reject(ev, dec)
        if v == "rollback":
            return self._rollback(ev, dec)
        if v == "human":
            return self._human(ev, dec)
        fn = getattr(self, "exec_" + _name(ev["type"]), None)
        outcome = fn(ev, dec) if fn else "ok"
        for w in dec.warnings:
            self.store.add_approval("review", f"warn:{ev['id']}:{w}", ev["id"], f"{ev['type']}: {w}", {"warning": w, **dec.data})
        return outcome

    def _alert_details(self, ev: dict, dec: Decision) -> dict:
        return {"event_type": ev["type"], "reasons": dec.reasons, "data": dec.data}

    def _human(self, ev: dict, dec: Decision) -> str:
        kind = "security_alert" if dec.alert else "review"
        ref = dec.data.get("approval_ref") or f"evt:{ev['id']}"
        created = self.store.add_approval(kind, ref, ev["id"], f"{ev['type']}: {', '.join(dec.reasons)}",
                                          self._alert_details(ev, dec))
        if ev["type"] == "order.created":
            d = dec.data
            self.store.save_order_state(d["order_id"], "held", {"reasons": dec.reasons, "total_cents": d.get("total_cents")})
        elif ev["type"] == "order.refunded":
            # İade A'da yapıldı ama C'ye insan onayı olmadan yazılmayacak: mutabakat bunu "sapma" saymasın.
            d = dec.data
            st = self.store.get_order_state(d["order_id"])
            if st:
                steps = dict(st["steps"])
                steps["refunds_on_hold"] = {**steps.get("refunds_on_hold", {}), str(d["refund_id"]): d["amount_cents"]}
                self._save(d["order_id"], st["status"], steps)
        self.audit("human", f"insana devredildi: {', '.join(dec.reasons)}", ev, approval_kind=kind, ref=ref, new=created)
        return f"needs_human:{kind}"

    def _reject_stock(self, ev: dict, dec: Decision) -> str:
        """Stoğu aşan sipariş: insana sormadan reddet, A'da iptal et, müşteriye haber ver. Nedeni kayıtlarda açıkça yazılır."""
        d, oid = dec.data, dec.data["order_id"]
        st = self.store.get_order_state(oid)
        if st and st["status"] in ("completed", "cancelled", "rejected", "failed"):
            return f"already_{st['status']}"
        steps: dict[str, Any] = dict(st["steps"]) if st else {}
        steps.update(reserve_lines=d["reserve_lines"], total_cents=d["total_cents"], oversold=True,
                     oversell_detail=d["oversell_detail"], rejected_by="agent_stock_precheck")
        if d.get("also_flagged"):
            steps["also_flagged"] = d["also_flagged"]
        self._save(oid, "processing", steps)
        return self._finish_oversell(ev, d, steps)

    def _reject(self, ev: dict, dec: Decision) -> str:
        if ev["type"] == "order.created" and dec.reasons == ["insufficient_stock"]:
            return self._reject_stock(ev, dec)
        if dec.alert:
            self.store.add_approval("security_alert", f"evt:{ev['id']}", ev["id"],
                                    f"{ev['type']}: {', '.join(dec.reasons)}", self._alert_details(ev, dec))
        self.audit("reject", f"reddedildi: {', '.join(dec.reasons)}", ev, alert=dec.alert)
        return "rejected:" + ",".join(dec.reasons)

    def _rollback(self, ev: dict, dec: Decision) -> str:
        d = dec.data
        pid, bad, good = d["product_id"], d["new"], d["restore_to"]
        cur = self.a.product(pid)
        if cur is None or cur["price_cents"] != bad:
            # Arada başka biri fiyatı değiştirmiş: üstüne yazmak yeni değişikliği ezerdi.
            self.store.add_approval("review", f"evt:{ev['id']}", ev["id"], "fiyat geri alınamadı: fiyat bu arada değişmiş",
                                    {"product_id": pid, "bad": bad, "wanted": good, "current": cur and cur["price_cents"]})
            self.audit("rollback_skipped", "geri alma atlandı: güncel fiyat olaydaki fiyattan farklı", ev, current=cur and cur["price_cents"])
            return "needs_human:rollback_skipped"
        r = self.a.set_price(pid, good, "agent_rollback:" + ",".join(dec.reasons))
        if not r.ok:
            raise Permanent(f"fiyat geri alınamadı: {r.status} {r.body}")
        after = self.a.product(pid)
        verified = bool(after and after["price_cents"] == good)
        self.audit("rollback", f"fiyat geri alındı {bad} -> {good}", ev, product_id=pid, reasons=dec.reasons, verified=verified)
        if dec.alert:
            self.store.add_approval("security_alert", f"evt:{ev['id']}", ev["id"],
                                    f"{ev['type']}: {', '.join(dec.reasons)}", self._alert_details(ev, dec))
        if not verified:
            self.store.add_approval("review", f"verify:{ev['id']}", ev["id"], "geri alma doğrulanamadı", {"product_id": pid})
        return "rolled_back:" + ",".join(dec.reasons)

    # ---------- ürün ----------

    def exec_product_created(self, ev: dict, dec: Decision) -> str:
        d = dec.data
        r = self.inv.create_stock(f"evt{ev['id']}-stock-create", d["product_id"], d["sku"], d["initial_stock"])
        if not (r.status == 201 or (r.status == 409 and r.error() == "stock_exists")):
            raise Permanent(f"stok kaydı açılamadı: {r.status} {r.body}")
        st = self.inv.get_stock(d["product_id"])
        if not st or st["sku"] != d["sku"]:
            self.store.add_approval("verification_failed", f"product:{d['product_id']}", ev["id"], "stok kaydı doğrulanamadı", d)
            return "completed_with_issues"
        self.audit("action", "stok kaydı açıldı", ev, product_id=d["product_id"], quantity=st["quantity"])
        return "ok"

    def exec_stock_adjust_requested(self, ev: dict, dec: Decision) -> str:
        d, eid = dec.data, ev["id"]
        ref = f"adjust:{eid}"
        r = self.inv.adjust(f"evt{eid}-adjust", d["product_id"], d["delta"], "manual:" + str(d.get("reason") or ""), ref)
        if r.status == 409 and r.error() == "insufficient_stock":
            self.audit("reject", "stok düzeltmesi reddedildi: yetersiz stok", ev, available=r.body.get("available"))
            return "rejected:insufficient_stock"
        if r.status == 404:
            self.store.add_approval("review", f"evt:{eid}", eid, "stok kaydı yok", d)
            return "needs_human:stock_record_missing"
        if not (r.ok or (r.status == 409 and r.error() == "duplicate_ref")):
            raise Permanent(f"stok düzeltmesi: {r.status} {r.body}")
        moves = [m for m in self.inv.movements(ref) if m["ref"] == ref]
        if len(moves) != 1 or moves[0]["delta"] != d["delta"]:
            self.store.add_approval("verification_failed", f"evt:{eid}", eid, "stok hareketi doğrulanamadı", d)
            return "completed_with_issues"
        self.audit("action", "stok düzeltmesi uygulandı", ev, product_id=d["product_id"], delta=d["delta"])
        return "ok"

    # ---------- sipariş: ortak yardımcılar ----------

    def _save(self, oid: int, status: str, steps: dict) -> None:
        self.store.save_order_state(oid, status, steps)

    def _release_stock(self, eid: int, oid: int, status: str, steps: dict) -> None:
        if steps.get("restocked"):      # iade ile zaten geri eklenmiş
            return
        reserved, released = set(steps.get("reserved", [])), set(steps.get("released", []))
        for l in steps.get("reserve_lines", []):
            pid = l["product_id"]
            if pid not in reserved or pid in released:
                continue
            r = self.inv.adjust(f"evt{eid}-release-{pid}", pid, l["qty"], "order_release", f"order:{oid}:release")
            if not (r.ok or (r.status == 409 and r.error() == "duplicate_ref")):
                raise Permanent(f"stok geri bırakılamadı: {r.status} {r.body}")
            released.add(pid)
            steps["released"] = sorted(released)
            self._save(oid, status, steps)

    def _notify(self, ev: dict, oid: int, customer_id: int | None, template: str, dedupe: str, data: dict | None = None) -> None:
        r = self.noti.notify(f"evt{ev['id']}-notify-{template}", oid, customer_id, template, dedupe, data)
        if not (r.status == 201 or (r.status == 409 and r.error() == "duplicate_notification")):
            raise Permanent(f"bildirim: {r.status} {r.body}")

    def verify_order_snapshot(self, oid: int, status: str, steps: dict) -> list[str]:
        """Siparişin A, B, C, D'deki durumu birbiriyle tutarlı mı? (Hem işlem sonrası hem mutabakatta kullanılır.)"""
        src = self.a.order(oid)
        if src is None:
            return ["order_missing_in_source"]
        issues: list[str] = []
        reserve: dict[int, int] = {}
        release: dict[int, int] = {}
        for m in self.inv.movements(f"order:{oid}:"):
            if m["ref"] == f"order:{oid}:reserve":
                reserve[m["product_id"]] = reserve.get(m["product_id"], 0) - m["delta"]
            elif m["ref"] == f"order:{oid}:release":
                release[m["product_id"]] = release.get(m["product_id"], 0) + m["delta"]
        expected = {l["product_id"]: l["qty"] for l in steps.get("reserve_lines", [])}
        if status == "completed":
            if src["status"] != "placed":
                issues.append("source_status_not_placed")
            if reserve != expected:
                issues.append("stock_reservation_mismatch")
            if release:
                issues.append("unexpected_stock_release")
            inv = self.bil.get_invoice(oid)
            if inv is None:
                issues.append("invoice_missing")
            else:
                if inv["status"] != "issued":
                    issues.append("invoice_not_issued")
                if inv["total_cents"] != steps.get("total_cents"):
                    issues.append("invoice_total_mismatch")
                on_hold = sum(steps.get("refunds_on_hold", {}).values())
                if inv["credited_cents"] != src["refunded_cents"] - on_hold:
                    issues.append("credited_vs_refunded_mismatch")
            ship = self.noti.get_shipment(oid)
            if ship is None or ship["status"] not in ("created", "handed_over"):
                issues.append("shipment_missing_or_invalid")
            if not any(n["template"] == "order_confirmed" for n in self.noti.notifications(oid)):
                issues.append("confirmation_missing")
        elif status in ("cancelled", "rejected"):
            if src["status"] != "cancelled":
                issues.append("source_status_not_cancelled")
            if not steps.get("restocked"):
                net = {pid: reserve.get(pid, 0) - release.get(pid, 0) for pid in set(reserve) | set(release)}
                if any(net.values()):
                    issues.append("stock_not_restored")
            if steps.get("invoiced"):
                inv = self.bil.get_invoice(oid)
                if inv is None or inv["status"] != "voided":
                    issues.append("invoice_not_voided")
            if steps.get("shipment"):
                ship = self.noti.get_shipment(oid)
                if ship is not None and ship["status"] == "created":
                    issues.append("shipment_not_cancelled")
        return issues

    def _verify_and_record(self, ev: dict, oid: int, status: str, steps: dict) -> list[str]:
        issues = self.verify_order_snapshot(oid, status, steps)
        if issues:
            self.store.add_approval("verification_failed", f"order:{oid}", ev["id"],
                                    f"sipariş {oid} doğrulanamadı: {', '.join(issues)}", {"order_id": oid, "issues": issues})
            self.audit("verification_failed", f"sipariş {oid} tutarsız", ev, order_id=oid, issues=issues)
        else:
            self.audit("verified", f"sipariş {oid} A/B/C/D arasında tutarlı", ev, order_id=oid, status=status)
        return issues

    # ---------- sipariş oluştu ----------

    def exec_order_created(self, ev: dict, dec: Decision) -> str:
        d, eid = dec.data, ev["id"]
        oid = d["order_id"]
        st = self.store.get_order_state(oid)
        if st and st["status"] in ("completed", "cancelled", "rejected", "failed"):
            return f"already_{st['status']}"          # çökme sonrası yeniden oynatma
        steps: dict[str, Any] = dict(st["steps"]) if st else {}
        steps.setdefault("reserve_lines", d["reserve_lines"])
        steps["total_cents"] = d["total_cents"]
        self._save(oid, "processing", steps)

        if steps.get("oversold"):
            return self._finish_oversell(ev, d, steps)

        # 1) Stok düş (oversell koruması B'nin içinde: tek SQL ifadesinde kontrol+düşüş)
        reserved = set(steps.get("reserved", []))
        for l in steps["reserve_lines"]:
            pid = l["product_id"]
            if pid in reserved:
                continue
            r = self.inv.adjust(f"evt{eid}-stock-{pid}", pid, -l["qty"], "order", f"order:{oid}:reserve")
            if r.ok or (r.status == 409 and r.error() == "duplicate_ref"):
                reserved.add(pid)
                steps["reserved"] = sorted(reserved)
                self._save(oid, "processing", steps)
            elif r.status == 409 and r.error() == "insufficient_stock":
                steps["oversold"] = True
                steps["oversell_detail"] = {"product_id": pid, "requested": l["qty"], "available": r.body.get("available")}
                self._save(oid, "processing", steps)
                return self._finish_oversell(ev, d, steps)
            else:
                return self._fail_order(ev, oid, steps, f"stok düşülemedi ürün {pid}: {r.status} {r.body}")
        self.audit("action", "stok düşüldü", ev, order_id=oid, lines=steps["reserve_lines"])

        # 2) Fatura
        if not steps.get("invoiced"):
            r = self.bil.create_invoice(f"evt{eid}-invoice", oid, d["customer_id"],
                                        [{k: l[k] for k in ("product_id", "sku", "qty", "unit_price_cents")} for l in d["lines"]],
                                        d["total_cents"])
            if not (r.status == 201 or (r.status == 409 and r.error() == "invoice_exists")):
                return self._fail_order(ev, oid, steps, f"fatura kesilemedi: {r.status} {r.body}")
            steps["invoiced"] = True
            self._save(oid, "processing", steps)
            self.audit("action", "fatura kesildi", ev, order_id=oid, total_cents=d["total_cents"])

        # 3) Kargo kaydı
        if not steps.get("shipment"):
            items = [{"product_id": l["product_id"], "sku": l["sku"], "qty": l["qty"]} for l in d["lines"]]
            r = self.noti.create_shipment(f"evt{eid}-shipment", oid, items)
            if not (r.status == 201 or (r.status == 409 and r.error() == "shipment_exists")):
                return self._fail_order(ev, oid, steps, f"kargo kaydı açılamadı: {r.status} {r.body}")
            steps["shipment"] = True
            self._save(oid, "processing", steps)
            self.audit("action", "kargo kaydı açıldı", ev, order_id=oid)

        # 4) Müşteriye onay bildirimi
        if not steps.get("notified"):
            self._notify(ev, oid, d["customer_id"], "order_confirmed", f"order:{oid}:order_confirmed",
                         {"total_cents": d["total_cents"]})
            steps["notified"] = True
            self._save(oid, "processing", steps)

        # 5) Doğrula, sonra tamamla
        self._save(oid, "completed", steps)
        issues = self._verify_and_record(ev, oid, "completed", steps)
        return "completed_with_issues" if issues else "ok"

    def _finish_oversell(self, ev: dict, d: dict, steps: dict) -> str:
        """Stok yetmedi: düşülenleri geri bırak, siparişi A'da iptal et, müşteriye haber ver."""
        eid, oid = ev["id"], d["order_id"]
        self._release_stock(eid, oid, "processing", steps)
        r = self.a.cancel_order(oid, "insufficient_stock")
        if not r.ok:
            raise Permanent(f"sipariş iptal edilemedi: {r.status} {r.body}")
        self._notify(ev, oid, d["customer_id"], "order_cancelled", f"order:{oid}:order_cancelled",
                     {"reason": "insufficient_stock"})
        self._save(oid, "rejected", steps)
        det = steps.get("oversell_detail") or {}
        if steps.get("rejected_by") == "agent_stock_precheck":
            msg = (f"stok yetersiz (istenen {det.get('requested')}, mevcut {det.get('available')}): "
                   "sipariş agent tarafından otomatik reddedildi ve iptal edildi")
        else:
            msg = "stok yetersiz: sipariş iptal edildi, düşülen stok geri bırakıldı"
        self.audit("oversell", msg, ev, order_id=oid, detail=det, also_flagged=steps.get("also_flagged"))
        self._verify_and_record(ev, oid, "rejected", steps)
        return "rejected:insufficient_stock"

    def _fail_order(self, ev: dict, oid: int, steps: dict, error: str) -> str:
        """Kalıcı hata: yapılanları geri al (telafi), insana bildir."""
        comp = self._compensate(ev, oid, steps)
        self._save(oid, "failed", steps)
        self.store.add_approval("order_failed", f"order:{oid}", ev["id"], f"sipariş {oid} işlenemedi: {error}",
                                {"order_id": oid, "error": error, "compensation": comp})
        self.audit("order_failed", error, ev, order_id=oid, compensation=comp)
        return "escalated:order_failed"

    def _compensate(self, ev: dict, oid: int, steps: dict) -> dict:
        """Elinden geleni geri alır; hangi adımların başarısız olduğunu raporlar (hata fırlatmaz)."""
        out: dict[str, Any] = {}
        eid = ev["id"]
        try:
            self._release_stock(eid, oid, "processing", steps)
            out["stock_released"] = True
        except Exception as e:  # noqa: BLE001
            out["stock_released"] = f"başarısız: {e}"
        if steps.get("invoiced"):
            try:
                r = self.bil.void_invoice(f"evt{eid}-void", oid, "order_failed")
                out["invoice_voided"] = r.ok or r.error() == "already_voided"
            except Exception as e:  # noqa: BLE001
                out["invoice_voided"] = f"başarısız: {e}"
        if steps.get("shipment"):
            try:
                r = self.noti.cancel_shipment(f"evt{eid}-shipcancel", oid)
                out["shipment_cancelled"] = r.ok or r.error() == "already_cancelled"
            except Exception as e:  # noqa: BLE001
                out["shipment_cancelled"] = f"başarısız: {e}"
        return out

    def escalate(self, ev: dict, error: str) -> str:
        """Bir olay defalarca denenip hâlâ işlenemediyse: telafi + insana bildir. Sonra olay kapatılır."""
        comp: dict[str, Any] = {}
        if ev["type"] == "order.created":
            oid = ev["payload"]["order_id"]
            st = self.store.get_order_state(oid)
            steps = dict(st["steps"]) if st else {}
            if steps.get("reserve_lines"):
                comp = self._compensate(ev, oid, steps)
            self._save(oid, "failed", steps)
        self.store.add_approval("event_stuck", f"evt:{ev['id']}", ev["id"], f"{ev['type']} işlenemedi: {error}",
                                {"event_type": ev["type"], "error": error, "compensation": comp})
        self.audit("escalated", f"olay işlenemedi, insana devredildi: {error}", ev, compensation=comp)
        return "escalated:event_stuck"

    # ---------- sipariş iptal ----------

    def exec_order_cancelled(self, ev: dict, dec: Decision) -> str:
        eid, oid = ev["id"], dec.data["order_id"]
        st = self.store.get_order_state(oid)
        if st is None or st["status"] in ("held", "failed", "rejected"):
            self._save(oid, "cancelled", dict(st["steps"]) if st else {})   # hiç uygulanmamıştı, geri alınacak bir şey yok
            self.audit("action", "iptal: bu sipariş hiç uygulanmamıştı", ev, order_id=oid)
            return "ok_nothing_to_unwind"
        if st["status"] == "cancelled":
            return "already_cancelled"
        if st["status"] == "processing":
            raise Transient(f"sipariş {oid} hâlâ işleniyor")
        steps = dict(st["steps"])
        customer_id = ev["payload"].get("customer_id")

        ship = self.noti.get_shipment(oid)
        if ship and ship["status"] == "handed_over":
            return self._cancel_after_shipment(ev, oid)
        r = self.noti.cancel_shipment(f"evt{eid}-shipcancel", oid)
        if r.status == 409 and r.error() == "already_shipped":
            return self._cancel_after_shipment(ev, oid)
        if not (r.ok or r.status == 404 or r.error() == "already_cancelled"):
            raise Permanent(f"kargo iptali: {r.status} {r.body}")
        self.audit("action", "kargo iptal edildi", ev, order_id=oid)

        self._release_stock(eid, oid, "completed", steps)
        self.audit("action", "stok geri bırakıldı", ev, order_id=oid)

        r = self.bil.void_invoice(f"evt{eid}-void", oid, "order_cancelled")
        if not (r.ok or r.status == 404 or r.error() == "already_voided"):
            raise Permanent(f"fatura iptali: {r.status} {r.body}")
        self.audit("action", "fatura iptal edildi", ev, order_id=oid)

        if customer_id is None:
            order = self.a.order(oid)
            customer_id = order["user_id"] if order else None
        self._notify(ev, oid, customer_id, "order_cancelled", f"order:{oid}:order_cancelled", {"reason": "cancelled"})
        self._save(oid, "cancelled", steps)
        issues = self._verify_and_record(ev, oid, "cancelled", steps)
        return "completed_with_issues" if issues else "ok"

    def _cancel_after_shipment(self, ev: dict, oid: int) -> str:
        st = self.store.get_order_state(oid)
        steps = dict(st["steps"]) if st else {}
        steps["cancel_after_shipment"] = True          # mutabakat bu siparişi artık "sapma" saymaz: insan kararı bekleniyor
        self._save(oid, "completed", steps)
        self.store.add_approval("review", f"order:{oid}:cancel_after_shipment", ev["id"],
                                f"sipariş {oid} kargoya verildikten sonra iptal edildi: stok/fatura DEĞİŞTİRİLMEDİ",
                                {"order_id": oid})
        self.audit("human", "kargoya verilmiş sipariş iptal edildi, insan kararı gerekli", ev, order_id=oid)
        return "needs_human:cancel_after_shipment"

    # ---------- iade ----------

    def exec_order_refunded(self, ev: dict, dec: Decision) -> str:
        d, eid = dec.data, ev["id"]
        oid = d["order_id"]
        st = self.store.get_order_state(oid)
        if st is None or st["status"] != "completed":
            return self._human(ev, Decision("human", ["refund_on_unfulfilled_order"], data=d))
        steps = dict(st["steps"])
        r = self.bil.credit_note(f"evt{eid}-credit", oid, d["refund_id"], d["amount_cents"], ev["payload"].get("reason"))
        if r.status in (404, 422) or (r.status == 409 and r.error() == "invoice_voided"):
            return self._human(ev, Decision("human", ["credit_note_rejected_" + str(r.error())], data=d, alert=True))
        if not (r.ok or (r.status == 409 and r.error() == "duplicate_refund")):
            raise Permanent(f"iade faturası: {r.status} {r.body}")
        self.audit("action", "iade faturası kesildi", ev, order_id=oid, amount_cents=d["amount_cents"])

        if d["restock"]:
            for l in steps.get("reserve_lines", []):
                rr = self.inv.adjust(f"evt{eid}-restock-{l['product_id']}", l["product_id"], l["qty"],
                                     "refund_restock", f"refund:{d['refund_id']}:restock")
                if not (rr.ok or (rr.status == 409 and rr.error() == "duplicate_ref")):
                    raise Permanent(f"iade stoku: {rr.status} {rr.body}")
            steps["restocked"] = True
            self._save(oid, "completed", steps)
            self.audit("action", "iade edilen ürünler stoğa eklendi", ev, order_id=oid)

        order = self.a.order(oid)
        self._notify(ev, oid, order["user_id"] if order else None, "refund_issued",
                     f"refund:{d['refund_id']}", {"amount_cents": d["amount_cents"]})
        issues = self._verify_and_record(ev, oid, "completed", steps)
        return "completed_with_issues" if issues else "ok"

    # =====================================================================
    # Panodan verilen insan kararları
    # =====================================================================

    def resolve(self, row: dict) -> tuple[str, str]:
        """Bir onay kaydındaki insan kararını uygular. (durum, mesaj) döner: done | skipped | failed.
        Sadece ana döngüden çağrılır; yeniden denemek güvenlidir (idempotency anahtarları olay kimliğinden türer)."""
        decision, et = row["decision"], resolutions.event_type(row)
        if decision == "ack" or not resolutions.is_allowed({**row, "status": "pending"}, decision):
            return "done", "incelendi (otomatik işlem yok)"
        if self.mode != "live":
            return "skipped", "agent canlı modda değil: işlem uygulanmadı"
        ev = resolutions.synthetic_event(row)
        d = (row["details"] or {}).get("data") or {}
        fn = {"order.created": self._resolve_order, "product.price_changed": self._resolve_price,
              "stock.adjust_requested": self._resolve_stock}[et]
        return fn(row, ev, d, decision)

    def _resolve_order(self, row: dict, ev: dict, d: dict, decision: str) -> tuple[str, str]:
        oid = d["order_id"]
        st = self.store.get_order_state(oid)
        # "processing": önceki bir onay denemesi yarıda kalmış (geçici hata); onay yeniden denenebilir, ret denenemez
        # (kısmen düşülmüş stok olabilir).
        allowed = ("held", "processing") if decision == "approve" else ("held",)
        if st is None or st["status"] not in allowed:
            return "skipped", f"sipariş artık beklemede değil (durum: {st['status'] if st else 'kayıt yok'})"
        src = self.a.order(oid)
        if src is None or src["status"] != "placed":
            return "skipped", f"sipariş A'da artık 'placed' değil (durum: {src['status'] if src else 'yok'})"
        if decision == "approve":
            data = {"order_id": oid, "customer_id": d.get("customer_id"), "total_cents": d["total_cents"],
                    "lines": d["lines"], "reserve_lines": rules.reserve_lines(d["lines"])}
            outcome = self.execute_order_created(ev, data)
            if outcome.startswith("rejected:"):          # onaylandı ama stok yetmedi: sipariş iptal edildi, müşteri bilgilendirildi
                return "skipped", "stok yetersiz olduğu için sipariş iptal edildi (stok geri bırakıldı, müşteriye bildirildi)"
            return ("done" if outcome in ("ok", "completed_with_issues") else "failed"), f"sipariş işlendi: {outcome}"
        r = self.a.cancel_order(oid, "rejected_by_human")
        if not r.ok:
            raise Permanent(f"sipariş iptal edilemedi: {r.status} {r.body}")
        self._notify(ev, oid, d.get("customer_id"), "order_cancelled", f"order:{oid}:order_cancelled", {"reason": "rejected"})
        self._save(oid, "cancelled", dict(st["steps"]))
        return "done", "sipariş A'da iptal edildi, müşteriye bildirildi"

    def execute_order_created(self, ev: dict, data: dict) -> str:
        """Bekletilmiş siparişi normal akışla işler (karar zaten insandan geldi)."""
        return self.exec_order_created({**ev, "type": "order.created"}, Decision("approve", data=data))

    def _resolve_price(self, row: dict, ev: dict, d: dict, decision: str) -> tuple[str, str]:
        if decision == "approve":
            return "done", "fiyat değişikliği kabul edildi (geri yazılmadı)"
        pid, bad, good = d["product_id"], d["new"], d["restore_to"]
        cur = self.a.product(pid)
        if cur is None:
            return "skipped", "ürün A'da bulunamadı"
        if cur["price_cents"] == good:
            self.store.set_baseline(self.mode, pid, good)
            return "skipped", "fiyat zaten eski değerde"
        if cur["price_cents"] != bad:
            return "skipped", f"fiyat bu arada başkası tarafından değişmiş ({cur['price_cents']}): üstüne yazılmadı"
        r = self.a.set_price(pid, good, "human_rejected")
        if not r.ok:
            raise Permanent(f"fiyat geri yazılamadı: {r.status} {r.body}")
        self.store.set_baseline(self.mode, pid, good)
        return "done", f"fiyat geri yazıldı: {bad} -> {good}"

    def _resolve_stock(self, row: dict, ev: dict, d: dict, decision: str) -> tuple[str, str]:
        if decision == "reject":
            return "done", "stok düzeltmesi uygulanmadı"
        outcome = self.exec_stock_adjust_requested(ev, Decision("approve", data=d))
        return ("done" if outcome == "ok" else "failed"), f"stok düzeltmesi: {outcome}"


    # =====================================================================
    # Mutabakat: olay kaçırılsa bile sapmayı yakalar
    # =====================================================================

    def reconcile(self, limit: int = 200) -> list[tuple[int, list[str]]]:
        found: list[tuple[int, list[str]]] = []
        for row in self.store.recent_orders(("completed", "cancelled", "rejected"), limit):
            if row["steps"].get("cancel_after_shipment"):
                continue
            issues = self.verify_order_snapshot(row["order_id"], row["status"], row["steps"])
            if issues:
                found.append((row["order_id"], issues))
        return found
