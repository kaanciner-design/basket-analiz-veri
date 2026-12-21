"""Günün Analiz Üçlüsü (basketbol): günün en çok takip edilen maçlarındaki tercihlerden (maç sonucu, en az N sayı
farkla galibiyet, toplam sayı) gerçekleşme ihtimali en yüksek 3 tanesini yapay zeka analiziyle seçer.
Futboldaki scripts/analiz_uclu.py'nin (futbol-veri-arsivi) basketbol uyarlaması.

Akış:
 1. Olasılıklar (kod): kazanma olasılığı piyasadan (kilitli tahmin); fark ve toplam sayı, piyasanın beklenen farkı ve
    toplamı etrafında normal dağılımla (basketbolda standart; sapmalar kendi arşivimizde ölçüldü, literatürle uyumlu).
 2. Aday havuzu (kod): kilitli ve henüz başlamamış maçlar; tercih olasılığı TERCIH_BANDI içinde (çok bariz olanlar
    ve yazı-tura olanlar dışarıda). İki sonuçlu tercih ("kazanır ya da en fazla N farkla kaybeder") yok:
    Kaan, 2026-11-28: "kaybetmez diye 2 seçenekli bir tahmin vermeyelim tek bir sonuç verelim".
 3. Analiz (yapay zeka): ilk RESEARCH_N maç internetten araştırılır (OpenRouter web eklentisi); adaylar + kendi
    verimiz (dinlenme, sakatlık, form, seçim notu) + araştırma modele verilir; model tuzakları eler, VERİLEN
    seçeneklerden en olası 3'ü (farklı maçlardan) seçer, gerekçe yazar. Olasılık uyduramaz.
 4. Seçim günde bir kez yapılır ve değişmez; sonuçlar maç sonu skoruyla işaretlenir.
"""
from __future__ import annotations

import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "analiz_uclu.json"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

TERCIH_BANDI = (0.58, 0.76)
RESEARCH_N = 6
EXTRA_N = 4
PICKS = 3
# Beklenen değer etrafındaki sapma (sayı): kendi arşivimiz (NBA toplam ~20, fark ~12; EuroLeague toplam ~14,
# fark ~14, örneklem küçük) ve literatür (NBA toplam ~18, fark ~12-13) harmanı.
SIGMA = {"basketball_nba": {"toplam": 18.5, "fark": 12.5}, "basketball_euroleague": {"toplam": 15.0, "fark": 12.5},
         # NBL ve NCAAB başlangıç değerleri (40 dk, düşük tempo); kendi arşivimiz biriktikçe ölçülecek.
         "basketball_nbl": {"toplam": 16.0, "fark": 12.0}, "basketball_ncaab": {"toplam": 15.0, "fark": 11.0},
         "basketball_wncaab": {"toplam": 14.0, "fark": 12.0}}
TOTAL_OFFSETS = (4, 7, 10)    # beklenen toplamdan bu kadar uzak alternatif çizgiler
MARGIN_OFFSETS = (3, 5, 8)    # favorinin beklenen farkından bu kadar aşağıdaki "en az N fark" eşikleri
# Takip önceliği (popülerlik vekili): Türk takımının maçı (ana pazar) > EuroLeague > NBA.
LEAGUE_LABEL = {"basketball_nba": "NBA", "basketball_euroleague": "EuroLeague", "basketball_nbl": "NBL",
                "basketball_ncaab": "NCAA", "basketball_wncaab": "NCAA kadınlar"}
LEAGUE_PRIORITY = {"basketball_euroleague": 8, "basketball_nba": 7, "basketball_nbl": 5, "basketball_ncaab": 4, "basketball_wncaab": 3}
TURKISH = ("efes", "fenerbah", "beşiktaş", "besiktas", "galatasaray", "türk telekom", "turk telekom")
BANNED = re.compile(r"\b(kupon|banko|iddaa|iddia|bahis|oran|handikap|tüyo)", re.I)


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


# ------------------------------------------------------------------ seçenekler

