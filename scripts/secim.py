"""Seçim katmanı (futboldaki baglam.py'nin basketbol karşılığı): olasılığı DEĞİŞTİRMEZ, hangi tahminin
"güçlü" sayılıp günün seçimlerine (ücretsiz tahmin, 3'lü) girebileceğine karar verir.

Futboldan öğrenilen: olasılık piyasadan gelir; bağlam olasılığı iyileştirmedi ama seçimi değiştirmek için
kullanılır (Kaan: "bu analizi kullanmayacaksan ve ona göre bir seçim yapmayacaksak bize en ufak bir artısı olmayacak").

Kurallar:
- Güçlü bant: favori olasılığı [STRONG_MIN, NET_FAVORITE). Altı güçlü değil.
- Net favori: >= NET_FAVORITE ("1.10 oranlı maç"): listede etiketli görünür, güçlü ve 3'lü sayılmaz.
- Eleme (güçlü banttaki favoriyi çıkarır):
  * yorgunluk_riski: favori üst üste ikinci gün oynuyor, rakibi dinlenmiş (basketbolun rotasyon/yorgunluk sinyali;
    futboldaki "3 gün içinde Avrupa maçı" kuralının karşılığı).
  * yildiz_belirsiz: favorinin sayı liderlerinden biri (fetch_injuries "yildiz") şüpheli ya da belirsiz (questionable).
    Kesin oynamayacak yıldız ELEME değil: uzun süreli eksik piyasa olasılığına zaten yansır (futbolda ölçüldü:
    önemli eksikler piyasada fiyatlanmış). Risk, oynayıp oynamayacağının kilitten sonra netleşmesi (tuzak).
- Sürpriz ihtimali: iki eleme nedeni birlikteyse (bilgi amaçlı etiket).
Her maçın durumu secim_kaydi.json'a yazılır (maç başlayınca donar) ve sonradan ölçülür.
"""
from __future__ import annotations

from datetime import datetime

STRONG_MIN = 0.70     # Kaan, 2026-11-21: güçlü = favori >= %70
UNCERTAIN = ("şüpheli", "belirsiz")
NET_FAVORITE = 0.85   # bunun üstü "net favori"; 2-3 hafta veriyle kalibrasyon ölçülünce yeniden bakılacak


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def decide(m: dict, rest: dict | None, injuries: dict | None) -> dict:
    """m: kilitli tahmin (olasiliklar, tahmin, ev_sahibi, deplasman); rest: rest_info çıktısı ({"ev":..,"dep":..});
    injuries: {"ev_sahibi": [...], "deplasman": [...]} (fetch_injuries kayıtları, "yildiz" işaretli)."""
    out = {"guclu": False, "net_favori": False, "elenme": [], "surpriz_ihtimali": False}
    if m.get("durum", "ok") != "ok" or not m.get("olasiliklar") or not m.get("tahmin"):
        return out
    p = m["olasiliklar"][m["tahmin"]]
    out["net_favori"] = p >= NET_FAVORITE
    in_band = STRONG_MIN <= p < NET_FAVORITE
    fav_key, opp_key, fav_r, opp_r = (("ev_sahibi", "deplasman", "ev", "dep") if m["tahmin"] == "1"
                                      else ("deplasman", "ev_sahibi", "dep", "ev"))
    rest = rest or {}
    fav_rest, opp_rest = rest.get(fav_r) or {}, rest.get(opp_r) or {}
    reasons = []
    if fav_rest.get("arka_arkaya") and not opp_rest.get("arka_arkaya"):
        reasons.append({"kod": "yorgunluk_riski", "takim": fav_key})
    stars = [i for i in (injuries or {}).get(fav_key) or [] if i.get("yildiz") and i.get("durum") in UNCERTAIN]
    if stars:
        reasons.append({"kod": "yildiz_belirsiz", "takim": fav_key,
                        "oyuncular": [{"oyuncu": i["oyuncu"], "durum": i["durum"]} for i in stars]})
    out["elenme"] = reasons
    out["surpriz_ihtimali"] = len(reasons) >= 2
    out["guclu"] = in_band and not reasons
    return out


def reason_text_tr(m: dict, dec: dict) -> str | None:
    """Türkçe gerekçe (yapay zeka olguları ve kayıt için)."""
    parts = []
    for r in dec["elenme"]:
        team = m[r["takim"]]
        if r["kod"] == "yorgunluk_riski":
            parts.append(f"{team} üst üste ikinci gün sahaya çıkıyor, rakibi dinlenmiş")
        elif r["kod"] == "yildiz_belirsiz":
            names = ", ".join(f"{o['oyuncu']} ({o['durum']})" for o in r["oyuncular"])
            parts.append(f"{team} için sayı liderlerinden {names}: oynayıp oynamayacağı belli değil")
    return "; ".join(parts) or None


def record(m: dict, dec: dict, now: datetime, log: dict) -> None:
    """Ölçüm için: maç başlayana kadar güncellenir, sonra donar."""
    if _parse(m["baslama_utc"]) <= now:
        return
    p = m["olasiliklar"][m["tahmin"]] if m.get("olasiliklar") and m.get("tahmin") else None
    log[m["mac_id"]] = {
        "baslama_utc": m["baslama_utc"], "lig": m["lig"], "tahmin": m.get("tahmin"), "olasilik": p,
        "guclu": dec["guclu"], "net_favori": dec["net_favori"],
        "elenme_kodlari": [r["kod"] for r in dec["elenme"]], "surpriz": dec["surpriz_ihtimali"],
        "guncelleme": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
