"""Panodan verilen kararların neyi tetikleyeceği (saf mantık, test edilebilir).

Her onay kaydı için hangi düğmelerin gösterileceğini söyler:
  approve  -> bekleyen işlemi UYGULA
  reject   -> işlemi geri çevir / iptal et
  ack      -> "incelendi", otomatik işlem yok (güvenlik alarmı, sapma, takılan olay gibi insan yargısı isteyenler)
"""
from __future__ import annotations

from typing import Any

# (olay türü) -> (onay düğmesi açıklaması, red düğmesi açıklaması)
LABELS: dict[str, tuple[str, str]] = {
    "order.created": ("Siparişi işle (stok, fatura, kargo, bildirim)", "Siparişi iptal et"),
    "product.price_changed": ("Fiyat değişikliği kalsın", "Eski fiyatı geri yaz"),
    "stock.adjust_requested": ("Stok düzeltmesini uygula", "Uygulama"),
}
# İadeler bilerek yok: bekleyen iadelerin hiçbiri güvenle "onayla" ile uygulanamaz (kısmi iade+stok belirsizliği,
# tamamlanmamış sipariş, yetki sorunları). Bunlar "incelendi" ile kapatılır, düzeltme elle yapılır.

# Siparişte "onayla" sadece bu nedenler için sunulur; geçersiz fiyat / bilinmeyen ürün gibi nedenlerde sadece iptal edilebilir.
SAFE_ORDER_APPROVE = {"bulk_quantity", "order_rate_exceeded", "order_price_deviation"}


def event_type(row: dict) -> str | None:
    d = row.get("details") or {}
    return d.get("event_type") if isinstance(d, dict) else None


def available_actions(row: dict) -> list[dict[str, str]]:
    """[{decision, label}] ; boş liste = bu kayıt zaten çözülmüş."""
    if row.get("status") != "pending":
        return []
    et = event_type(row)
    if row["kind"] == "review" and et in LABELS:
        ok, no = LABELS[et]
        data = (row.get("details") or {}).get("data") or {}
        if et == "order.created" and not set((row.get("details") or {}).get("reasons") or []) <= SAFE_ORDER_APPROVE:
            return [{"decision": "reject", "label": no}, {"decision": "ack", "label": "İncelendi"}]
        if et == "product.price_changed" and (data.get("batch_size") or 1) > 1:
            # Toplu değişiklikte tek tek geri yazmak için ürün listesi tutulmuyor: sadece "kalsın" ya da elle düzeltme.
            return [{"decision": "approve", "label": ok}, {"decision": "ack", "label": "İncelendi (geri yazma elle yapılacak)"}]
        return [{"decision": "approve", "label": ok}, {"decision": "reject", "label": no}]
    return [{"decision": "ack", "label": "İncelendi"}]


def is_allowed(row: dict, decision: str) -> bool:
    return any(a["decision"] == decision for a in available_actions(row))


def synthetic_event(row: dict) -> dict[str, Any]:
    """Orijinal olayı yeniden kurar: işleyiciler sadece id, tür ve (varsa) payload kullanır."""
    d = row.get("details") or {}
    return {"id": int(row["event_id"]), "type": d.get("event_type"), "payload": {}, "actor_type": "human"}
