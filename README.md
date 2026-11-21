# Basketbol Veri Hattı

NBA ve EuroLeague maçlarının oranlarını, bunlardan hesaplanan kazanma olasılıklarını, kısa AI yorumlarını ve sonuçlarını toplayan arşiv. Futbol veri hattının (mac-analiz-veri) basketbol uyarlaması.

Bu repo **private**: ham oranlar The Odds API şartları gereği dağıtılmaz. Workflow `public/*.json` dosyalarını (oran içermez) [basket-analiz-public](https://github.com/kaanciner-design/basket-analiz-public) reposuna kopyalar.

Secrets: `ODDS_API_KEY`, `OPENROUTER_API_KEY`, `PUBLIC_DEPLOY_KEY`.

## Akış

| Çalışma | UTC | Ne yapar | Kredi |
|---|---|---|---|
| sabah | 08:11 | EuroLeague tahminlerini kilitler; gecenin NBA sonuçları; NBA ön görüntüsü (günlük pay izin verirse) | 3 / lig |
| akşam | 18:41 | NBA tahminlerini kilitler (sakatlık raporlarından sonra); gecenin ücretsiz tahmini ve En Güçlü 3 seçimi | 3 |
| ara | 12:23, 23:17 | Ücretsiz skorlar (ESPN, EuroLeague API), sakatlıklar, eksik AI yorumları | 0 |

İstek = 1 bölge (`eu`) × 3 market (`h2h,totals,spreads`). Aynı lig aynı slotta iki kez çekilmez. Plan `plan_odds`: zorunlu çekimler her zaman, tazeleme sadece (kalan − rezerv) / ay sonuna kalan gün payı izin verirse.

## Model

- Maç sonucu iki yönlü (uzatma dahil). Şirket olasılıkları marjı çıkarılarak normalize edilir, ortalaması alınır. Güven = 2p − 1. Güçlü (premium) ≥ 0,40 (favori ≥ %70).
- Beklenen toplam sayı ve fark: şirketlerin ana çizgilerinin medyanı. **Tahmin değildir**, tuttu/tutmadı sayılmaz; `basari.json` → `sayi_isabeti` ortalama sapmayı tutar.
- Kilitlenmemiş maç `kilit_bekliyor` olarak yayınlanır, olasılık gösterilmez (sonradan değişebilecek tahmin yayınlanmaz).
- "Gece": TR saatinden 10 saat geri kaydırılmış tarih (sabaha karşı oynanan NBA maçı önceki geceye sayılır).
- Takım adları ekrana sponsorsuz kısa adla gider (`display_name`); bahis kelimesi hiçbir metinde geçmez.

## Dosyalar

```
data/raw/odds/YYYY-MM-DD/{lig}.json      ham oran (slot bilgisiyle); aynı gün önceki görüntü raw/_onceki/
data/raw/scores_espn/YYYY-MM-DD/{lig}.json  ESPN / EuroLeague API skorları (periyot skorlarıyla)
data/raw/scores/…                        The Odds API skorları (yedek)
data/raw/injuries/…                      ESPN NBA sakatlık listesi (oynamayacak / şüpheli)
data/predictions/YYYY-MM-DD.json         kilitlenen tahminler (sadece ekleme)
data/health/YYYY-MM-DD-<slot>.json       çalışma durumu (health_check.py okur)
public/bugun.json · basari.json · gecmis.json   uygulamanın okuduğu türetilmiş veri
```

## Günlük tetikleme

GitHub bu hesabın yeni repolarında `schedule` olaylarını başlatmıyor (21 Kasım 2026: 08:11 cron'u çalışmadı; futbol reposunda da aynı durum). Workflow [cron-job.org](https://cron-job.org) üzerinden API ile başlatılır. Dört iş (cron-job.org'da iş saat dilimi Europe/Istanbul, yani saatler +3: 11:11, 15:23, 21:41, 02:17). UTC:

| İş | Saat (UTC) | Gövde |
|---|---|---|
| sabah | 08:11 | `{"ref":"main","inputs":{"otomatik":"true","slot":"sabah"}}` |
| ara (kredisiz) | 12:23 | `{"ref":"main","inputs":{"sadece_ai":"true"}}` |
| akşam | 18:41 | `{"ref":"main","inputs":{"otomatik":"true","slot":"aksam"}}` |
| gece (kredisiz) | 23:17 | `{"ref":"main","inputs":{"sadece_ai":"true"}}` |

- `POST https://api.github.com/repos/kaanciner-design/basket-analiz-veri/actions/workflows/daily.yml/dispatches`
- Başlıklar: `Accept: application/vnd.github+json`, `Authorization: Bearer <token>`, `X-GitHub-Api-Version: 2022-11-28`
- Başarılı yanıt `204`. Token: yalnızca bu repoya erişen, sadece **Actions: Read and write** izinli fine-grained token (futbol token'ı "cron-job mac-analiz" kullanılıyor; bu repo token'ın erişimine eklenmeli). `otomatik=true` ile aynı slot ikinci kez çalışırsa kredi harcamaz.
