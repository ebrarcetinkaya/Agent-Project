# agent-proje

Birbirine bağlı sistemlerde (sipariş/admin, stok, fatura, bildirim) yapılan değişiklikleri
yetki, tutarlılık ve hata açısından denetleyip diğer sistemlere uygulayan otonom agent projesi.

## Yapı

| Klasör | Durum | Açıklama |
|---|---|---|
| `services/orders-admin` | ✅ hazır | **A sistemi**: ürün, fiyat, sipariş, iade, roller, outbox |
| `services/inventory` | ✅ hazır | **B sistemi**: stok/depo (oversell korumalı) |
| `services/billing` | ✅ hazır | **C sistemi**: fatura, iade faturası, günlük ciro |
| `services/notify-shipping` | ✅ hazır | **D sistemi**: bildirim (simülasyon), kargo |
| `services/demo` | ✅ hazır | **Canlı demo sitesi**: A/B/C/D/agent tek sayfada + elle işlem formu + sipariş izleyici |
| `agent` | ✅ hazır (v1, LLM'siz) | Python agent: yetki/tutarlılık denetimi, uygulama, telafi, mutabakat, audit log |
| `simulator` | ✅ hazır | Gerçekçi trafik + kasıtlı hatalar + doğruluk raporu |

## Çalıştırma (Windows PowerShell)

1. Docker Desktop açık olsun (sol altta "Engine running").
2. Proje klasöründe `.env.example` dosyasını `.env` adıyla kopyala:
   ```
   copy .env.example .env
   ```
3. `.env` dosyasını Not Defteri ile aç, dört değeri de kendi uzun rastgele metinlerinle değiştir.
4. Başlat:
   ```
   docker compose up --build
   ```
5. Başka bir PowerShell'de kontrol et:
   ```
   curl.exe http://localhost:3001/health
   ```
   `{"ok":true}` görmelisin.

Durdurmak için `Ctrl+C`, verileri de silmek için `docker compose down -v`.

## Agent

Ayrıntılar: [docs/agent.md](docs/agent.md). Kısaca:

```powershell
docker compose up -d --build                         # agent varsayılan olarak GÖLGE modunda başlar
docker compose exec agent python -m agent.cli status
docker compose exec agent python -m agent.cli approvals --details
docker compose exec agent python -m agent.cli audit --limit 30
docker compose exec agent python -m agent.cli verify-audit
docker compose exec agent python -m agent.cli shadow-report
```

Pano: `.env` içine `DASHBOARD_TOKEN=<en az 16 karakter>` ekle, `docker compose up -d agent` çalıştır, tarayıcıda
`http://localhost:3005` aç (sadece bu bilgisayardan erişilir). Bekleyen onayları görür, onaylar/reddeder.

Canlı demo: `http://localhost:3006`. A, B, C, D ve agent tek sayfada; sol taraftan seçtiğin kullanıcı adına A'da elle
sipariş ver / fiyat değiştir / stok düzelt / iptal / iade yap, sağ taraftan sonucu izle ("Sipariş izleyici": bir siparişin
A, agent, B, C, D'deki adım adım izi). Veritabanlarına sadece okunur bağlanır; işlemler A'nın gerçek API'sinden gider.

Yapay zekâ danışmanı (isteğe bağlı): ayrıntı docs/agent.md. `.env`'de `LLM_ENABLED=true` yapıp `docker compose up -d agent` çalıştır;
Windows'ta Ollama açık ve model indirilmiş olmalı. Ölçüm: `docker compose exec agent python -m agent.cli ai-stats`.

Canlıya geçiş: `.env` içinde `AGENT_MODE=live` yap, sonra `docker compose up -d agent`.

Testler (Python 3.12+): `cd agent; pip install -r requirements-dev.txt; python -m pytest tests -q`
(`test_e2e.py` gerçek servisler ister, `E2E=1` olmadan atlanır).

## Simülatör

Gün içinde ~700 senaryo üretir (sipariş, iptal, iade, fiyat/stok değişikliği; ayrıca hatalı fiyat, oversell, yetkisiz deneme,
sipariş patlaması, servis çökmesi). Enjekte ettiği her hatanın **doğru cevabını** (etiket) kaydeder.

```powershell
docker compose --profile sim up -d --build simulator     # başlat (zaman hızlandırma için .env'de SIM_SPEED=60 gibi)
docker compose exec simulator python -m sim.main report  # agent'ın doğruluk raporu (mod AGENT_MODE'dan okunur)
docker compose stop simulator                            # durdur
```

Rapor: senaryo bazında doğruluk, **yanlış alarm oranı** (normal işlemi hatalı sayma) ve **kaçırılan hata oranı** (hatalıyı onaylama).
Ölçümler simüle edilmiş trafik üzerindedir; CV'de böyle yazman hem doğru hem savunulabilir olur.

## B, C, D sistemleri: ortak kurallar

- **Sadece agent konuşur:** B/C/D birbirini ve A'yı çağırmaz. Hepsi `x-service-token` ister (her servisin ayrı anahtarı var).
- **Idempotency-Key zorunlu:** Her yazma isteğinde `Idempotency-Key` başlığı gerekir. Aynı anahtarla tekrar gönderilen istek
  ikinci kez uygulanmaz, ilk sonucun aynısı döner (`idempotent-replay: true`). Ağ hatasında güvenle yeniden denenebilir.
- **Oversell koruması (B):** stok kontrolü ve düşüşü tek SQL ifadesinde yapılır; eşzamanlı siparişler son ürünü ikiye bölemez.
- **Tutarlılık korumaları (C):** satır toplamı ≠ fatura tutarı ise, fatura tutarını aşan iade ise, aynı iade ikinci kez ise reddedilir.
- **Kargo (D):** kargoya teslim edilmiş siparişin kargosu iptal edilemez. Bildirimler gerçek e-posta göndermez (simülasyon).
- **Hata enjeksiyonu:** `POST /admin/chaos` (modlar: `error`, `slow`, `drop_response`, `none`). Simülatör "servis çöktü",
  "yavaşladı" ve "işlem yazıldı ama yanıt kayboldu" senaryolarını bununla üretir.

Portlar (yalnızca bilgisayarından erişilir): A 3001, B 3002, C 3003, D 3004.

## A sistemi tasarım notları

- **Para kuruş (tam sayı) olarak tutulur** (`price_cents`), ondalık hatası olmasın diye.
- **Outbox:** A'daki her değişiklik, değişiklikle aynı transaction içinde `outbox` tablosuna olay yazar.
  B/C/D'yi güncelleyen tek şey agent'tır; `GET /agent/outbox` ile bekleyen olayları okur.
- **Yetki iki yerde kontrol edilir:** A ham yetkiyi uygular (reddedilen denemeler de `security.denied`
  olayı olarak outbox'a yazılır), agent ise ayrıca bağımsız olarak doğrular.
- **Bilerek A'da olmayan kontroller:** fiyatın mantıklı olup olmadığı (negatif, aşırı indirim vb.) A'da
  engellenmez; bunu agent yakalar ve gerekirse `PUT /agent/products/:id/price` ile geri alır.
  Bu, projenin amacı: "elle girilen hatayı ekip yerine agent yakalar".
- Token geçerli olsa bile kullanıcının güncel rolü/aktifliği her istekte DB'den okunur;
  yetkisi alınan kişi eski token ile işlem yapamaz.
- Servisler yalnızca `127.0.0.1`'e açılır (internetten erişilemez).

## Demo kullanıcılar

`owner1`, `manager1`, `editor1`, `editor2`, `viewer1`, `customer1`, `customer2`, `customer3`
Şifre: `.env` içindeki `SEED_PASSWORD`.

## Rol yetkileri

| İşlem | owner | manager | editor | viewer | customer |
|---|:-:|:-:|:-:|:-:|:-:|
| Okuma | ✓ | ✓ | ✓ | ✓ | |
| Ürün ekleme, tekli fiyat, stok düzeltme | ✓ | ✓ | ✓ | | |
| Toplu fiyat değişikliği | ✓ | ✓ | | | |
| Sipariş verme | ✓ | ✓ | ✓ | | ✓ |
| Sipariş iptali | ✓ | ✓ | ✓ | | |
| İade ≤ 1.000 TL | ✓ | ✓ | ✓ | | |
| İade > 1.000 TL | ✓ | ✓ | | | |
| Kullanıcı/rol yönetimi | ✓ | | | | |
