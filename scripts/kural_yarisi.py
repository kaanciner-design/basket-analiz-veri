"""Kural yarışı (futboldaki kural_yarisi.py'nin basketbol karşılığı): günün ücretsiz tahminini seçen kurallar her gün
yan yana çalışır, hepsinin seçimi kaydedilir. Bir kural son 30 günde mevcut kuralı açık farkla geçerse yayına geçer;
geçiş sağlık kaydına uyarı olarak yazılır (sessiz değişiklik yok).

Neden: futbolda 26 Kasım'da seçim kuralı değiştirildi, isabet düştü ve fark edilmedi.
Adaylar: güçlü tahminler (secim.py: favori %70-85, eleme yok), henüz başlamamış.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "kural_yarisi.json"
DEFAULT = "en_guvenli"   # yayındaki kural (2026-12-07): güveni en yüksek güçlü tahmin
WINDOW_DAYS = 30
MIN_DAYS = 12            # bir kuralın yayına geçmesi için en az sonuçlanmış gün
MARGIN = 2               # mevcut kuralı geçmek için en az bu kadar fazla tutan gün


def _p(m):
    return m["olasiliklar"][m["tahmin"]]


RULES = {
    # Yayındaki kural: en yüksek güven puanı.
    "en_guvenli": lambda c: max(c, key=lambda m: m.get("guven") or 0),
    # Günün en olası tahmini.
    "en_olasi": lambda c: max(c, key=_p),
    # Güçlü bandın ortası (%74-80): çok bariz olmayan ama sağlam favori.
    "bant_orta": lambda c: min(c, key=lambda m: abs(_p(m) - 0.77)),
}


def record(day: str, candidates: list[dict], store: dict) -> None:
    """Günün seçimlerini (bir kez) kaydeder."""
    if day in store or not candidates:
        return
    picks = {}
    for name, fn in RULES.items():
        m = fn(candidates)
        if m:
            picks[name] = {"mac_id": m["mac_id"], "tahmin": m["tahmin"], "olasilik": round(_p(m), 4)}
    store[day] = picks


def scores(store: dict, results: dict, today: str) -> dict[str, dict]:
    since = (date.fromisoformat(today) - timedelta(days=WINDOW_DAYS)).isoformat()
    out = {name: {"gun": 0, "tutan": 0} for name in RULES}
    for d, picks in store.items():
        if d.startswith("_") or not (since <= d < today):
            continue
        for name, p in picks.items():
            r = results.get(p["mac_id"])
            if name in out and r and r.get("sonuc"):
                out[name]["gun"] += 1
                out[name]["tutan"] += r["sonuc"] == p["tahmin"]
    return out


def active_rule(store: dict, results: dict, today: str, current: str | None) -> tuple[str, dict]:
    sc = scores(store, results, today)
    cur = current if current in RULES else DEFAULT
    best = max(RULES, key=lambda n: (sc[n]["tutan"] / sc[n]["gun"] if sc[n]["gun"] else 0, n == cur))
    if best != cur and sc[best]["gun"] >= MIN_DAYS and sc[best]["tutan"] >= sc[cur]["tutan"] + MARGIN:
        return best, sc
    return cur, sc