def options(m: dict) -> dict[str, float]:
    """Maçın tercihleri: kod -> olasılık (bizim hesabımız). Kodlar:
    "1"/"2" kazanır · "ev_fark:N"/"dep_fark:N" en az N sayı farkla kazanır · "toplam_en_az:N" / "toplam_en_fazla:N"."""
    if m.get("durum") != "ok" or not m.get("olasiliklar"):
        return {}
    p = m["olasiliklar"]
    out = {"1": p["1"], "2": p["2"]}
    s = m.get("sayi") or {}
    sig = SIGMA.get(m["lig"], SIGMA["basketball_nba"])
    f = s.get("fark")
    if f is not None and abs(f) >= 4:
        side = "ev" if f > 0 else "dep"
        for off in MARGIN_OFFSETS:
            n = int(round(abs(f) - off))
            if n >= 3:
                # Tam sayılı skor: "en az n fark" = fark > n - 0.5
                out[f"{side}_fark:{n}"] = 1 - _phi((n - 0.5 - abs(f)) / sig["fark"])
    t = s.get("toplam")
    if t:
        for off in TOTAL_OFFSETS:
            lo, hi = int(round(t - off)), int(round(t + off))
            out[f"toplam_en_az:{lo}"] = 1 - _phi((lo - 0.5 - t) / sig["toplam"])
            out[f"toplam_en_fazla:{hi}"] = _phi((hi + 0.5 - t) / sig["toplam"])
    return out


def settle(code: str, skor: str) -> bool | None:
    try:
        h, a = (int(x) for x in skor.split("-"))
    except (ValueError, AttributeError):
        return None
    kind, _, n = code.partition(":")
    n = int(n) if n else 0
    return {"1": h > a, "2": a > h, "ev_fark": h - a >= n, "dep_fark": a - h >= n,
            "toplam_en_az": h + a >= n, "toplam_en_fazla": h + a <= n}.get(kind)


def label(code: str, m: dict) -> str:
    kind, _, n = code.partition(":")
    return {"1": f"{m['ev_sahibi']} kazanır", "2": f"{m['deplasman']} kazanır",
            "ev_fark": f"{m['ev_sahibi']} en az {n} sayı farkla kazanır",
            "dep_fark": f"{m['deplasman']} en az {n} sayı farkla kazanır",
            "toplam_en_az": f"Maçta toplam {n} veya daha fazla sayı olur",
            "toplam_en_fazla": f"Maçta toplam en fazla {n} sayı olur"}[kind]


# Modele senaryo yönü açıkça söylenir (Flash Lite toplam sayı tercihlerinde yönü karıştırabiliyor).
def scenario(code: str) -> str:
    kind, _, n = code.partition(":")
    return {"toplam_en_az": f" [maç {n} sayının altında, çok düşük skorlu geçmedikçe gerçekleşir]",
            "toplam_en_fazla": f" [maç {n} sayının üstünde, çok yüksek skorlu geçmedikçe gerçekleşir]"}.get(kind, "")
# Gerekçe tercihle çelişirse (yüksek skor tercihine "düşük skorlu geçer" demek gibi) seçim reddedilir.
CONTRADICTS = {
    "toplam_en_az": re.compile(r"düşük skor|düşük tempo|az sayı|savunma ağırlıklı|skoru düşük|altında (kal|geç|bit)"
                               r"|altında kalma|geçemez|aşamaz|aşması zor", re.I),
    "toplam_en_fazla": re.compile(r"yüksek skor|skorlu geç|sayı bol|bol sayı|yüksek tempo|skoru yüksek"
                                  r"|(üstünde|üzerinde) (geç|bit|kal|olma)|üstüne çık|aşar|aşacak|aşma olasılığı"
                                  r"|aşmasını|geçme olasılığını artır", re.I),
}


def _turkish(m: dict) -> bool:
    return any(k in (m.get(x) or "").lower() for x in ("ev_sahibi", "deplasman") for k in TURKISH)


def candidates(day_matches: list[dict]) -> list[dict]:
    out = []
    for m in day_matches:
        opts = options(m)
        good = {k: v for k, v in opts.items() if TERCIH_BANDI[0] <= v <= TERCIH_BANDI[1]}
        if good:
            prio = LEAGUE_PRIORITY.get(m["lig"], 1) + (3 if _turkish(m) else 0)
            out.append({"m": m, "good": good, "prio": prio})
    out.sort(key=lambda c: (-c["prio"], -max(c["good"].values())))
    return out[:RESEARCH_N + EXTRA_N]


# ------------------------------------------------------------------ yapay zeka

