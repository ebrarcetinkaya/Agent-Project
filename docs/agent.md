# Agent (v1, LLM'siz)

Agent A sisteminin `outbox` tablosundaki olayları sırayla okur. B/C/D'yi güncelleyen tek bileşen odur.

## Her olayın yolu

1. **Karar (`decide`)**: sadece okur. Yetki (agent'ın kendi bağımsız tablosuyla), tutarlılık (olay ile A'daki gerçek kayıt) ve anormallik kuralları.
2. **Uygulama (`execute`)**: B/C/D'ye yazar; her istek `evt<olay_no>-<adım>` idempotency anahtarı taşır (yeniden deneme güvenli).
3. **Doğrulama**: yazdığını geri okuyup A/B/C/D arasında tutarlı mı diye bakar.
4. **Kapatma (`ack`)** ve **denetim kaydı**: her adım, hash zinciriyle bağlı değiştirilemez bir kayıt olarak yazılır.

## Karar türleri

| Karar | Anlamı |
|---|---|
| approve | Uygula |
| reject | İsteği uygulama (örn. yetkisiz stok düzeltmesi), gerekirse alarm |
| rollback | A'daki hatalı değişikliği geri al (fiyat) |
| human | İnsana devret: onay kuyruğuna (`approvals`) yazılır, otomatik bir şey yapılmaz |
| ignore | Sadece kaydet |

## Olay türüne göre davranış

| Olay | Yapılanlar |
|---|---|
| `order.created` | Yetki + tutarlılık + anormallik → stok düş (B) → fatura (C) → kargo kaydı + onay bildirimi (D) → doğrula. Karar öncesi B'nin stoğuna bakılır: istenen adet stoğu aşıyorsa (başka işaret olsa bile) insana sorulmadan **otomatik reddedilir**, A'da iptal edilir, müşteriye bildirilir ve nedeni (`stok yetersiz: istenen X, mevcut Y`) denetim kaydına yazılır. Karar ile düşüş arasında stok değişirse B'nin oversell koruması yine devreye girer: düşülenleri geri bırak, iptal et (**oversell telafisi**) |
| `order.cancelled` | Kargo iptal → stok geri → fatura iptal → bildirim. Kargoya verilmişse hiçbir şeye dokunmaz, insana devreder |
| `order.refunded` | İade faturası, istenirse stoğa ekleme (sadece tam iadede), bildirim; C'deki toplam iade = A'daki toplam iade mi diye doğrular |
| `product.created` | B'de stok kaydı aç |
| `product.price_changed` | Doğrula; mantıksızsa geri al, şüpheliyse insana devret |
| `stock.adjust_requested` | Yetki + büyüklük kontrolü, sonra B'ye uygula |
| `user.*` | Yetkiyi denetle; yükselme/yeni sahip/kendi rolünü değiştirme insana devredilir |
| `security.denied`, `auth.login_failed` | Kaydet; eşik aşılınca (bir kez) alarm |

## Eşikler (`agent/config.py` → `Thresholds`)

| Kural | Değer |
|---|---|
| Fiyat ≤ 0, > 500.000 TL, 10 katından fazla artış ya da 10'da birinin altına düşüş | **otomatik geri al** |
| Fiyat değişimi > %50 | insana devret |
| Tek toplu işlemde > 10 ürün | insana devret (toplu işlem başına tek kayıt) |
| Tek siparişte > 100 adet | insana devret |
| Bir müşteriden dakikada > 10 sipariş | insana devret |
| Sipariş fiyatı güncel fiyattan > %50 sapıyor | insana devret |
| İade > 1.000 TL | sadece yönetici/sahip (A ile aynı, agent bağımsız doğrular) |
| Stok düzeltmesi > 1.000 adet | insana devret |
| 10 dakikada 5 reddedilen erişim / 10 hatalı giriş | güvenlik alarmı |

Fiyat kuralları, olaydaki "eski fiyata" değil agent'ın bildiği **son kabul edilmiş fiyata** göre işler.
Böylece biri hatalı fiyatı girip başkası düzeltirse, düzeltme "sıçrama" sanılıp hatalı fiyata geri alınmaz.

## Dayanıklılık

