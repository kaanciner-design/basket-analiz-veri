"""Günün Kombinasyonları (basketbol): günün maçlarından üç hazır paket (Sağlam 3, Dengeli 4, Cesur 5 tercih).
Futboldaki kombinasyon.py'nin basketbol karşılığı.

Akış:
 1. Tercih olasılıkları (kod): sayı farkı ve toplam sayı için normal dağılım. Fark ortalaması piyasanın kazanma
    olasılığına oturtulur (kazanır olasılığı piyasayla aynı), toplam ortalaması beklenen toplam sayıdır. Takım sayısı
    (ev = (toplam + fark) / 2) ve birleşik tercihler ("A kazanır ve maçta toplam N veya daha fazla sayı olur") bu iki
    dağılımdan hesaplanır (fark ve toplam bağımsız sayılır). Beraberlik yok; sonuç uzatmalar dahil final skordur.
 2. Öğrenme (kod): her tercih türünün kendi kaydımızdaki gerçek isabeti beklenenle karşılaştırılır; yeterli örnek
    birikince olasılık o yönde (sınırlı) düzeltilir. Aynı karne yapay zekaya geri bildirim olarak verilir.
 3. Seçim (yapay zeka): adaylar + bağlam + Analiz Üçlüsü'nün o günkü internet araştırması + karne → model her paket
    için yalnız VERİLEN seçeneklerden seçer ve kısa bir gerekçe yazar. Geçersiz ya da eksik tercihi kural doldurur.
 4. Paketler günde bir kez seçilir, sonra değişmez; maç sonu skoruyla işaretlenir. Paket olasılığı = tercihlerin
    çarpımı (farklı maçlar bağımsız sayılır).
Uygulamada bahis dili yok: paket, tercih, olasılık.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import NormalDist

import requests

import analiz_uclu as au

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "kombinasyonlar.json"
OPENROUTER_URL = au.OPENROUTER_URL
BANNED = re.compile(r"\b(kupon|banko|iddaa|iddia|bahis|oran\w*|handikap|tüyo|bet|bets|betting|odds|tips?|picks?)\b",
                    re.I)
N01 = NormalDist()

# Tercih türleri (kod öneki) -> etiket. N, kodun ":" sonrasıdır. Uygulamadaki comboLabel ve çevirilerle aynı olmalı.
KINDS = {
    "1": "{ev} kazanır",
    "2": "{dep} kazanır",
    "ev_fark": "{ev} en az {n} sayı farkla kazanır",
    "dep_fark": "{dep} en az {n} sayı farkla kazanır",
    "toplam_en_az": "Maçta toplam {n} veya daha fazla sayı olur",
    "toplam_en_fazla": "Maçta toplam en fazla {n} sayı olur",
    "ev_sayi": "{ev} en az {n} sayı atar",
    "dep_sayi": "{dep} en az {n} sayı atar",
    "1_toplam_en_az": "{ev} kazanır ve maçta toplam {n} veya daha fazla sayı olur",
    "2_toplam_en_az": "{dep} kazanır ve maçta toplam {n} veya daha fazla sayı olur",
    "1_toplam_en_fazla": "{ev} kazanır ve maçta toplam en fazla {n} sayı olur",
    "2_toplam_en_fazla": "{dep} kazanır ve maçta toplam en fazla {n} sayı olur",
}

PACKAGES = {
    "saglam": {"ad": "Sağlam", "n": 3, "band": (0.72, 0.93)},
    "dengeli": {"ad": "Dengeli", "n": 4, "band": (0.55, 0.78)},
    "cesur": {"ad": "Cesur", "n": 5, "band": (0.33, 0.60)},
}
TOTAL_OFFSETS = (4, 8, 12)     # beklenen toplamdan uzaklık (en az / en fazla çizgileri)
MARGIN_STEPS = (3, 5, 8, 10)   # "en az N sayı farkla kazanır" eşikleri
TEAM_OFFSETS = (4, 8, 12)      # takımın beklenen sayısının bu kadar altı
MAX_MATCHES = 14
OPTS_PER_PACKAGE = 4
LEARN_DAYS = 60
LEARN_MIN_N = 25
LEARN_K = 40
LEARN_CLIP = (0.85, 1.12)


def kind_of(code: str) -> str:
    return code.partition(":")[0]


# ------------------------------------------------------------------ olasılıklar

def _ge(n: int, mu: float, sig: float) -> float:
    """Tam sayılı sonuç için P(X >= n)."""
    return 1 - N01.cdf((n - 0.5 - mu) / sig)


def _le(n: int, mu: float, sig: float) -> float:
    return N01.cdf((n + 0.5 - mu) / sig)


def match_probs(m: dict) -> dict[str, float] | None:
    if m.get("durum") != "ok" or not m.get("olasiliklar") or not (m.get("sayi") or {}).get("toplam"):
        return None
    p1 = min(0.99, max(0.01, m["olasiliklar"]["1"]))
    sig = au.SIGMA.get(m["lig"], au.SIGMA["basketball_nba"])
    sd, st = sig["fark"], sig["toplam"]
    mu_t = float(m["sayi"]["toplam"])
    # Fark ortalaması: P(fark >= 1) = piyasanın ev sahibi kazanma olasılığı.
    mu_d = 0.5 + sd * N01.inv_cdf(p1)
    out: dict[str, float] = {"1": p1, "2": 1 - p1}
    fav, mu_fav = ("ev", mu_d) if mu_d >= 0 else ("dep", -mu_d)
    for n in MARGIN_STEPS:
        if n < mu_fav + 2:  # beklenen farkın çok üstündeki eşikler anlamsız
            out[f"{fav}_fark:{n}"] = _ge(n, mu_fav, sd)
    win = {"1": p1, "2": 1 - p1}
    for off in TOTAL_OFFSETS:
        lo, hi = int(round(mu_t - off)), int(round(mu_t + off))
        p_lo, p_hi = _ge(lo, mu_t, st), _le(hi, mu_t, st)
        out[f"toplam_en_az:{lo}"] = p_lo
        out[f"toplam_en_fazla:{hi}"] = p_hi
        for w, pw in win.items():
            out[f"{w}_toplam_en_az:{lo}"] = pw * p_lo
            out[f"{w}_toplam_en_fazla:{hi}"] = pw * p_hi
    # Takım sayısı: ev = (T + D) / 2 → ev >= N ⇔ T + D >= 2N.
    s_sum = math.sqrt(st ** 2 + sd ** 2)
    for side, mu_side in (("ev", (mu_t + mu_d) / 2), ("dep", (mu_t - mu_d) / 2)):
        for off in TEAM_OFFSETS:
            n = int(round(mu_side - off))
            out[f"{side}_sayi:{n}"] = 1 - N01.cdf((2 * n - 1 - 2 * mu_side) / s_sum)
    out["_mu"] = (round(mu_t, 1), round(mu_d, 1))
    return out


def settle(code: str, skor: str | None) -> bool | None:
    """Uzatmalar dahil final skor ('ev-dep')."""
    try:
        h, a = (int(x) for x in str(skor).split("-"))
    except (ValueError, AttributeError):
        return None
    kind, _, n = code.partition(":")
    n = int(n) if n else 0
    t = h + a
    return {
        "1": h > a, "2": a > h,
        "ev_fark": h - a >= n, "dep_fark": a - h >= n,
        "toplam_en_az": t >= n, "toplam_en_fazla": t <= n,
        "ev_sayi": h >= n, "dep_sayi": a >= n,
        "1_toplam_en_az": h > a and t >= n, "2_toplam_en_az": a > h and t >= n,
        "1_toplam_en_fazla": h > a and t <= n, "2_toplam_en_fazla": a > h and t <= n,
    }.get(kind)


def label(code: str, m: dict) -> str:
    kind, _, n = code.partition(":")
    return KINDS[kind].format(ev=m["ev_sahibi"], dep=m["deplasman"], n=n)


# ------------------------------------------------------------------ öğrenme: kendi karnemiz

def graded_legs(stores: list[tuple[dict, str]], results: dict, today: str,
                days: int = LEARN_DAYS) -> list[tuple[str, float, bool]]:
    """Son N günün sonuçlanmış tercihleri: (tür, verdiğimiz olasılık, tuttu)."""
    since = (date.fromisoformat(today) - timedelta(days=days)).isoformat()
    out = []
    for store, kind in stores:
        for d, rec in store.items():
            if d < since or d >= today:
                continue
            legs = rec.get("secimler", []) if kind == "uclu" else [
                leg for pk in (rec.get("paketler") or {}).values() for leg in pk.get("secimler", [])]
            seen = set()
            for leg in legs:
                key = (leg["mac_id"], leg["kod"])
                if key in seen:
                    continue
                seen.add(key)
                r = results.get(leg["mac_id"])
                ok = settle(leg["kod"], r["skor"]) if r else None
                if ok is not None:
                    out.append((kind_of(leg["kod"]), float(leg.get("olasilik_ham", leg["olasilik"])), ok))
    return out


def learn(legs: list[tuple[str, float, bool]]) -> dict[str, dict]:
    """Tercih türü başına karne ve olasılık düzeltme katsayısı (az örnekte zayıf, sınırlı)."""
    by: dict[str, list] = {}
    for kind, p, ok in legs:
        s = by.setdefault(kind, [0, 0, 0.0])
        s[0] += 1
        s[1] += ok
        s[2] += p
    out = {}
    for kind, (n, hits, exp) in by.items():
        f = 1.0
        if n >= LEARN_MIN_N:
            f = (hits + LEARN_K * exp / n) / (exp + LEARN_K * exp / n)
            f = max(LEARN_CLIP[0], min(LEARN_CLIP[1], f))
        out[kind] = {"n": n, "tutan": hits, "beklenen": round(exp, 1), "katsayi": round(f, 3)}
    return out


def feedback_lines(stats: dict[str, dict], pkg_hist: list[str]) -> list[str]:
    lines = []
    for kind, s in sorted(stats.items(), key=lambda x: -x[1]["n"]):
        if s["n"] < 5 or kind not in KINDS:
            continue
        name = KINDS[kind].format(ev="ev sahibi", dep="deplasman", n="N")
        lines.append(f"- {name}: {s['n']} tercihin {s['tutan']}'i tuttu (olasılıklara göre beklenen {s['beklenen']})")
    return lines + pkg_hist


# ------------------------------------------------------------------ adaylar

def build_candidates(day_matches: list[dict], stats: dict[str, dict]) -> list[dict]:
    cands = []
    for m in day_matches:
        probs = match_probs(m)
        if not probs:
            continue
        adj = {}
        for code, v in probs.items():
            if code.startswith("_"):
                continue
            f = (stats.get(kind_of(code)) or {}).get("katsayi", 1.0)
            adj[code] = min(0.97, v * f)
        prio = au.LEAGUE_PRIORITY.get(m["lig"], 1) + (3 if au._turkish(m) else 0)
        cands.append({"m": m, "ham": probs, "p": adj, "prio": prio})
    cands.sort(key=lambda c: (-c["prio"], c["m"]["baslama_utc"]))
    return cands[:MAX_MATCHES]


def package_options(c: dict, pkg: dict) -> dict[str, float]:
    lo, hi = pkg["band"]
    opts = {k: v for k, v in c["p"].items() if lo <= v <= hi}
    return dict(sorted(opts.items(), key=lambda x: -x[1])[:OPTS_PER_PACKAGE])


def prompt(cands, contexts, notes, feedback) -> str:
    L = ["Bugünün basketbol maçları, bağlamları ve her paket için hesapladığımız seçenekler aşağıda. "
         "Bütün tercihler uzatmalar dahil final skora göre değerlendirilir; basketbolda beraberlik yoktur.", ""]
    for i, c in enumerate(cands, 1):
        m = c["m"]
        mu_t, mu_d = c["ham"]["_mu"]
        lead = m["ev_sahibi"] if mu_d >= 0 else m["deplasman"]
        L.append(f"[M{i}] {m['ev_sahibi']} - {m['deplasman']} ({'NBA' if m['lig'] == 'basketball_nba' else 'EuroLeague'}, "
                 f"{m['baslama_utc'][11:16]} UTC), beklenen toplam {mu_t:.0f} sayı, beklenen fark {lead} lehine "
                 f"{abs(mu_d):.0f}")
        for key, pkg in PACKAGES.items():
            opts = package_options(c, pkg)
            if opts:
                L.append(f"   {pkg['ad']} için: " + "; ".join(
                    f"M{i}:{k} = {label(k, m)} (%{v * 100:.0f})" for k, v in opts.items()))
        for line in contexts.get(m["mac_id"], []):
            L.append(f"   - {line}")
        note = notes.get(m["mac_id"])
        if note:
            L.append("   Güncel araştırma (internet):")
            L += [f"     {ln.strip()}" for ln in note.splitlines() if ln.strip()][:12]
    if feedback:
        L += ["", "Kendi geçmiş karnen (son 60 gün; bundan ders çıkar, tutmayan tercih türlerinde daha seçici ol):"]
        L += feedback
    L += ["",
          "Sen deneyimli bir basketbol analistisin. Üç hazır paket oluştur:",
          f"- saglam: TAM {PACKAGES['saglam']['n']} tercih, yalnız 'Sağlam için' seçeneklerinden; amaç hepsinin "
          "birlikte gerçekleşmesi. En güvenilir tercihleri seç.",
          f"- dengeli: TAM {PACKAGES['dengeli']['n']} tercih, yalnız 'Dengeli için' seçeneklerinden.",
          f"- cesur: TAM {PACKAGES['cesur']['n']} tercih, yalnız 'Cesur için' seçeneklerinden; daha düşük olasılıklı "
          "ama bugünkü duruma göre gerçekçi tercihler.",
          "- Bir paketteki tercihler FARKLI maçlardan olmalı. Paketler arasında aynı maç kullanılabilir.",
          "- Güncel araştırmadaki sakat ve durumu belirsiz oyuncuları, üst üste ikinci gün yorgunluğunu, son maç "
          "skorlarını ve formu bizim olasılıklarla birleştir. Yıldızı belirsiz ya da üst üste ikinci gün oynayan "
          "favorinin galibiyetini Sağlam pakete koyma.",
          "- Yalnız verilen seçenek kodlarını aynen kullan (ör. M3:ev_fark:5); yeni seçenek ya da olasılık uydurma.",
          "- Her paket için 'mantik' yaz: NEDEN bu tercihler? Bağlamdan ve güncel araştırmadan 1-2 somut gerekçe ver "
          "(ör. 'Thunder evinde son 5 maçını kazandı, Nets'te iki ilk beş oyuncusu yok; Kings ile Hawks son "
          "maçlarında 120'nin üstünde sayı attı'). Tercihleri tek tek sayma, liste yapma. En fazla 30 kelime, akıcı "
          "Türkçe. Toplam sayı geçen tercihler iki takımın TOPLAM sayısıdır; bir takımın attığı sayı gibi yazma. "
          "'Üst', 'alt', 'handikap' gibi kısaltma ya da bülten dili kullanma; tercihleri yukarıdaki açık adlarıyla an.",
          "- Yalnız verilen bilgileri kullan; verilmeyen oyuncu, sakatlık ya da istatistik uydurma; seçenek kodlarını "
          "gerekçeye yazma.",
          "- 'kupon', 'banko', 'iddaa', 'bahis', 'oran' kelimelerini kullanma.",
          "Yalnız şu JSON'u döndür:",
          '{"saglam": {"secimler": ["<kod>", "<kod>", "<kod>"], "mantik": "..."},'
          ' "dengeli": {"secimler": [4 kod], "mantik": "..."}, "cesur": {"secimler": [5 kod], "mantik": "..."}}']
    return "\n".join(L)


def ask(text: str, model: str, key: str, log=print) -> tuple[dict | None, float]:
    cost = 0.0
    body = {"model": model, "messages": [{"role": "user", "content": text}], "temperature": 0.2,
            "max_tokens": 4000, "usage": {"include": True}}
    if "lite" not in model:
        body["reasoning"] = {"effort": "low"}
    for attempt in range(3):
        try:
            r = requests.post(OPENROUTER_URL, headers={"Authorization": f"Bearer {key}"}, json=body, timeout=120)
            if r.status_code != 200:
                log(f"kombinasyon modeli HTTP {r.status_code}: {r.text[:200]}")
                continue
            b = r.json()
            cost += float((b.get("usage") or {}).get("cost") or 0)
            c = b["choices"][0]["message"]["content"] or ""
            return json.loads(re.search(r"\{.*\}", c, re.S).group(0)), cost
        except Exception as e:
            log(f"kombinasyon modeli yanıtı okunamadı (deneme {attempt + 1}): {type(e).__name__}")
            continue
    return None, cost


def _clean(text: str) -> str | None:
    t = str(text or "").strip()
    if not t or re.search(r"\b(?:M\d+:)?[a-z_]+:\d+\b|\bM\d+\b", t):
        return None
    if BANNED.search(t.replace("İ", "i").lower()) or re.search(r"\b(üst|alt)\b", t, re.I):
        return None
    return t[:240]


def validate_package(key: str, raw: dict, cands: list[dict]) -> list[tuple[int, str]]:
    pkg = PACKAGES[key]
    legs, used = [], set()
    for s in (raw or {}).get("secimler") or []:
        mt = re.fullmatch(r"M(\d+):(\w+(?::\d+)?)", str(s).strip())
        if not mt:
            continue
        i, code = int(mt.group(1)) - 1, mt.group(2)
        if not (0 <= i < len(cands)) or i in used or code not in package_options(cands[i], pkg):
            continue
        used.add(i)
        legs.append((i, code))
    return legs[:pkg["n"]]


def rule_package_all(key: str, cands: list[dict]) -> list[tuple[int, str]]:
    """Yedek: her maçtan bandın en olası seçeneği, olasılık sırasıyla."""
    pkg = PACKAGES[key]
    best = []
    for i, c in enumerate(cands):
        opts = package_options(c, pkg)
        if opts:
            code, p = next(iter(opts.items()))
            best.append((p, i, code))
    best.sort(reverse=True)
    return [(i, code) for _, i, code in best]


def fill_package(key: str, legs: list[tuple[int, str]], cands: list[dict]) -> list[tuple[int, str]] | None:
    """Modelin geçerli seçimlerini korur, eksik kalanları kural tabanlı seçimle (farklı maçlardan) tamamlar."""
    pkg = PACKAGES[key]
    used = {i for i, _ in legs}
    for i, code in rule_package_all(key, cands):
        if len(legs) >= pkg["n"]:
            break
        if i not in used:
            legs.append((i, code))
            used.add(i)
    return legs if len(legs) >= pkg["n"] else None


# ------------------------------------------------------------------ günlük seçim

def package_history(store: dict, results: dict, today: str, days: int = 30) -> list[str]:
    since = (date.fromisoformat(today) - timedelta(days=days)).isoformat()
    lines = []
    for key, pkg in PACKAGES.items():
        done = won = 0
        for d, rec in store.items():
            if not (since <= d < today):
                continue
            legs = ((rec.get("paketler") or {}).get(key) or {}).get("secimler") or []
            res = [settle(x["kod"], (results.get(x["mac_id"]) or {}).get("skor")) for x in legs]
            if legs and all(r is not None for r in res):
                done += 1
                won += all(res)
        if done:
            lines.append(f"- {pkg['ad']} paket: {done} günün {won}'inde tamamen tuttu")
    return lines


def choose_day(day: str, day_matches: list[dict], context_fn, notes: dict[str, str], stats: dict,
               feedback: list[str], model: str, key: str, log) -> dict | None:
    cands = build_candidates(day_matches, stats)
    if len(cands) < PACKAGES["cesur"]["n"]:
        log(f"kombinasyon {day}: yeterli maç yok ({len(cands)})")
        return None
    contexts = {}
    for c in cands:
        try:
            contexts[c["m"]["mac_id"]] = context_fn(c["m"])
        except Exception:
            contexts[c["m"]["mac_id"]] = []
    j, cost = ask(prompt(cands, contexts, notes, feedback), model, key, log) if key else (None, 0.0)
    if key and j is None:
        log(f"kombinasyon {day}: model yanıt vermedi, kural tabanlı seçim")
    packages = {}
    for pk in PACKAGES:
        raw = (j or {}).get(pk) or {}
        ai_legs = validate_package(pk, raw, cands) if j is not None else []
        n = PACKAGES[pk]["n"]
        source = "yapay_zeka" if len(ai_legs) >= n else ("yapay_zeka+kural" if ai_legs else "kural")
        if j is not None and len(ai_legs) < n:
            log(f"kombinasyon {day} {pk}: modelin {len(ai_legs)}/{n} seçimi geçerli {raw.get('secimler')}")
        legs = fill_package(pk, ai_legs, cands)
        # Gerekçe yalnız paketin tamamı modelin seçimiyse gösterilir (aksi halde seçimle çelişebilir).
        mantik = _clean(raw.get("mantik")) if source == "yapay_zeka" else None
        if source == "yapay_zeka" and not mantik:
            log(f"kombinasyon {day} {pk}: gerekçe reddedildi: {str(raw.get('mantik'))[:120]}")
        if not legs:
            continue
        sel, joint = [], 1.0
        for i, code in legs:
            m = cands[i]["m"]
            p = cands[i]["p"][code]
            joint *= p
            sel.append({"mac_id": m["mac_id"], "lig": m["lig"], "ev_sahibi": m["ev_sahibi"],
                        "deplasman": m["deplasman"], "baslama_utc": m["baslama_utc"], "kod": code,
                        "etiket": label(code, m), "olasilik": round(p, 4),
                        "olasilik_ham": round(cands[i]["ham"][code], 4)})
        packages[pk] = {"ad": PACKAGES[pk]["ad"], "secimler": sel, "olasilik": round(joint, 4),
                        "mantik": mantik, "kaynak": source}
    if not packages:
        return None
    rec = {"paketler": packages, "aday_mac": len(cands), "model": model, "maliyet_usd": round(cost, 5),
           "ogrenme": {k: v for k, v in stats.items() if v["katsayi"] != 1.0},
           "kayit_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    log(f"kombinasyon {day}: " + " | ".join(
        f"{p['ad']} %{p['olasilik'] * 100:.0f} ({p['kaynak']})" for p in packages.values()) + f" (${cost:.4f})")
    return rec


def public(store: dict, results: dict, today: str, yesterday: str) -> dict:
    def day(d):
        out = {}
        for key, pk in (store[d].get("paketler") or {}).items():
            sel = []
            for s in pk["secimler"]:
                r = results.get(s["mac_id"])
                sel.append({k: v for k, v in s.items() if k != "olasilik_ham"} |
                           {"skor": r["skor"] if r else None, "tuttu": settle(s["kod"], r["skor"]) if r else None})
            done = all(x["tuttu"] is not None for x in sel)
            out[key] = {**{k: v for k, v in pk.items() if k not in ("secimler", "kaynak")}, "secimler": sel,
                        "tuttu": (all(x["tuttu"] for x in sel) if done else None),
                        "tutan": sum(x["tuttu"] is True for x in sel)}
        return {"tarih": d, "paketler": out}

    days = [day(d) for d in sorted(store)]
    done_days = [d for d in days if d["tarih"] < today]
    genel = {}
    for key in PACKAGES:
        fin = [d["paketler"][key]["tuttu"] for d in done_days if key in d["paketler"]
               and d["paketler"][key]["tuttu"] is not None]
        genel[key] = {"gun": len(fin), "tuttu": sum(fin)}
    return {"gunler": [d for d in days if d["tarih"] >= today],
            "dun": next((d for d in days if d["tarih"] == yesterday), None),
            "genel": genel}