def research(m: dict, today: str, model: str, key: str) -> tuple[str | None, float]:
    """Maç için internetten güncel durum. Tarih açıkça verilir; eski bilgi istenmez."""
    league = LEAGUE_LABEL.get(m["lig"], m["lig"])
    q = (f"Bugünün tarihi {today}. {m['baslama_utc'][:10]} tarihinde oynanacak {m['ev_sahibi']} - {m['deplasman']} "
         f"{league} basketbol maçı için internette GÜNCEL bilgileri araştır (son 7 güne ait kaynaklar). Kısa maddelerle "
         "yaz: 1) sakat, oynamayacak ya da durumu belirsiz (questionable/doubtful) oyuncular ve dakika kısıtlamaları, "
         "2) üst üste maç (back-to-back), seyahat ve dinlenme durumu, 3) iki takımın son 5 maç formu, tempo ve hücum "
         "verimi, 4) motivasyon (sıralama yarışı, dinlendirme ihtimali), 5) iki takımın bu sezonki ve son karşılaşmaları "
         "(tarih ve skor). Bulamadığın maddeye 'bulunamadı' yaz; tahmin yürütme, uydurma. En fazla 180 kelime, Türkçe.")
    for _ in range(2):
        try:
            r = requests.post(OPENROUTER_URL, headers={"Authorization": f"Bearer {key}"},
                              json={"model": model, "messages": [{"role": "user", "content": q}], "temperature": 0.1,
                                    "max_tokens": 650, "plugins": [{"id": "web"}], "usage": {"include": True}},
                              timeout=120)
            if r.status_code != 200:
                continue
            b = r.json()
            text = (b["choices"][0]["message"]["content"] or "").strip()
            if text:
                return text, float((b.get("usage") or {}).get("cost") or 0)
        except Exception:
            continue
    return None, 0.0


def prompt(cands: list[dict], contexts: dict[str, list[str]], notes: dict[str, str]) -> str:
    L = ["Bugünün en çok takip edilen basketbol maçları ve her maç için hesapladığımız tercih olasılıkları aşağıda. "
         "İlk maçlar için internetten güncel araştırma da var.", ""]
    for i, c in enumerate(cands, 1):
        m = c["m"]
        s = m.get("sayi") or {}
        head = f"[M{i}] {m['ev_sahibi']} - {m['deplasman']} ({LEAGUE_LABEL.get(m['lig'], m['lig'])}"
        head += f", {m['baslama_utc'][11:16]} UTC)"
        if s.get("toplam"):
            head += f", beklenen toplam {s['toplam']:.0f} sayı"
        if s.get("fark") is not None:
            head += f", beklenen fark {m['ev_sahibi'] if s['fark'] > 0 else m['deplasman']} lehine {abs(s['fark']):.0f}"
        L.append(head)
        for code, pv in sorted(c["good"].items(), key=lambda x: -x[1]):
            L.append(f"   seçenek M{i}:{code} = {label(code, m)}{scenario(code)} "
                     f"(olasılık %{pv * 100:.0f})")
        for line in contexts.get(m["mac_id"], []):
            L.append(f"   - {line}")
        note = notes.get(m["mac_id"])
        if note:
            L.append("   Güncel araştırma (internet):")
            L += [f"     {ln.strip()}" for ln in note.splitlines() if ln.strip()]
    L += ["",
          "Sen deneyimli bir basketbol analistisin. Görevin bu seçeneklerden gerçekleşme ihtimali EN YÜKSEK 3 tanesini, "
          "FARKLI maçlardan seçmek.",
          "- Her maçı tek tek değerlendir: güncel araştırmadaki sakatlıklar ve belirsiz oyuncular, dakika kısıtlamaları, "
          "üst üste maç ve seyahat yorgunluğu, form ve tempo ile bizim olasılıklarımızı birleştir. Takımın adına ya da "
          "ününe göre değil, bugünkü durumuna göre karar ver.",
          "- Önce tuzakları ele: olasılığı yüksek görünse de güncel durumu aleyhine olan seçenekleri seçme ve nedenini "
          "yaz. Örnek tuzaklar: üst üste ikinci gün deplasmana çıkan favori; yıldızı belirsiz (questionable) olan "
          "favori; sıralamayı garantilemiş, oyuncu dinlendirmesi beklenen takım; rakibi dinlenmiş ve formda.",
          "- Değer tuzaklarına dikkat et: olasılığı cazip görünen ama sahadaki gerçekle örtüşmeyen seçenekler tuzaktır.",
          "- Çok yüksek olasılıklı seçenekler listede zaten yok; kalanlar arasında da sırf favori olduğu için seçme.",
          "- Toplam bir hedef gözetme; sadece gerçekleşme ihtimali en yüksek 3 seçeneği seç.",
          "- Yalnız yukarıda verilen seçenek kodlarını kullan; yeni seçenek ya da olasılık uydurma.",
          "- Gerekçede yalnız verilen bilgileri kullan; verilmeyen oyuncu, sakatlık ya da istatistik yazma.",
          "- Gerekçe somut olmalı: araştırmadan ya da bizim verimizden en az bir belirli bilgi yaz (oyuncu adı ve durumu, "
          "son maç skorları, dinlenme günü, iki takımın son karşılaşması, sayı ortalaması gibi). 'Önemli eksikleri var', "
          "'formda' gibi genel ifadeler tek başına yetmez.",
          "- Gerekçede seçenek kodlarını (ev_fark, toplam_en_az gibi) ASLA yazma; tercihi kelimelerle anlat.",
          "- Toplam sayı tercihlerinde gerekçe, maçın neden o eşiği geçeceğini ('en az') ya da geçmeyeceğini "
          "('en fazla') anlatmalı. 'En az' tercihi için 'düşük skorlu maç', 'en fazla' tercihi için 'yüksek skorlu maç' "
          "gibi tercihin aleyhine bir senaryo yazma; bu kullanıcıya çelişkili görünür.",
          "- 'kupon', 'banko', 'iddaa', 'bahis', 'oran', 'handikap' kelimelerini kullanma; 'olasılık' de.",
          "Yalnız şu JSON'u döndür:",
          '{"secimler": [{"kod": "<listedeki seçenek kodu, ör. M5:1>", "gerekce": "en fazla 35 kelime"}, ...3 adet],'
          ' "elenenler": [{"mac": "M1", "neden": "en fazla 20 kelime"}, ...en fazla 3 adet]}']
    return "\n".join(L)