- Geçici hata (servis kapalı, yavaş, yanıt kayıp): istemci 3 kez dener; olay açık kalır, 5 sn'den başlayan artan aralıklarla tekrar denenir.
  Aynı idempotency anahtarı kullanıldığı için işlem iki kez uygulanmaz.
- 5 başarısız denemeden sonra: yapılanlar geri alınır (telafi), olay `event_stuck` olarak insana devredilir ve kuyruk tıkanmaz.
- Takılan bir olay yalnızca kendi nesnesine (örn. aynı siparişin sonraki olaylarına) engel olur, diğerleri akmaya devam eder.
- **Mutabakat**: 5 dakikada bir son 200 siparişi A/B/C/D'de baştan karşılaştırır; olay kaçırılsa bile sapmayı yakalar.

## Modlar

- **shadow** (varsayılan): olayları kendi imleciyle okur, A/B/C/D'ye YAZMAZ, olayları kapatmaz; sadece "ne yapardım" kaydı tutar (`shadow-report`).
- **live**: uygular. Gölge ve canlı kayıtları ayrıdır; canlıya geçince olaylar baştan işlenir.

## İnsana devredilenler ve pano

Bekleyen kayıtlar `http://localhost:3005` panosunda görünür (`DASHBOARD_TOKEN` ile giriş; sadece 127.0.0.1'e açılır).
Pano işlem yapmaz: kararı kuyruğa yazar, işlemi agent'ın ana döngüsü uygular ve denetim kaydına
`human_decision` olarak (kim, ne karar verdi, sonuç) yazar. Her karar bir kez verilir; uygulanamazsa "Yeniden dene" çıkar.

| Kayıt | Onayla | Reddet |
|---|---|---|
| Bekletilen sipariş (çok adet, çok sipariş, fiyat sapması) | Normal akışla işlenir (stok, fatura, kargo, bildirim) | A'da iptal edilir, müşteriye bildirilir |
| Sipariş (geçersiz fiyat / bilinmeyen ürün) | sunulmaz | A'da iptal edilir |
| Büyük fiyat değişikliği | Kalır | Eski fiyat geri yazılır (arada değişmişse yazılmaz) |
| Toplu fiyat değişikliği | Kalır | sunulmaz (elle geri alınır) |
| Büyük stok düzeltmesi | B'ye uygulanır | Uygulanmaz |
| Güvenlik alarmı, mutabakat sapması, takılan olay, iade | yok | yok; sadece "İncelendi" (düzeltme elle) |

Karar uygulanırken durum değişmişse (ör. sipariş bu arada iptal edildi) işlem yapılmaz, kayıt "Uygulanmadı" olur.
`security_alert` = yetkisiz/sahte/saldırı belirtisi, `review` = insan gözü gereken normal durum,
`verification_failed`/`reconcile_mismatch` = sistemler arası tutarsızlık, `event_stuck`/`order_failed` = işlenemeyen olay.

## Yapay zekâ danışmanı (isteğe bağlı, varsayılan kapalı)

`LLM_ENABLED=true` ile açılır; yerel Ollama modeline (ücretsiz, bilgisayarda çalışır) bağlanır. İnsana devredilen her kayıt için
kısa Türkçe özet ve öneri (onayla / reddet / dikkatli incele) yazar; panoda "Yapay zekâ notu" olarak görünür.

- **Karar vermez.** Hiçbir sisteme yazamaz, onay kaydının durumuna dokunmaz; kararı insan verir. Yetki ve fiyat kuralları kurallarda kalır.
- **Ana akıştan bağımsız.** Ayrı iş parçacığında çalışır; model yavaş ya da kapalıysa agent hiçbir olayı beklemez, not sadece görünmez.
- **Doğrulama.** Cevaptaki her sayı verilen bilgilerde bulunmalı, "onaylandı/uygulandı" gibi yanlış iddialar yasak. Geçemeyen cevap gösterilmez (nedeniyle birlikte kaydedilir).
- **Veri, komut değil.** Kullanıcının yazdığı metinler kırpılır, temizlenir ve tırnak içinde "veri" olarak verilir (prompt injection önlemi).
- **Ölçüm:** `docker compose exec agent python -m agent.cli ai-stats` doğrulamadan geçen/geçmeyen not sayısını, ortalama süreyi ve önerinin insan kararıyla uyumunu yazar.
