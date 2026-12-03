"""Agent'ın doğruluğunu simülatörün etiketleriyle karşılaştırır.

Eşleştirme: aynı (olay türü, nesne) için n'inci etiket, n'inci olayla eşleşir (zaman yakınlığına bakılmaz).
Böylece aynı ürüne bir saniye içinde gelen iki olay birbirine karışmaz. Zaman sadece bir sağlama olarak kullanılır:
olay, etiketten 5 sn'den fazla ÖNCE gerçekleşmişse eşleşme güvenilmez sayılır ve doğruluğa katılmaz ("belirsiz").
"""
from __future__ import annotations

from collections import defaultdict

SQL = """
WITH labels AS (
  SELECT l.*, row_number() OVER (PARTITION BY event_type, aggregate_id ORDER BY id) AS rn
    FROM sim_labels l WHERE event_type IS NOT NULL),
events AS (
  SELECT e.*, row_number() OVER (PARTITION BY type, aggregate_id ORDER BY event_id) AS rn
    FROM event_log e WHERE mode = %s)
SELECT l.scenario, l.expect_verdict, l.expect_outcome, e.verdict, e.outcome,
       (e.event_ts IS NOT NULL AND e.event_ts < l.ts - interval '5 seconds') AS misaligned
  FROM labels l
  LEFT JOIN events e ON e.type = l.event_type AND e.aggregate_id = l.aggregate_id AND e.rn = l.rn
 ORDER BY l.id
"""


def report(db, mode: str) -> None:
    per: dict[str, dict[str, int]] = defaultdict(lambda: {"n": 0, "ok": 0, "pending": 0, "unsure": 0})
    benign = {"n": 0, "false_alarm": 0}
    stock_rej = 0
    bad = {"n": 0, "missed": 0}
    for scenario, exp_v, exp_o, verdict, outcome, misaligned in db.execute(SQL, (mode,)).fetchall():
        s = per[scenario]
        s["n"] += 1
        if verdict is None or (mode == "live" and exp_o and outcome is None):
            s["pending"] += 1
            continue
        if misaligned:
            s["unsure"] += 1
            continue
        # "ignore": sipariş agent işlemeden önce iptal edilmiş; beklenen sonuç oluşamaz ama karar doğrudur.
        ignored = exp_v == "approve" and verdict == "ignore"
        # Stoğu bitmiş ürüne verilen normal sipariş: karar doğru (onay), B stok yetersiz dediği için sonuç "ret".
        # Bu agent hatası değil, simülatör etiketinin iyimserliği; ayrı sayılır ve doğruluğa doğru ret olarak katılır.
        stock_ok = (mode == "live" and exp_v == "approve" and verdict == "approve"
                    and (outcome or "") == "rejected:insufficient_stock" and exp_o == "ok")
        # Agent stoğu önceden kontrol edip siparişi insana sormadan reddettiyse de doğru ret sayılır (hem normal hem büyük sipariş).
        stock_ok = stock_ok or (mode == "live" and verdict == "reject" and exp_v in ("approve", "human")
                                and (outcome or "").startswith("rejected:insufficient_stock"))
        stock_rej += stock_ok
        correct = ignored or stock_ok or (verdict == exp_v and
                              (mode != "live" or not exp_o or (outcome or "").startswith(exp_o)))
        s["ok"] += correct
        if exp_v == "approve":
            benign["n"] += 1
            benign["false_alarm"] += verdict in ("human", "rollback", "reject") and not stock_ok
        else:
            bad["n"] += 1
            bad["missed"] += verdict == "approve"
    print(f"Agent doğruluğu (mod: {mode}, simülatör etiketlerine göre, bire bir eşleştirme)\n")
    print(f"{'senaryo':<20}{'adet':>6}{'doğru':>8}{'bekleyen':>10}{'belirsiz':>10}{'doğruluk':>10}")
    tn = tok = unsure = 0
    for name, s in sorted(per.items()):
        done = s["n"] - s["pending"] - s["unsure"]
        tn += done
        tok += s["ok"]
        unsure += s["unsure"]
        pct = f"{100 * s['ok'] / done:.1f}%" if done else "-"
        print(f"{name:<20}{s['n']:>6}{s['ok']:>8}{s['pending']:>10}{s['unsure']:>10}{pct:>10}")
    if tn:
        print(f"\nToplam doğruluk        : {100 * tok / tn:.2f}% ({tok}/{tn})")
    else:
        print("\nHenüz işlenmiş etiketli olay yok.")
    if stock_rej:
        print(f"Stok yetersizliğinden doğru ret: {stock_rej} (doğruluğa dahil; B'nin stok defteri tutarlı olduğunda agent hatası değil)")
    if unsure:
        print(f"Belirsiz eşleşme       : {unsure} (doğruluğa katılmadı)")
    if benign["n"]:
        print(f"Yanlış alarm oranı     : {100 * benign['false_alarm'] / benign['n']:.2f}% (normal işlem {benign['n']} adet, hatalı işaretlenen {benign['false_alarm']})")
    if bad["n"]:
        print(f"Kaçırılan hata oranı   : {100 * bad['missed'] / bad['n']:.2f}% (hatalı işlem {bad['n']} adet, onaylanan {bad['missed']})")
    a = db.execute("SELECT count(*), count(*) FILTER (WHERE a_status = expect_a_status) FROM sim_labels WHERE expect_a_status IS NOT NULL").fetchone()
    if a[0]:
        print(f"Yetkisiz denemeler     : {a[1]}/{a[0]} A tarafından 403 ile reddedildi")