def ask_model(text: str, model: str, key: str) -> tuple[dict | None, float]:
    for _ in range(3):
        try:
            r = requests.post(OPENROUTER_URL, headers={"Authorization": f"Bearer {key}"},
                              json={"model": model, "messages": [{"role": "user", "content": text}],
                                    "temperature": 0.2, "max_tokens": 900, "usage": {"include": True}}, timeout=90)
            if r.status_code != 200:
                continue
            b = r.json()
            c = b["choices"][0]["message"]["content"] or ""
            j = json.loads(re.search(r"\{.*\}", c, re.S).group(0))
            return j, float((b.get("usage") or {}).get("cost") or 0)
        except Exception:
            continue
    return None, 0.0


def plain(text: str, m: dict) -> str:
    """Modelin kaçırdığı seçenek kodlarını düz metne çevirir ('toplam_en_az:212' -> 'Maçta toplam 212 veya daha fazla sayı olur')."""
    def sub(x):
        code = x.group(1)
        return label(code, m).lower() if ":" in code else x.group(0)
    return re.sub(r"['\"]?\b(?:M\d+:)?((?:ev_fark|dep_fark|toplam_en_az|toplam_en_fazla):\d+)\b['\"]?", sub, text)


def specific(text: str, m: dict) -> bool:
    """Gerekçede somut bilgi var mı: bir sayı ya da takım adı dışında büyük harfle başlayan bir ad (oyuncu)."""
    if re.search(r"\d", text):
        return True
    team_words = {w.lower() for t in (m["ev_sahibi"], m["deplasman"]) for w in re.findall(r"\w+", t)}
    for sent in re.split(r"[.!?]\s+", text):
        words = re.findall(r"\w+(?:'\w+)?", sent)
        for w in words[1:]:  # cümle başı hariç
            base = w.split("'")[0]
            if base[:1].isupper() and base.lower() not in team_words:
                return True
    return False


def validate(j: dict, cands: list[dict], issues: list[str] | None = None) -> tuple[list[dict], list[dict]] | None:
    issues = [] if issues is None else issues
    picks, used = [], set()
    for s in (j.get("secimler") or []):
        mt = re.fullmatch(r"M(\d+):(\S+)", str(s.get("kod", "")).strip())
        if not mt:
            continue
        i, code = int(mt.group(1)) - 1, mt.group(2)
        if not (0 <= i < len(cands)) or code not in cands[i]["good"] or i in used:
            continue
        why = plain(str(s.get("gerekce", "")).strip(), cands[i]["m"])
        if not why or BANNED.search(why.replace("İ", "i").lower()):
            continue
        bad = CONTRADICTS.get(code.partition(":")[0])
        if bad and bad.search(why):
            issues.append(f"M{i + 1}:{code} seçimin gerekçesi tercihle çelişiyor ('{bad.search(why).group(0)}')")
            continue
        if not specific(why, cands[i]["m"]):
            issues.append(f"M{i + 1}:{code} gerekçesi genel, somut bilgi yok (oyuncu adı, skor, gün sayısı gibi)")
        used.add(i)
        picks.append({"i": i, "kod": code, "gerekce": why})
    if len(picks) < PICKS:
        return None
    elim = []
    for e in (j.get("elenenler") or [])[:3]:
        mt = re.fullmatch(r"M(\d+)", str(e.get("mac", "")).strip())
        if not mt or not 0 <= int(mt.group(1)) - 1 < len(cands):
            continue
        i = int(mt.group(1)) - 1
        why = plain(str(e.get("neden", "")).strip(), cands[i]["m"])
        if why and not BANNED.search(why.replace("İ", "i").lower()) and i not in used:
            elim.append({"i": i, "neden": why})
    return picks[:PICKS], elim


def choose_day(day: str, day_matches: list[dict], context_fn, model: str, key: str, log, today: str) -> dict | None:
    cands = candidates(day_matches)
    if len(cands) < PICKS:
        log(f"analiz üçlüsü {day}: yeterli aday yok ({len(cands)})")
        return None
    contexts = {c["m"]["mac_id"]: context_fn(c["m"]) for c in cands}
    with ThreadPoolExecutor(RESEARCH_N) as ex:
        found = list(ex.map(lambda c: research(c["m"], today, model, key), cands[:RESEARCH_N]))
    notes = {c["m"]["mac_id"]: t for c, (t, _) in zip(cands, found) if t}
    cost = sum(c_ for _, c_ in found)
    text = prompt(cands, contexts, notes)
    res, best, best_n = None, None, 99
    for _ in range(3):  # çelişen ya da genel gerekçe varsa düzelttirilir
        issues: list[str] = []
        j, c_ = ask_model(text, model, key)
        cost += c_
        res = validate(j or {}, cands, issues)
        generic = sum("genel" in x for x in issues)
        if res and generic < best_n:
            best, best_n = res, generic
        if (res and not generic) or not issues:
            break
        # Gerekçesi kendi tercihine ters düşen seçenek yanlış seçilmiştir: sonraki denemede listeden çıkar.
        for x in issues:
            mt = re.match(r"M(\d+):(\S+) seçimin gerekçesi tercihle çelişiyor", x)
            if mt and 0 < int(mt.group(1)) <= len(cands):
                cands[int(mt.group(1)) - 1]["good"].pop(mt.group(2), None)
        log(f"analiz üçlüsü {day}: " + "; ".join(issues) + " — yeniden soruluyor")
        text = prompt(cands, contexts, notes) + "\n\nÖnceki yanıtında hata vardı: " + "; ".join(issues) + \
            ". Çelişen tercih listeden çıkarıldı. Gerekçeler seçtiğin tercihle aynı yönde ve somut olmalı. JSON'u yeniden yaz."
    res = best
    if not res:
        log(f"analiz üçlüsü {day}: model yanıtı geçersiz, sonraki çalışmada tekrar denenecek (${cost:.4f})")
        return None
    picks, elim = res

    def item(c, extra):
        m = c["m"]
        return {"mac_id": m["mac_id"], "lig": m["lig"], "ev_sahibi": m["ev_sahibi"], "deplasman": m["deplasman"],
                "baslama_utc": m["baslama_utc"], **extra}

    rec = {
        "secimler": [item(cands[p["i"]], {"kod": p["kod"], "olasilik": round(cands[p["i"]]["good"][p["kod"]], 4),
                                          "gerekce": p["gerekce"]}) for p in picks],
        "elenenler": [item(cands[e["i"]], {"neden": e["neden"]}) for e in elim],
        "aday_sayisi": len(cands), "arastirilan": len(notes), "model": model, "maliyet_usd": round(cost, 5),
        "arastirma": notes,
        "kayit_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    log(f"analiz üçlüsü {day}: " + ", ".join(f"{s['ev_sahibi']}-{s['deplasman']} {s['kod']}" for s in rec["secimler"])
        + f" (${cost:.4f})")
    return rec


def public(store: dict, results: dict, today: str, yesterday: str) -> dict:
    def day(d):
        rec = store[d]
        sel = []
        for s in rec["secimler"]:
            r = results.get(s["mac_id"])
            sel.append({k: v for k, v in s.items()} | {"skor": r["skor"] if r else None,
                                                       "tuttu": settle(s["kod"], r["skor"]) if r else None})
        return {"tarih": d, "secimler": sel, "elenenler": rec.get("elenenler", []),
                "tutan": sum(x["tuttu"] is True for x in sel), "sonuclanan": sum(x["tuttu"] is not None for x in sel)}

    days = [day(d) for d in sorted(store)]
    done = [d for d in days if d["tarih"] < today and d["sonuclanan"] == len(d["secimler"]) > 0]
    return {
        "gunler": [d for d in days if d["tarih"] >= today],
        "dun": next((d for d in days if d["tarih"] == yesterday), None),
        "genel": {"gun": len(done), "tam_isabet_gun": sum(d["tutan"] == len(d["secimler"]) for d in done),
                  "tahmin": sum(len(d["secimler"]) for d in done), "tutan": sum(d["tutan"] for d in done)},
    }
