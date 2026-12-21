#!/usr/bin/env python3
"""Basketbol günlük veri akışı: oranlar -> olasılıklar -> tahminler -> sonuçlar -> uygulama JSON'u.

Futbol veri hattından (mac-analiz-veri) uyarlandı. Farklar:
- Maç sonucu iki yönlü ("1" ev sahibi, "2" deplasman; uzatma dahil, beraberlik yok). Güven = 2p - 1.
- Toplam sayı ve fark tahmin olarak verilmez (ana çizgide ~%50/%50); "beklenen toplam" ve "beklenen fark" bilgi olarak.
- Günde iki çalışma (slot): sabah (EuroLeague kilidi, NBA ön görüntü) ve akşam (NBA kilidi, sakatlık raporundan sonra).
- Skorlar: NBA için ESPN, EuroLeague için resmi EuroLeague API'si (ikisi de ücretsiz); The Odds API /scores yedek.
- Takım adları ekrana ve AI'a sponsorsuz kısa adla gider; bahis sponsoru içeren ad hiçbir yerde görünmez.

Sadece standart kütüphane + requests. Tüm zamanlar UTC. Anahtarlar ortam değişkenlerinden okunur, hiçbir yere yazılmaz.
"""

from __future__ import annotations

import csv
import difflib
import functools
import json
import os
import re
import statistics
import sys
import traceback
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import analiz_uclu
import kombinasyon
import kural_yarisi
import secim

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RAW_ODDS = DATA / "raw" / "odds"
RAW_SCORES = DATA / "raw" / "scores"
RAW_SCORES_FREE = DATA / "raw" / "scores_espn"  # ESPN ve EuroLeague API skorları, The Odds API biçimine eşlenmiş
RAW_INJURIES = DATA / "raw" / "injuries"
PREDICTIONS = DATA / "predictions"
CREDIT_LOG = DATA / "kredi_log.csv"
TRACK_RECORD = DATA / "track_record.json"
PUBLIC_TODAY = ROOT / "public" / "bugun.json"
PUBLIC_RECORD = ROOT / "public" / "basari.json"
PUBLIC_HISTORY = ROOT / "public" / "gecmis.json"
HEALTH_DIR = DATA / "health"
FREE_PICKS = DATA / "ucretsiz_tahminler.json"
TOP_PICKS = DATA / "gunun_en_guclu_3.json"
SELECTION_LOG = DATA / "secim_kaydi.json"  # her maçın güçlü/net favori/eleme durumu (ölçüm için)
TOP_PICKS_SIZE = 3
LOCAL_TZ = ZoneInfo("Europe/Istanbul")
# "Maç gecesi": NBA maçları TR saatiyle sabaha karşı oynanır. Gece 10:00'a kadar başlayan maç bir önceki geceye sayılır.
NIGHT_SHIFT = timedelta(hours=10)
HIGH_CONFIDENCE = 0.40  # favori olasılığı >= %70 (Kaan, 2026-11-21)
MEDIUM_CONFIDENCE = 0.20  # favori olasılığı >= %60
HISTORY_LIMIT = 400

ODDS_API_BASE = "https://api.the-odds-api.com/v4"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "").strip()
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
AI_ONLY = os.environ.get("SADECE_AI") == "1"

OUTCOMES = ("1", "2")
CONFIDENCE_BUCKETS = (("0-0.20", 0.0, 0.20), ("0.20-0.40", 0.20, 0.40), ("0.40+", 0.40, float("inf")))
# Kalibrasyon: favoriye verdiğimiz olasılık dilimleri (uygulamadaki "söylediğimiz - gerçekleşen" grafiği)
CALIBRATION_BINS = ((0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 1.01))

# Türkçe metinde bahis dili; "handikap" bahis bülteni terimi, "alt/üst" bülten gösterimi.
BANNED_WORDS = re.compile(r"\b(kupon|banko|iddaa|iddia|bahis|oran|handikap|tüyo)", re.IGNORECASE)
BANNED_FOREIGN = re.compile(
    r"\b(bet|bets|betting|odds|tips|tipster|picks?|bookmakers?|sportsbooks?|parlays?|spreads?|moneyline|props|"
    r"handicap|apuestas?|cuotas?|momios|wetten|wette|\w*wetten|wettanbieter\w*|quoten|tipps?|paris sportifs?|"
    r"cotes?|parieurs?|scommess\w*|quote|apostas?|bolão|quiniela)\b",
    re.IGNORECASE,
)
# Takım adlarındaki sponsorlar (ör. "Partizan Mozzart Bet Belgrade"): ad listesinde yoksa bu kelimeler atılır.
SPONSOR_WORDS = re.compile(r"\b(mozzart|meridianbet|meridian|bet\w*|tarfin|fuzul|rapyd|aktor|ibi|kosner|ldlc|"
                           r"armani|segafredo|nis|beko|pinnacle|stoiximan|novibet|bwin|superbet|admiral\w*)\b",
                           re.IGNORECASE)

LEAGUE_NAMES = {"basketball_nba": "NBA", "basketball_euroleague": "EuroLeague", "basketball_nbl": "NBL (Avustralya)",
                "basketball_ncaab": "NCAA (ABD üniversite)", "basketball_wncaab": "NCAA kadınlar (ABD üniversite)"}

# The Odds API adı -> uygulamada görünen kısa ad (EuroLeague; NBA adları zaten sade).
DISPLAY_NAMES = {
    "ASVEL Lyon Villeurbanne": "ASVEL",
    "Anadolu Efes": "Anadolu Efes",
    "Beşiktaş J.K.": "Beşiktaş",
    "Dubai Basketball": "Dubai",
    "FC Barcelona Bàsquet": "Barcelona",
    "FC Bayern München": "Bayern Münih",
    "Fenerbahce SK": "Fenerbahçe",
    "Hapoel Tel Aviv": "Hapoel Tel Aviv",
    "KK Crvena zvezda": "Kızılyıldız",
    "KK Partizan NIS": "Partizan",
    "Maccabi Tel Aviv": "Maccabi Tel Aviv",
    "Olympiacos": "Olympiakos",
    "Pallacanestro Olimpia Milano": "Olimpia Milano",
    "Panathinaikos": "Panathinaikos",
    "Paris Basketball": "Paris",
    "Real Madrid": "Real Madrid",
    "Saski Baskonia": "Baskonia",
    "Valencia Basket": "Valencia",
    "Virtus Segafredo Bologna": "Virtus Bologna",
    "Žalgiris": "Žalgiris",
}


def display_name(name: str) -> str:
    """Ekrana/AI'a giden ad. Listede yoksa sponsor kelimeleri atılır; bahis kelimesi asla kalmaz."""
    if name in DISPLAY_NAMES:
        return DISPLAY_NAMES[name]
    clean = re.sub(r"\s+", " ", SPONSOR_WORDS.sub(" ", name)).strip()
    return clean or name


# AI bağlamı eşikleri
CONTEXT_MIN_LEAGUE_SAMPLES = 25
CONTEXT_MIN_RECORD_SAMPLES = 10
SPREAD_LOW = 0.006
SPREAD_HIGH = 0.016

NOW = datetime.now(timezone.utc)
TODAY = NOW.date()
TODAY_STR = TODAY.isoformat()
HEALTH: dict = {"hatalar": [], "uyarilar": [], "sayilar": {}}


# ---------------------------------------------------------------- yardımcılar

def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {redact(msg)}", flush=True)


def error(msg: str) -> None:
    log(f"HATA {msg}")
    HEALTH["hatalar"].append(redact(msg))


def warn(msg: str) -> None:
    log(f"UYARI: {msg}")
    HEALTH["uyarilar"].append(redact(msg))


def redact(text: str) -> str:
    for secret in (ODDS_API_KEY, OPENROUTER_API_KEY):
        if secret:
            text = text.replace(secret, "***")
    return text


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def read_json(path: Path, default=None):
    try:
        with path.open(encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)


def load_config() -> dict:
    return read_json(ROOT / "config.json")


def current_slot(cfg: dict) -> str:
    """Bu çalışmanın slotu: SLOT ortam değişkeni ya da UTC saatine göre."""
    forced = os.environ.get("SLOT", "").strip()
    if forced in ("sabah", "aksam"):
        return forced
    return "sabah" if NOW.hour < cfg["slotlar"]["sabah_bitis_saati_utc"] else "aksam"


def night_of(utc_iso: str) -> str:
    """Maçın ait olduğu gece (TR saati, NIGHT_SHIFT kaydırmalı): 03:00 TR'de başlayan NBA maçı önceki geceye."""
    return (parse_time(utc_iso).astimezone(LOCAL_TZ) - NIGHT_SHIFT).date().isoformat()


def tonight() -> str:
    return (NOW.astimezone(LOCAL_TZ) - NIGHT_SHIFT).date().isoformat()


# ------------------------------------------------------------- The Odds API

class OddsClient:
    def __init__(self, min_remaining: int):
        self.min_remaining = min_remaining
        self.remaining: int | None = None
        self.spent = 0

    @property
    def budget_ok(self) -> bool:
        return self.remaining is None or self.remaining >= self.min_remaining

    def get(self, path: str, league: str, **params):
        params["apiKey"] = ODDS_API_KEY
        try:
            resp = requests.get(f"{ODDS_API_BASE}{path}", params=params, timeout=30)
        except requests.RequestException as e:
            raise RuntimeError(f"istek hatası: {type(e).__name__}: {redact(str(e))}") from None
        self._record_credits(path, league, resp)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {redact(resp.text[:300])}")
        return resp.json()

    def _record_credits(self, path: str, league: str, resp) -> None:
        h = resp.headers
        remaining, used, last = h.get("x-requests-remaining"), h.get("x-requests-used"), h.get("x-requests-last")
        try:
            if remaining is not None:
                self.remaining = int(float(remaining))
            self.spent += int(float(last or 0))
        except ValueError:
            pass
        log(f"kredi: {path} [{league or '-'}] kalan={remaining} kullanılan={used} son={last}")
        CREDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        new_file = not CREDIT_LOG.exists()
        with CREDIT_LOG.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["zaman_utc", "endpoint", "lig", "http_durum", "kalan", "kullanilan", "son_istek_maliyeti"])
            w.writerow([iso(datetime.now(timezone.utc)), path, league, resp.status_code, remaining, used, last])


def save_raw(base: Path, league: str, endpoint: str, params: dict, data, extra: dict | None = None) -> None:
    path = base / TODAY_STR / f"{league}.json"
    if path.exists():
        # Aynı gün ikinci çalışma (akşam slotu): sabah görüntüsü kaybolmasın (olasılık değişimi ve arşiv için).
        prev = read_json(path, {}) or {}
        stamp = (prev.get("fetched_at_utc") or "").replace(":", "").replace("-", "") or "bilinmiyor"
        keep = DATA / "raw" / "_onceki" / base.name / TODAY_STR / f"{league}@{stamp}.json"
        keep.parent.mkdir(parents=True, exist_ok=True)
        path.replace(keep)
    write_json(path, {
        "fetched_at_utc": iso(datetime.now(timezone.utc)),
        "league": league,
        "endpoint": endpoint,
        "params": params,
        **(extra or {}),
        "response": data,
    })


def fetch_active_leagues(client: OddsClient, leagues: list[str]) -> list[str]:
    sports = client.get("/sports", "")  # kota harcamaz
    active = {s["key"] for s in sports if s.get("active")}
    for lg in leagues:
        if lg not in active:
            log(f"{lg}: aktif değil (sezon dışı), atlanıyor")
    return [lg for lg in leagues if lg in active]


def fetch_odds(client: OddsClient, leagues: list[str], cfg: dict, slot: str) -> None:
    oc = cfg["odds"]
    params = {"regions": oc["regions"], "markets": oc["markets"], "oddsFormat": oc["odds_format"]}
    for lg in leagues:
        if not client.budget_ok:
            warn(f"kalan kredi {client.remaining} < {client.min_remaining}, oran çekme durduruldu")
            return
        try:
            data = client.get(f"/sports/{lg}/odds", lg, **params)
            save_raw(RAW_ODDS, lg, f"/v4/sports/{lg}/odds", params, data, {"slot": slot})
            log(f"{lg}: {len(data)} maç oranı kaydedildi ({slot})")
        except Exception as e:
            error(f"{lg} oran: {e}")


def odds_snapshots(league: str):
    """Bir ligin bütün ham oran görüntüleri, en yeni önce: (tarih, içerik)."""
    if not RAW_ODDS.exists():
        return
    for folder in sorted((p for p in RAW_ODDS.glob("*") if p.is_dir()), reverse=True):
        raw = read_json(folder / f"{league}.json")
        if raw is not None:
            try:
                yield date.fromisoformat(folder.name), raw
            except ValueError:
                continue


def latest_odds_file(league: str) -> tuple[date, dict] | None:
    return next(odds_snapshots(league), None)


def credits_spent_today() -> int:
    total = 0
    try:
        with CREDIT_LOG.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if (r.get("zaman_utc") or "").startswith(TODAY_STR):
                    try:
                        total += int(float(r.get("son_istek_maliyeti") or 0))
                    except ValueError:
                        pass
    except FileNotFoundError:
        pass
    return total


def days_until_credit_reset(reset_day: int) -> int:
    if TODAY.day < reset_day:
        reset = TODAY.replace(day=reset_day)
    else:
        y, m = (TODAY.year + 1, 1) if TODAY.month == 12 else (TODAY.year, TODAY.month + 1)
        reset = date(y, m, reset_day)
    return max(1, (reset - TODAY).days)


def plan_odds(leagues: list[str], cfg: dict, remaining: int | None, slot: str) -> list[str]:
    """Bu slotta hangi liglerin oranı çekilecek; aylık krediyi ay sonuna kadar yetecek şekilde böler.

    Zorunlu: ligin kilit slotunda, kilit penceresinde tahmini kaydedilmemiş maçı olan lig; ya da fikstür bilgisi
    eski (odds_refresh_days) olan lig. Tazeleme: ligin tazeleme slotunda, yaklaşan maçı olan lig; sadece günlük pay
    izin verirse (olasılık değişimi ve arşiv için; kilitli tahmini değiştirmez).
    Aynı lig aynı slotta iki kez çekilmez.
    """
    oc = cfg["odds"]
    horizon = NOW + timedelta(hours=oc["odds_lookahead_hours"])
    cost = len(oc["regions"].split(",")) * len(oc["markets"].split(","))
    predicted = {p["mac_id"] for p in load_all_predictions()}
    mandatory: list[str] = []
    optional: list[tuple[datetime, str]] = []
    for lg in leagues:
        la = cfg["lig_ayarlari"].get(lg, {})
        latest = latest_odds_file(lg)
        if latest is None or (TODAY - latest[0]).days >= oc["odds_refresh_days"]:
            mandatory.append(lg)
            continue
        if latest[0] == TODAY and latest[1].get("slot") == slot:
            log(f"{lg}: bu slotta ({slot}) zaten çekildi")
            continue
        upcoming = [ev for ev in latest[1].get("response") or [] if NOW < parse_time(ev["commence_time"]) <= horizon]
        lock_end = NOW + timedelta(hours=la.get("kilit_penceresi_saat", 16))
        if slot == la.get("kilit_slotu"):
            # NBA isteği sadece ~24 saati getirir; önceki görüntüde maç görünmese de kilit slotunda çekilir.
            if lg == "basketball_nba" or any(ev["id"] not in predicted and parse_time(ev["commence_time"]) <= lock_end
                                             for ev in upcoming):
                mandatory.append(lg)
            else:
                log(f"{lg}: kilit penceresinde tahmini bekleyen maç yok")
        elif slot in SLOT_LOCK_TIME and any(ev["id"] not in predicted and starts_before_lock(parse_time(ev["commence_time"]), la)
                 for ev in upcoming):
            # Bir sonraki kilit çalışmasından önce başlayan maç (NBA öğle maçı vb.) bu slotta kilitlenmeli.
            log(f"{lg}: kilit saatinden önce başlayan maç var, oran zorunlu")
            mandatory.append(lg)
        elif slot in la.get("tazeleme_slotlari", []) and (upcoming or lg == "basketball_nba"):
            first = min((parse_time(ev["commence_time"]) for ev in upcoming), default=horizon)
            optional.append((first, lg))
        else:
            log(f"{lg}: bu slot ({slot}) bu lig için değil")

    spent_today = credits_spent_today()
    days_left = days_until_credit_reset(oc["kredi_yenilenme_gunu"])
    plan = {"slot": slot, "zorunlu": mandatory, "tazeleme": [], "atlanan_tazeleme": [], "kalan_kredi": remaining,
            "ay_sonuna_gun": days_left, "bugun_harcanan_onceden": spent_today}
    if remaining is None:
        warn("kalan kredi bilinmiyor; sadece zorunlu oranlar çekiliyor")
        plan["atlanan_tazeleme"] = [lg for _, lg in sorted(optional)]
    else:
        usable = remaining + spent_today - oc["kredi_rezerv"] - oc["min_remaining_credits"]
        daily = max(0.0, usable / days_left)
        left = daily - spent_today - cost * len(mandatory)
        plan["gunluk_pay"] = round(daily, 1)
        for _, lg in sorted(optional):
            if left >= cost:
                plan["tazeleme"].append(lg)
                left -= cost
            else:
                plan["atlanan_tazeleme"].append(lg)
        need = cost * len(mandatory)
        if remaining - need < oc["min_remaining_credits"]:
            warn(f"kredi sınırda: zorunlu oranlar için {need} kredi gerekiyor, {remaining} kalan")
    HEALTH["sayilar"]["kredi_plani"] = plan
    log(f"kredi planı ({slot}): kalan={remaining}, ay sonuna {days_left} gün, günlük pay={plan.get('gunluk_pay')}, "
        f"zorunlu={mandatory}, tazeleme={plan['tazeleme']}, atlanan={plan['atlanan_tazeleme']}")
    return mandatory + plan["tazeleme"]


def leagues_needing_scores(leagues: list[str], cfg: dict) -> list[str]:
    """Bitmiş ama skoru ücretsiz kaynaklardan da bulunamamış tahmini olan ligler (The Odds API yedeği)."""
    if os.environ.get("FORCE_SCORES") == "1":
        return leagues
    oc = cfg["odds"]
    oldest = NOW - timedelta(days=oc["scores_days_from"])
    newest = NOW - timedelta(hours=oc["scores_after_kickoff_hours"] + 3)  # ücretsiz kaynaklara biraz zaman tanı
    results = load_final_scores()
    needed = set()
    for p in load_all_predictions():
        if p["lig"] not in leagues or p["mac_id"] in results:
            continue
        start = parse_time(p["baslama_utc"])
        if oldest < start <= newest:
            needed.add(p["lig"])
        elif oldest - timedelta(days=1) < start <= oldest:
            warn(f"{p['ev_sahibi']} - {p['deplasman']} ({p['baslama_utc']}) skoru "
                 f"{oc['scores_days_from']} günden eski, artık The Odds API'den alınamaz")
    return [lg for lg in leagues if lg in needed]


def fetch_scores(client: OddsClient, leagues: list[str], cfg: dict) -> None:
    params = {"daysFrom": cfg["odds"]["scores_days_from"]}
    for lg in leagues:
        if not client.budget_ok:
            warn(f"kalan kredi {client.remaining} < {client.min_remaining}, sonuç çekme durduruldu")
            return
        try:
            data = client.get(f"/sports/{lg}/scores", lg, **params)
            save_raw(RAW_SCORES, lg, f"/v4/sports/{lg}/scores", params, data)
            log(f"{lg}: {len(data)} maç sonucu kaydedildi (The Odds API)")
        except Exception as e:
            error(f"{lg} sonuç: {e}")


# --------------------------------------------------- ücretsiz skor kaynakları

ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/{slug}/scoreboard"
ESPN_INJURY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/{slug}/injuries"
ESPN_LEAGUES = {"basketball_nba": "nba", "basketball_nbl": "nbl", "basketball_ncaab": "mens-college-basketball",
                "basketball_wncaab": "womens-college-basketball"}
EUROLEAGUE_URL = "https://api-live.euroleague.net/v2/competitions/E/seasons/E{season}/games"
KICKOFF_TOLERANCE = timedelta(minutes=45)
LOOKBACK_DAYS = 7
MIN_SIMILARITY = 0.45


def _fold_team(name: str) -> str:
    s = unicodedata.normalize("NFKD", name.replace("ı", "i").replace("İ", "I")).encode("ascii", "ignore").decode()
    s = SPONSOR_WORDS.sub(" ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
    drop = {"fc", "sk", "kk", "bc", "jk", "club", "basket", "basketball", "basquet", "pallacanestro", "the", "j", "k",
            "istanbul", "belgrade", "athens", "piraeus", "kaunas", "munich", "munchen", "milan", "milano",
            "vitoria", "gasteiz", "villeurbanne", "lyon", "tel", "aviv"}
    return " ".join(w for w in s.split() if w not in drop)


def _team_similarity(a: str, b: str) -> float:
    fa, fb = _fold_team(a), _fold_team(b)
    if fa and fb and (fa in fb or fb in fa):
        return 1.0
    return difflib.SequenceMatcher(None, fa, fb).ratio()


def _espn_finished(slug: str, day: date) -> list[dict] | None:
    for attempt in range(2):
        try:
            params = {"dates": day.strftime("%Y%m%d")}
            if slug in ("mens-college-basketball", "womens-college-basketball"):
                params.update(groups="50", limit="500")  # varsayılan yalnız öne çıkan maçları verir; 50 = Division I
            resp = requests.get(ESPN_URL.format(slug=slug), params=params, timeout=20)
            if resp.status_code != 200:
                log(f"ESPN {slug} {day}: HTTP {resp.status_code} (deneme {attempt + 1})")
                continue
            events = resp.json().get("events") or []
            break
        except (requests.RequestException, ValueError) as e:
            log(f"ESPN {slug} {day}: {type(e).__name__} (deneme {attempt + 1})")
    else:
        return None
    games = []
    for ev in events:
        comp = (ev.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): c for c in comp.get("competitors") or []}
        if not ((ev.get("status") or {}).get("type") or {}).get("completed") or not {"home", "away"} <= teams.keys():
            continue
        try:
            qh = [int(x.get("value") or 0) for x in teams["home"].get("linescores") or []]
            qa = [int(x.get("value") or 0) for x in teams["away"].get("linescores") or []]
            games.append({"id": ev["id"], "start": parse_time(ev["date"]),
                          "home": teams["home"]["team"]["displayName"], "away": teams["away"]["team"]["displayName"],
                          "h": int(teams["home"]["score"]), "a": int(teams["away"]["score"]),
                          "periods": [[x, y] for x, y in zip(qh, qa)]})
        except (KeyError, TypeError, ValueError):
            continue
    return games


def _euroleague_finished(days: set[date]) -> list[dict] | None:
    """EuroLeague resmi API'si: sezonun bütün maçları tek istekte; bitenler ve periyot skorları."""
    season = TODAY.year if TODAY.month >= 7 else TODAY.year - 1
    try:
        resp = requests.get(EUROLEAGUE_URL.format(season=season), params={"limit": 1000}, timeout=30)
        if resp.status_code != 200:
            log(f"EuroLeague API: HTTP {resp.status_code}")
            return None
        data = resp.json().get("data") or []
    except (requests.RequestException, ValueError) as e:
        log(f"EuroLeague API: {type(e).__name__}")
        return None
    games = []
    for g in data:
        if not g.get("played") or not g.get("utcDate"):
            continue
        start = parse_time(g["utcDate"])
        if start.date() not in days and (start - timedelta(hours=8)).date() not in days:
            continue
        try:
            loc, road = g["local"], g["road"]

            def periods(side: dict) -> list[int]:
                p = side.get("partials") or {}
                out = [p.get(f"partials{i}") for i in range(1, 5)]
                out += [v for _, v in sorted((p.get("extraPeriods") or {}).items(), key=lambda kv: int(kv[0]))]
                return [int(x or 0) for x in out]

            games.append({"id": g.get("identifier") or g.get("id"), "start": start,
                          "home": loc["club"].get("editorialName") or loc["club"]["name"],
                          "away": road["club"].get("editorialName") or road["club"]["name"],
                          "h": int(loc["score"]), "a": int(road["score"]),
                          "periods": [[x, y] for x, y in zip(periods(loc), periods(road))]})
        except (KeyError, TypeError, ValueError):
            continue
    return games


def fetch_free_scores(leagues: list[str], cfg: dict) -> None:
    """Skoru beklenen maçları ESPN (NBA) ve EuroLeague API'sinden bulur; The Odds API /scores biçiminde yazar.
    Eşleştirme oran arşivimizdeki maçlar üzerinden: başlama saati + takım adı benzerliği."""
    oc = cfg["odds"]
    oldest = NOW - timedelta(days=LOOKBACK_DAYS)
    newest = NOW - timedelta(hours=oc["scores_after_kickoff_hours"])
    known = load_final_scores()
    found = 0
    for lg in leagues:
        if lg not in ESPN_LEAGUES and lg != "basketball_euroleague":
            continue
        events: dict[str, dict] = {}
        # Günün önceki (sabah) görüntüsü akşam çalışmasında _onceki'ye taşınır; o maçlar da aranmalı.
        files = []
        for base in (DATA / "raw" / "_onceki" / "odds", RAW_ODDS):
            if not base.exists():
                continue
            for folder in sorted(p for p in base.glob("*") if p.is_dir()):
                if folder.name >= (TODAY - timedelta(days=LOOKBACK_DAYS + 4)).isoformat():
                    files += sorted(folder.glob(f"{lg}.json")) + sorted(folder.glob(f"{lg}@*.json"))
        for f in files:
            for ev in (read_json(f, {}) or {}).get("response") or []:
                if oldest < parse_time(ev["commence_time"]) <= newest:
                    events[ev["id"]] = ev
        pending = [ev for ev in events.values() if ev["id"] not in known]
        if not pending:
            continue
        days = sorted({(parse_time(ev["commence_time"]) - delta).date()
                       for ev in pending for delta in (timedelta(0), timedelta(hours=8))})
        games, unreachable = [], 0
        if lg == "basketball_euroleague":
            got = _euroleague_finished(set(days))
            if got is None:
                unreachable = 1
            else:
                games = got
            source = "euroleague"
        else:
            for d in days:
                got = _espn_finished(ESPN_LEAGUES[lg], d)
                if got is None:
                    unreachable += 1
                else:
                    games += got
            source = "espn"
        records = []
        for ev in pending:
            start = parse_time(ev["commence_time"])
            best, best_sim = None, 0.0
            for g in games:
                if abs(g["start"] - start) > KICKOFF_TOLERANCE:
                    continue
                sim = (_team_similarity(ev["home_team"], g["home"]) + _team_similarity(ev["away_team"], g["away"])) / 2
                if sim > best_sim:
                    best, best_sim = g, sim
            # Üniversite ligi: aynı saatte çok maç ve benzer adlar (Tennessee / Tennessee St) → daha sıkı eşik.
            if best is None or best_sim < (0.6 if lg in ("basketball_ncaab", "basketball_wncaab") else MIN_SIMILARITY):
                continue
            records.append({
                "id": ev["id"], "sport_key": lg, "commence_time": ev["commence_time"], "completed": True,
                "home_team": ev["home_team"], "away_team": ev["away_team"],
                "scores": [{"name": ev["home_team"], "score": str(best["h"])},
                           {"name": ev["away_team"], "score": str(best["a"])}],
                "periyotlar": best["periods"],
                "kaynak": source, "kaynak_id": best["id"], "kaynak_mac": f"{best['home']} - {best['away']}",
                "benzerlik": round(best_sim, 2),
            })
        if records:
            old = (read_json(RAW_SCORES_FREE / TODAY_STR / f"{lg}.json", {}) or {}).get("response") or []
            merged = {r["id"]: r for r in old + records}
            save_raw(RAW_SCORES_FREE, lg, f"{source}/scoreboard", {"dates": [d.isoformat() for d in days]},
                     list(merged.values()))
        found += len(records)
        log(f"{lg}: {source} {len(records)}/{len(pending)} maç sonucu buldu"
            + (f", {unreachable} sorgu cevapsız" if unreachable else ""))
        if unreachable:
            warn(f"{source} {lg} için {unreachable} sorgu cevap vermedi; eksikler The Odds API'den çekilecek")
    HEALTH["sayilar"]["ucretsiz_sonuc"] = found


ESPN_LEADERS_URL = ("https://sports.core.api.espn.com/v2/sports/basketball/leagues/{slug}/seasons/{season}/types/2/"
                    "teams/{team}/leaders")
STAR_TOP_N = 2        # takımın maç başı sayıda ilk 2 oyuncusu "yıldız" sayılır
STAR_MIN_PPG = 15.0   # ... ve maç başı en az 15 sayı ortalaması varsa
INJURY_STATUS = {"out": "oynamayacak", "doubtful": "şüpheli", "questionable": "belirsiz"}


def _espn_athlete_id(entry: dict) -> str | None:
    for link in (entry.get("athlete") or {}).get("links") or []:
        m = re.search(r"/id/(\d+)", link.get("href") or "")
        if m:
            return m.group(1)
    return None


def team_scorers(slug: str, team_id: str) -> dict[str, float]:
    """Takımın maç başı sayı liderleri: ESPN oyuncu kimliği -> sayı ortalaması (ücretsiz ESPN istatistik servisi)."""
    season = NOW.year + 1 if NOW.month >= 8 else NOW.year
    resp = requests.get(ESPN_LEADERS_URL.format(slug=slug, season=season, team=team_id), timeout=20)
    if resp.status_code != 200:
        return {}
    out = {}
    for cat in resp.json().get("categories") or []:
        if cat.get("name") != "pointsPerGame":
            continue
        for ld in cat.get("leaders") or []:
            m = re.search(r"/athletes/(\d+)", (ld.get("athlete") or {}).get("$ref") or "")
            if m:
                out[m.group(1)] = round(float(ld.get("value") or 0), 1)
    return out


def fetch_injuries(leagues: list[str]) -> None:
    """NBA sakatlık listesi (ESPN, ücretsiz). Oynamayacak, şüpheli ve belirsiz (questionable) oyuncular kaydedilir;
    uygulamada yalnız oynamayacak/şüpheli görünür. Her oyuncu için takımın sayı liderlerinden biri mi ("yildiz")
    işaretlenir: seçim kuralı (secim.py) yıldızı eksik favoriyi güçlü tahminden çıkarır. Sayı liderleri günde bir
    kez çekilir (aynı günün önceki dosyasından okunur)."""
    for lg in leagues:
        slug = ESPN_LEAGUES.get(lg)
        if lg != "basketball_nba" or not slug:
            continue
        try:
            resp = requests.get(ESPN_INJURY_URL.format(slug=slug), timeout=20)
            if resp.status_code != 200:
                warn(f"ESPN sakatlık {lg}: HTTP {resp.status_code}")
                continue
            prev = read_json(RAW_INJURIES / TODAY_STR / f"{lg}.json") or {}
            scorers: dict[str, dict] = dict(prev.get("sayi_liderleri") or {})
            teams = {}
            for t in resp.json().get("injuries") or []:
                team, tid = t.get("displayName"), str(t.get("id") or "")
                if tid and tid not in scorers:
                    try:
                        scorers[tid] = team_scorers(slug, tid)
                    except (requests.RequestException, ValueError):
                        scorers[tid] = {}
                ppg = scorers.get(tid) or {}
                stars = {a for a, v in sorted(ppg.items(), key=lambda x: -x[1])[:STAR_TOP_N] if v >= STAR_MIN_PPG}
                out = []
                for i in t.get("injuries") or []:
                    status = (i.get("status") or "").strip().lower()
                    name = ((i.get("athlete") or {}).get("displayName") or "").strip()
                    if name and status in INJURY_STATUS:
                        aid = _espn_athlete_id(i)
                        out.append({"oyuncu": name, "durum": INJURY_STATUS[status], "yildiz": aid in stars,
                                    "sayi_ort": ppg.get(aid)})
                teams[team] = out
            save_raw(RAW_INJURIES, lg, f"espn/{slug}/injuries", {}, teams, extra={"sayi_liderleri": scorers})
            log(f"{lg}: {sum(len(v) for v in teams.values())} oyuncu sakatlık listesinde ({len(teams)} takım), "
                f"{sum(p['yildiz'] for v in teams.values() for p in v)} yıldız")
        except (requests.RequestException, ValueError) as e:
            warn(f"ESPN sakatlık {lg}: {type(e).__name__}")


@functools.lru_cache(maxsize=None)
def current_injuries(league: str) -> dict[str, list]:
    raw = read_json(RAW_INJURIES / TODAY_STR / f"{league}.json")
    if not raw:
        return {}
    fetched = parse_time(raw["fetched_at_utc"])
    if NOW - fetched > timedelta(hours=20):
        return {}
    return raw.get("response") or {}


# ---------------------------------------------------------- olasılık hesabı

def latest_odds_events(leagues: list[str], max_age_days: int) -> list[dict]:
    events = []
    for lg in leagues:
        latest = latest_odds_file(lg)
        if latest and (TODAY - latest[0]).days <= max_age_days:
            for ev in latest[1].get("response") or []:
                ev = dict(ev)
                ev["_league"] = lg
                ev["_fetched"] = latest[1].get("fetched_at_utc")
                events.append(ev)
    return events


def bookmaker_probs(bm: dict, home: str, away: str, pc: dict) -> dict | None:
    market = next((m for m in bm.get("markets", []) if m.get("key") == "h2h"), None)
    if not market:
        return None
    prices = {}
    for o in market.get("outcomes", []):
        name, price = o.get("name"), o.get("price")
        key = "1" if name == home else "2" if name == away else None
        if key is None or not isinstance(price, (int, float)) or price <= 1.0:
            return None
        prices[key] = price
    if set(prices) != set(OUTCOMES):
        return None
    raw = {k: 1.0 / v for k, v in prices.items()}
    overround = sum(raw.values())
    if not (pc["min_overround"] <= overround <= pc["max_overround"]):
        return None
    return {k: v / overround for k, v in raw.items()}


def _half(x: float) -> float:
    return round(x * 2) / 2


def expected_points(ev: dict, pc: dict) -> dict | None:
    """Beklenen toplam sayı ve fark: şirketlerin ana çizgilerinin medyanı. Tahmin değil, bilgi.
    toplam: şirketlerin toplam sayı çizgisi; fark: ev sahibinin beklenen sayı farkı (artı = ev sahibi önde)."""
    home = ev["home_team"]
    totals, margins = [], []
    for bm in ev.get("bookmakers", []):
        for m in bm.get("markets", []):
            if m.get("key") == "totals":
                pts = {o.get("point") for o in m.get("outcomes", []) if isinstance(o.get("point"), (int, float))}
                if len(pts) == 1:
                    totals.append(pts.pop())
            elif m.get("key") == "spreads":
                for o in m.get("outcomes", []):
                    if o.get("name") == home and isinstance(o.get("point"), (int, float)):
                        margins.append(-o["point"])
    need = pc.get("min_sayi_kaynak", 2)
    out = {}
    if len(totals) >= need:
        out["toplam"] = _half(statistics.median(totals))
        out["toplam_kaynak"] = len(totals)
    if len(margins) >= need:
        out["fark"] = _half(statistics.median(margins))
        out["fark_kaynak"] = len(margins)
    if "toplam" in out and "fark" in out:
        out["ev_sayi"] = round((out["toplam"] + out["fark"]) / 2)
        out["dep_sayi"] = round((out["toplam"] - out["fark"]) / 2)
    return out or None


def compute_event(ev: dict, pc: dict) -> dict:
    home, away = ev["home_team"], ev["away_team"]
    valid = [p for bm in ev.get("bookmakers", []) if (p := bookmaker_probs(bm, home, away, pc))]
    base = {
        "mac_id": ev["id"],
        "lig": ev["_league"],
        "ev_sahibi": home,
        "deplasman": away,
        "baslama_utc": ev["commence_time"],
        "gecerli_kaynak_sayisi": len(valid),
    }
    if len(valid) < pc["min_bookmakers"]:
        return {**base, "durum": "yetersiz_veri"}
    probs = {k: round(sum(p[k] for p in valid) / len(valid), 4) for k in OUTCOMES}
    pick = "1" if probs["1"] >= probs["2"] else "2"
    return {
        **base,
        "durum": "ok",
        "olasiliklar": probs,
        "tahmin": pick,
        "guven": round(abs(probs["1"] - probs["2"]), 4),
        "kaynak_sapma": round(statistics.pstdev(p[pick] for p in valid), 4),
        "sayi": expected_points(ev, pc),
    }


# --------------------------------------------------------------- AI analizi

def _pct(x: float) -> str:
    return f"%{x * 100:.0f}"


def favourite_label(m: dict) -> str:
    g = m["guven"]
    side = "ev sahibi" if m["tahmin"] == "1" else "deplasman"
    if g >= HIGH_CONFIDENCE:
        return f"{side} net favori"
    if g >= MEDIUM_CONFIDENCE:
        return f"{side} favori"
    return f"dengeli maç, {side} çok hafif önde"


def league_avg_total(history: list[dict], league: str, exclude: str = "") -> tuple[float, int] | None:
    vals = [h["sayi"]["toplam"] for h in history
            if h.get("lig") == league and h.get("mac_id") != exclude and (h.get("sayi") or {}).get("toplam")]
    if len(vals) < CONTEXT_MIN_LEAGUE_SAMPLES:
        return None
    return statistics.fmean(vals), len(vals)


def ai_context(m: dict, history: list[dict], record: dict | None) -> list[str]:
    """Yapay zekaya verilecek, sadece kendi verimizden ve ESPN sakatlık listesinden hesaplanmış bağlam cümleleri."""
    facts: list[str] = form_facts(m, current_forms())
    league = LEAGUE_NAMES.get(m["lig"], m["lig"])
    s = m.get("sayi") or {}
    avg = league_avg_total(history, m["lig"], m["mac_id"])
    if avg and s.get("toplam"):
        diff = s["toplam"] - avg[0]
        tempo = "lig ortalamasının belirgin üstünde" if diff >= 6 else "lig ortalamasının belirgin altında" \
            if diff <= -6 else "lig ortalamasına yakın"
        facts.append(f"Beklenen toplam sayı {s['toplam']:.0f}; {league} için arşivimizdeki {avg[1]} maçın ortalaması "
                     f"{avg[0]:.0f}, yani {tempo}.")
    for team, key in ((m["ev_sahibi"], "ev"), (m["deplasman"], "dep")):
        inj = current_injuries(m["lig"]).get(team, [])
        out = [x for x in inj if x["durum"] == "oynamayacak"]
        if out:
            names = ", ".join(x["oyuncu"] + (f" (takımın sayı liderlerinden, maç başı {x['sayi_ort']:.1f} sayı)"
                                             if x.get("yildiz") and x.get("sayi_ort") else "") for x in out[:4])
            facts.append(f"{display_name(team)} için sakatlık listesinde oynamayacak görünen oyuncular: {names}.")
        unsure = [x for x in inj if x["durum"] in ("şüpheli", "belirsiz") and x.get("yildiz")]
        if unsure:
            names = ", ".join(x["oyuncu"] for x in unsure)
            facts.append(f"{display_name(team)} için sakatlık listesinde takımın sayı liderlerinden {names} şüpheli; "
                         "oynayıp oynamayacağı maç saatine yakın netleşecek.")
    spread = m.get("kaynak_sapma")
    if spread is not None and m.get("gecerli_kaynak_sayisi", 0) >= 5:
        if spread <= SPREAD_LOW:
            facts.append(f"{m['gecerli_kaynak_sayisi']} veri kaynağı favori konusunda alışılmadık ölçüde hemfikir.")
        elif spread >= SPREAD_HIGH:
            facts.append(f"{m['gecerli_kaynak_sayisi']} veri kaynağı arasında belirgin görüş farkı var.")
    if record:
        bucket = bucket_of(m["guven"])
        stats = (record.get("lig_guven_bazinda", {}).get(m["lig"], {}) or {}).get(bucket)
        scope = f"{league} maçlarında bu güven seviyesindeki"
        if not stats or stats.get("toplam_tahmin", 0) < CONTEXT_MIN_RECORD_SAMPLES:
            stats = record.get("guven_araligi_bazinda", {}).get(bucket)
            scope = "Bu güven seviyesindeki"
        if stats and stats.get("toplam_tahmin", 0) >= CONTEXT_MIN_RECORD_SAMPLES and stats.get("isabet_orani") is not None:
            facts.append(f"{scope} geçmiş tahminlerimiz {stats['toplam_tahmin']} maçta {_pct(stats['isabet_orani'])} "
                         f"isabet etti (olasılıklara göre beklenen {_pct(stats['beklenen_isabet'])}).")
    return facts


# Yorum yalnız verilen olgulara dayanmalı: konu geçiyorsa olgularda karşılığı (iğnelerden biri) bulunmalı.
# İğnesi boş konular (puan durumu, play-off, geçmiş sezon) hiç verilmediği için her zaman uydurma sayılır.
CLAIM_TOPICS = (
    (re.compile(r"sakat|eksik|forma giyem|oynamayacak|oynayamayacak|kadro|şüpheli", re.I), ("sakatlık listesinde",)),
    (re.compile(r"dinlen|yorgun|üst üste|arka arkaya|back-to-back", re.I), ("dinlen", "arka arkaya", "üst üste")),
    (re.compile(r"puan durum|sıralama|play-?off|play-?in|konferans|zirve|şampiyon|geçen sezon|kupa", re.I), ()),
    (re.compile(r"\blider", re.I), ("sayı liderlerinden",)),
    (re.compile(r"galibiyet serisi|mağlubiyet serisi|üst üste (?:galibiyet|mağlubiyet|kazan|kaybet)", re.I), ("maçında",)),
)
INJURY_WORDS = re.compile(r"sakat|eksik|forma giyem|oynayam|oynamayacak|şüpheli", re.I)
NAME_TOKEN = re.compile(r"\b[A-ZÇĞİÖŞÜÁÉÍÓÚÑÃÕÂÊÔÄËÏČĆŠŽ][\wçğıöşüáéíóúñãõâêôäëïüčćšž\-]+")
NAME_STOP = {"ancak", "bu", "ayrıca", "öte", "ev", "deplasman", "maç", "maçta", "her", "iki", "üstelik", "bununla",
             "dolayısıyla", "yine", "buna", "özellikle", "rakip", "favori", "toplam", "kadroda", "kadrosunda",
             "olasılık", "sonuç", "üç", "eksik", "eksikler", "önemli", "nba", "euroleague", "son", "sakatlık", "bu nedenle"}


def _fold_tr(x: str) -> str:
    return x.replace("İ", "i").replace("I", "ı").lower()


def unsupported_claim(text: str, facts_text: str) -> str | None:
    """Yorumda olgularda bulunmayan bir konu ya da isim varsa onu döndürür (yeniden yazdırılır)."""
    for pattern, needles in CLAIM_TOPICS:
        hit = pattern.search(text)
        if hit and not any(n in facts_text for n in needles):
            return hit.group(0)
    ft = _fold_tr(facts_text)
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if not INJURY_WORDS.search(sentence):
            continue
        for tok in NAME_TOKEN.findall(sentence):
            base = _fold_tr(re.split(r"['’]", tok)[0])
            if len(base) < 3 or base in NAME_STOP:
                continue
            if base not in ft:
                return tok
    return None


def ai_prompt(m: dict, facts: list[str]) -> str:
    p = m["olasiliklar"]
    home, away = display_name(m["ev_sahibi"]), display_name(m["deplasman"])
    lines = [
        f"Maç: {home} (ev sahibi) - {away} (deplasman)",
        f"Organizasyon: {LEAGUE_NAMES.get(m['lig'], m['lig'])}",
        f"Kazanma olasılıkları (uzatma dahil): {home} {_pct(p['1'])}, {away} {_pct(p['2'])}",
        f"Genel tablo: {favourite_label(m)}",
    ]
    # Sürpriz seviyesi hazır verilir: ucuz model geride olanın olasılığını kendisi hesaplayıp yanlış yorumlayabiliyor.
    under, up = (away, p["2"]) if p["1"] >= p["2"] else (home, p["1"])
    level = ("düşük" if up < 0.20 else "orta" if up < 0.35
             else "yüksek; maç dengeli, kimin kazanacağı açık değil")
    lines.append(f"Sürpriz ihtimali ({under} kazanır): {_pct(up)}, {level}")
    s = m.get("sayi") or {}
    if s.get("toplam"):
        lines.append(f"Beklenen toplam sayı: yaklaşık {s['toplam']:.0f}")
    if s.get("fark") is not None:
        lead = home if s["fark"] > 0 else away
        lines.append(f"Beklenen sayı farkı: {lead} lehine yaklaşık {abs(s['fark']):.0f} sayı")
    if facts:
        lines.append("Bağlam (kendi verilerimizden):")
        lines += [f"- {f}" for f in facts]
    return "\n".join(lines) + (
        "\n\nSen deneyimli bir basketbol veri analistisin. Bu maç için uygulama kullanıcısına Türkçe, 3-4 cümlelik "
        "(toplam en fazla 70 kelime), akıcı ve içgörü veren bir değerlendirme yaz. Aynı bilgiyi tekrar etme.\n"
        "Nasıl yazmalısın:\n"
        "- İlk cümlede maçın genel resmini net söyle (kim önde, ne kadar belirgin).\n"
        "- Kazanma olasılığını, beklenen toplam sayıyı ve beklenen farkı birlikte yorumlayıp maçın nasıl bir senaryoya "
        "işaret ettiğini anlat (ör. tempolu ve sayı bol bir maç, favorinin rahat galibiyeti, son çeyreğe kadar yakın bir maç).\n"
        + ("- Verilen bağlam bilgilerinden en az birini kullan (sakatlık, dinlenme, form ya da ortalamayla kıyas).\n"
           if facts else "")
        + "- Son cümlede sürpriz ihtimalini yukarıdaki 'Sürpriz ihtimali' satırındaki seviyeye uygun değerlendir; seviyeyi değiştirme, abartma.\n"
        "- Kullanıcı sayıları ekranda zaten görüyor: en fazla 3-4 sayı kullan; yüzdeleri tam sayıya yuvarlayıp %64 biçiminde yaz.\n"
        "Kurallar:\n"
        "- Sadece yukarıdaki bilgileri kullan. Verilmeyen sakatlık, kadro, oyuncu istatistiği, puan durumu, geçmiş "
        "karşılaşma, taraftar gibi hiçbir bilgiyi uydurma veya varsayma; sadece listede adı geçen oyunculardan bahset.\n"
        "- 'Güçlü kadro', 'tecrübe', 'motivasyon', 'ev sahibi avantajı', 'oyun tarzı', 'yıldız oyuncu' gibi genel kanılar "
        "yazma; sadece olasılıkları ve verilen bağlamı yorumla.\n"
        "- Kesinlik ya da kazanç vaadi verme; 'kesin', 'garanti' gibi ifadeler kullanma.\n"
        "- Bahis dili kullanma; 'kupon', 'banko', 'iddaa', 'bahis', 'oran', 'handikap', 'tüyo' kelimelerini ve türevlerini "
        "asla kullanma ('oran' yerine 'olasılık' de). Toplam sayıyı 'alt/üst' diye değil 'toplam sayı' diye anlat.\n"
        "- Sadece değerlendirme metnini yaz; başlık, madde işareti veya emoji ekleme."
    )


AI_MAX_ATTEMPTS = 3
_AI_CAP_WARNED = False


def ai_budget_ok(cfg: dict) -> bool:
    global _AI_CAP_WARNED
    cap = cfg["openrouter"].get("calisma_tavani_usd")
    if cap is None or HEALTH["sayilar"].get("ai_maliyet_usd", 0) < cap:
        return True
    if not _AI_CAP_WARNED:
        warn(f"AI harcama tavanı aşıldı (${cap}); bu çalışmada başka AI isteği atılmıyor")
        _AI_CAP_WARNED = True
    return False


def _openrouter(messages: list[dict], cfg: dict, model: str, temperature: float) -> tuple[str, str | None] | None:
    oc = cfg["openrouter"]
    resp = requests.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
        json={"model": model, "messages": messages, "max_tokens": oc["max_tokens"], "temperature": temperature,
              "reasoning": oc.get("reasoning", {"enabled": False}), "usage": {"include": True}},
        timeout=oc["timeout_seconds"],
    )
    if resp.status_code != 200:
        log(f"HATA OpenRouter HTTP {resp.status_code}: {redact(resp.text[:200])}")
        return None
    body = resp.json()
    text = (body["choices"][0]["message"]["content"] or "").strip()
    cost = float((body.get("usage") or {}).get("cost") or 0)
    HEALTH["sayilar"]["ai_maliyet_usd"] = round(HEALTH["sayilar"].get("ai_maliyet_usd", 0) + cost, 5)
    return text, body["choices"][0].get("finish_reason")


def ai_analysis(m: dict, cfg: dict, history: list[dict] | None = None, record: dict | None = None) -> str | None:
    if not OPENROUTER_API_KEY:
        log("OPENROUTER_API_KEY yok, AI metni boş bırakılıyor")
        return None
    if not ai_budget_ok(cfg):
        return None
    oc = cfg["openrouter"]
    prompt = ai_prompt(m, ai_context(m, history or [], record))
    facts_text = prompt.split("\n\nSen deneyimli")[0]  # talimatlar hariç: maç bilgisi + olgular
    messages = [{"role": "user", "content": prompt}]
    for attempt in range(3):
        try:
            got = _openrouter(messages, cfg, oc["model"], oc["temperature"])
        except Exception as e:
            log(f"HATA OpenRouter: {type(e).__name__}: {redact(str(e))}")
            continue
        if got is None:
            continue
        text, finish = got
        normalized = text.replace("İ", "i").replace("I", "ı")
        normalized = re.sub(r"isabet oran", lambda x: "x" * len(x.group(0)), normalized, flags=re.IGNORECASE)
        banned = BANNED_WORDS.search(normalized) or BANNED_FOREIGN.search(normalized)
        truncated = finish not in (None, "stop") or not text.rstrip().endswith((".", "!", "?", "…"))
        invented = unsupported_claim(text, facts_text) if text and not banned and not truncated else None
        if text and not banned and not truncated and not invented:
            # Ucuz model (Gemini Flash Lite) olasılığı/sayıyı kendisi uydurabiliyor: metindeki her sayı olgularda geçmeli.
            extra = sorted(_numbers(text) - _numbers(facts_text), key=int)
            if extra:
                invented = ", ".join(extra)
        if invented:
            log(f"{m['mac_id']}: AI metni verilmeyen bilgi içeriyor ('{invented}'), deneme {attempt + 1}")
            messages = messages[:1] + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": (
                    f"Yanıtında verilmeyen bir bilgi var ('{invented}'). Sadece yukarıdaki bilgileri kullanarak "
                    "aynı değerlendirmeyi yeniden yaz. Sadece yeni metni yaz.")},
            ]
            continue
        if not text or banned or truncated:
            reason = f"yasak kelime '{banned.group(0)}'" if banned else ("boş yanıt" if not text else "yarım yanıt")
            log(f"{m['mac_id']}: AI metni kurallara uymadı: {reason} (deneme {attempt + 1})")
            if banned:
                messages = messages[:1] + [
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": (
                        f"Yanıtında yasaklı '{banned.group(0)}' ifadesi geçiyor. Aynı değerlendirmeyi bu kelimeyi ve "
                        "türevlerini hiç kullanmadan yeniden yaz; yerine 'olasılık' ya da 'ihtimal' de. Sadece yeni metni yaz."
                    )},
                ]
            continue
        return text
    return None


TRANSLATION_LANGS = {"en": "English", "es": "Spanish", "de": "German", "fr": "French", "it": "Italian",
                     "pt": "Brazilian Portuguese"}


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text))


def translate_ai(text: str, lang: str, cfg: dict, mac_id: str = "") -> str | None:
    oc = cfg["openrouter"]
    name = TRANSLATION_LANGS[lang]
    pct = "64 %" if lang == "fr" else "64%"
    prompt = (
        f"Translate the following basketball game assessment from Turkish into natural {name} for app users.\n"
        f"- Keep every number exactly as it is; write percentages like {pct}.\n"
        "- Keep team and player names unchanged.\n"
        "- Describe total points as 'total points'; never use 'over/under', 'spread', 'line' or 'handicap'.\n"
        "- Never use betting words (bet, odds, tips, picks, bookmaker, moneyline or their equivalents); "
        "say 'probability' instead.\n"
        "- Output only the translated text, no title, quotes or notes.\n\n"
        f"{text}"
    )
    for attempt in range(2):
        if not ai_budget_ok(cfg):
            return None
        try:
            got = _openrouter([{"role": "user", "content": prompt}], cfg, oc.get("ceviri_model") or oc["model"], 0.2)
        except Exception as e:
            log(f"HATA çeviri: {type(e).__name__}: {redact(str(e))}")
            continue
        if got is None:
            continue
        out, finish = got
        banned = BANNED_FOREIGN.search(out)
        complete = finish in (None, "stop") and out.endswith((".", "!", "?", "…"))
        if out and not banned and complete and _numbers(out) == _numbers(text):
            return out
        why = f"yasak kelime '{banned.group(0)}'" if banned else ("yarım" if not complete else "sayılar değişti")
        log(f"{mac_id}: AI çevirisi {lang} kurallara uymadı: {why} (deneme {attempt + 1})")
    return None


def fill_ai_translations(cfg: dict) -> None:
    langs = [l for l in cfg["openrouter"].get("ceviri_dilleri", []) if l in TRANSLATION_LANGS]
    if not langs or not OPENROUTER_API_KEY:
        return
    done = failed = 0
    for path in sorted(PREDICTIONS.glob("*.json")):
        preds = read_json(path, [])
        changed = False
        for p in preds:
            if not p.get("ai_metin") or parse_time(p["baslama_utc"]) <= NOW:
                continue
            have = p.setdefault("ai_metinler", {})
            tries = p.setdefault("ceviri_deneme", {})
            for lang in langs:
                if have.get(lang) or tries.get(lang, 0) >= AI_MAX_ATTEMPTS:
                    continue
                if not ai_budget_ok(cfg):
                    break
                out = translate_ai(p["ai_metin"], lang, cfg, p["mac_id"])
                changed = True
                if out:
                    have[lang] = out
                    done += 1
                else:
                    tries[lang] = tries.get(lang, 0) + 1
                    failed += 1
        if changed:
            write_json(path, preds)
    log(f"{done} AI çevirisi eklendi ({', '.join(langs)})")
    if failed:
        warn(f"{failed} AI çevirisi yapılamadı")


def ai_comment_on(lig: str, cfg: dict) -> bool:
    """Maç yorumu yazılan ligler (maliyet: Kaan'ın hedefi ayda ~1 $). Yeni ligler (config ai_yorum=false) yorumsuz."""
    return cfg["lig_ayarlari"].get(lig, {}).get("ai_yorum", True)


def fill_missing_ai(cfg: dict) -> None:
    if not OPENROUTER_API_KEY:  # anahtarsız çalışma deneme hakkını harcamasın
        log("OPENROUTER_API_KEY yok, eksik AI yorumları sonraki çalışmaya kaldı")
        return
    history = load_all_predictions()
    record = read_json(PUBLIC_RECORD)
    filled = failed = 0
    for path in sorted(PREDICTIONS.glob("*.json")):
        preds = read_json(path, [])
        changed = False
        for p in preds:
            if (p.get("ai_metin") or parse_time(p["baslama_utc"]) <= NOW or p.get("ai_deneme", 0) >= AI_MAX_ATTEMPTS
                    or not ai_comment_on(p["lig"], cfg)):
                continue
            if not ai_budget_ok(cfg):
                break
            p["ai_deneme"] = p.get("ai_deneme", 0) + 1
            changed = True
            try:
                text = ai_analysis(p, cfg, history, record)
            except Exception as e:
                log(f"AI hatası {p['mac_id']}: {redact(str(e))}")
                text = None
            if not text:
                failed += 1
                continue
            p["ai_metin"] = text
            p["ai_model"] = cfg["openrouter"]["model"]
            filled += 1
        if changed:
            write_json(path, preds)
    log(f"{filled} tahminin eksik AI metni tamamlandı")
    if failed:
        warn(f"{failed} tahminin eksik AI metni tamamlanamadı")


# --------------------------------------------------------------- tahminler

def load_all_predictions() -> list[dict]:
    preds = []
    for f in sorted(PREDICTIONS.glob("*.json")):
        preds.extend(read_json(f, []))
    return preds


def window_end(computed: list[dict], cfg: dict) -> datetime:
    """Yayın penceresinin sonu; o aralıkta az maç varsa (All-Star arası, milli ara) uzar."""
    pc = cfg["prediction"]
    base = NOW + timedelta(hours=pc["window_hours"])
    cap = NOW + timedelta(days=pc.get("bos_donem_max_gun", 7))
    need = pc.get("bos_donem_min_mac", 5)
    starts = sorted(t for t in (parse_time(m["baslama_utc"]) for m in computed) if NOW < t <= cap)
    if not starts or sum(1 for t in starts if t <= base) >= need:
        return base
    kth = starts[min(need, len(starts)) - 1]
    return max(base, min(cap, kth + timedelta(hours=24)))


SLOT_LOCK_TIME = {"sabah": (8, 15), "aksam": (18, 45)}  # asıl çalışmaların yaklaşık tahmin kaydı saati (UTC)


def next_lock_run(la: dict, after: datetime) -> datetime:
    """Ligin kilit slotunun `after` sonrasındaki ilk çalışma saati."""
    hour, minute = SLOT_LOCK_TIME.get(la.get("kilit_slotu"), (18, 45))
    t = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return t if t > after else t + timedelta(days=1)


def starts_before_lock(start: datetime, la: dict) -> bool:
    """Maç, ligin bir sonraki kilit çalışmasından önce (ya da hemen ardından) başlıyor mu? Örn. NBA hafta sonu
    öğle maçları akşam kilidinden önce başlar; bunlar sabah çalışmasında kilitlenir."""
    return start <= next_lock_run(la, NOW) + timedelta(minutes=30)


def lock_due(m: dict, cfg: dict, slot: str) -> bool:
    """Bu maçın tahmini bu çalışmada kilitlenir mi? Ligin kilit slotunda ve kilit penceresi içindeyse.
    Ligin bir sonraki kilit çalışmasından önce başlayan maç, oranı çekilen bu çalışmada kilitlenir.
    Kilit slotu kaçırıldıysa (çalışma atlandı) maça 3 saatten az kalınca hangi slot olursa olsun kilitlenir."""
    la = cfg["lig_ayarlari"].get(m["lig"], {})
    start = parse_time(m["baslama_utc"])
    if not NOW < start:
        return False
    if slot == la.get("kilit_slotu") and start <= NOW + timedelta(hours=la.get("kilit_penceresi_saat", 16)):
        return True
    if slot in SLOT_LOCK_TIME and starts_before_lock(start, la):
        return True
    return start <= NOW + timedelta(hours=3)


def lock_time_text(m: dict, cfg: dict) -> str | None:
    """Kilit bekleyen maç için tahminin yayınlanacağı yaklaşık saat (UTC ISO): maçtan en az 30 dk önceki, kilit
    penceresine giren son kilit slotu; o yoksa (maç kilit saatinden önce başlıyorsa) maçtan önceki son asıl çalışma."""
    la = cfg["lig_ayarlari"].get(m["lig"], {})
    start = parse_time(m["baslama_utc"])
    latest_ok = start - timedelta(minutes=30)
    window = start - timedelta(hours=la.get("kilit_penceresi_saat", 16))
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    def slot_times(names):
        return sorted(day + timedelta(days=d, hours=SLOT_LOCK_TIME[n][0], minutes=SLOT_LOCK_TIME[n][1])
                      for d in (-1, 0) for n in names)
    own = [t for t in slot_times([la.get("kilit_slotu", "aksam")]) if window <= t <= latest_ok]
    if own:
        t = own[-1]
    else:
        any_slot = [t for t in slot_times(SLOT_LOCK_TIME) if t <= latest_ok]
        t = any_slot[-1] if any_slot else NOW
    return iso(max(t, NOW))


def save_new_predictions(computed: list[dict], cfg: dict, slot: str) -> None:
    history = load_all_predictions()
    existing_ids = {p["mac_id"] for p in history}
    record = read_json(PUBLIC_RECORD)
    path = PREDICTIONS / f"{TODAY_STR}.json"
    todays = read_json(path, [])
    added = no_ai = 0
    for m in computed:
        if m["durum"] != "ok" or m["mac_id"] in existing_ids or not lock_due(m, cfg, slot):
            continue
        try:
            text = ai_analysis(m, cfg, history, record) if ai_comment_on(m["lig"], cfg) else None
        except Exception as e:
            log(f"AI hatası {m['mac_id']}: {redact(str(e))}")
            text = None
        rest = rest_info(m)
        todays.append({
            "mac_id": m["mac_id"],
            "lig": m["lig"],
            "ev_sahibi": m["ev_sahibi"],
            "deplasman": m["deplasman"],
            "baslama_utc": m["baslama_utc"],
            "olasiliklar": m["olasiliklar"],
            "tahmin": m["tahmin"],
            "guven": m["guven"],
            "gecerli_kaynak_sayisi": m["gecerli_kaynak_sayisi"],
            "kaynak_sapma": m.get("kaynak_sapma"),
            "sayi": m.get("sayi"),
            "dinlenme": rest,
            "ai_metin": text,
            "ai_model": cfg["openrouter"]["model"] if text else None,
            "kayit_utc": iso(datetime.now(timezone.utc)),
            "kilit_slotu": slot,
        })
        existing_ids.add(m["mac_id"])
        added += 1
        no_ai += text is None and ai_comment_on(m["lig"], cfg)
        write_json(path, todays)
    log(f"{added} yeni tahmin kilitlendi ({slot})")
    HEALTH["sayilar"]["yeni_tahmin"] = added
    if no_ai:
        warn(f"{no_ai} tahmin AI metni olmadan kaydedildi")


# ---------------------------------------------------------- sonuç eşleştirme

def load_finished_matches() -> dict[str, dict]:
    """Arşivdeki bütün biten maçlar: mac_id -> maç bilgisi, skor ve periyotlar."""
    matches = {}
    files = sorted(RAW_SCORES_FREE.glob("*/*.json")) + sorted(RAW_SCORES.glob("*/*.json"))
    for f in files:
        raw = read_json(f, {})
        for ev in raw.get("response") or []:
            if not ev.get("completed") or not ev.get("scores"):
                continue
            pts = {s.get("name"): s.get("score") for s in ev["scores"]}
            try:
                h, a = int(pts[ev["home_team"]]), int(pts[ev["away_team"]])
            except (KeyError, TypeError, ValueError):
                continue
            prev = matches.get(ev["id"], {})
            matches[ev["id"]] = {"lig": f.stem, "baslama_utc": ev["commence_time"], "ev_sahibi": ev["home_team"],
                                 "deplasman": ev["away_team"], "ev_sayi": h, "dep_sayi": a,
                                 "periyotlar": ev.get("periyotlar") or prev.get("periyotlar")}
    return matches


def load_final_scores() -> dict[str, dict]:
    out = {}
    for mid, m in load_finished_matches().items():
        h, a = m["ev_sayi"], m["dep_sayi"]
        if h == a:
            continue  # basketbolda beraberlik olmaz; eksik/hatalı skor
        per = m.get("periyotlar") or None
        out[mid] = {"sonuc": "1" if h > a else "2", "skor": f"{h}-{a}", "toplam": h + a, "fark": h - a,
                    "periyotlar": per, "uzatma": bool(per and len(per) > 4)}
    return out


# ----------------------------------------------------------------- takım formu

FORM_LAST = 5
FORM_MIN_AI = 3


def _form_summary(games: list[dict]) -> dict:
    n = len(games)
    return {
        "mac": n,
        "galibiyet": sum(g["sonuc"] == "G" for g in games),
        "maglubiyet": sum(g["sonuc"] == "M" for g in games),
        "atilan_ort": round(statistics.fmean(g["atilan"] for g in games), 1) if n else None,
        "yenilen_ort": round(statistics.fmean(g["yenilen"] for g in games), 1) if n else None,
    }


def team_forms(finished: dict[str, dict]) -> dict[str, dict]:
    games: dict[str, list[dict]] = {}
    for m in finished.values():
        for team, rival, home, scored, conceded in (
            (m["ev_sahibi"], m["deplasman"], True, m["ev_sayi"], m["dep_sayi"]),
            (m["deplasman"], m["ev_sahibi"], False, m["dep_sayi"], m["ev_sayi"]),
        ):
            games.setdefault(team, []).append({
                "baslama_utc": m["baslama_utc"], "tarih": m["baslama_utc"][:10], "lig": m["lig"],
                "rakip": display_name(rival), "ic_saha": home, "atilan": scored, "yenilen": conceded,
                "sonuc": "G" if scored > conceded else "M",
            })
    forms = {}
    for team, gs in games.items():
        gs.sort(key=lambda g: g["baslama_utc"], reverse=True)
        last = gs[:FORM_LAST]
        forms[team] = {
            "son_maclar": [{k: v for k, v in g.items() if k != "baslama_utc"} for g in last],
            "son": _form_summary(last),
            "ic_saha": _form_summary([g for g in gs if g["ic_saha"]][:FORM_LAST]),
            "deplasman": _form_summary([g for g in gs if not g["ic_saha"]][:FORM_LAST]),
            "son_mac_utc": gs[0]["baslama_utc"],
            "_tum": [g["baslama_utc"] for g in gs],
        }
    return forms


@functools.lru_cache(maxsize=1)
def current_forms() -> dict[str, dict]:
    return team_forms(load_finished_matches())


@functools.lru_cache(maxsize=1)
def scheduled_starts() -> dict[str, list[str]]:
    """Takım -> oran arşivindeki bütün maç başlangıçları (oynanmış ve oynanacak; dinlenme hesabı için)."""
    out: dict[str, set] = {}
    if RAW_ODDS.exists():
        for f in RAW_ODDS.glob("*/*.json"):
            if f.parent.name < (TODAY - timedelta(days=10)).isoformat():
                continue
            for ev in (read_json(f, {}) or {}).get("response") or []:
                for t in (ev.get("home_team"), ev.get("away_team")):
                    out.setdefault(t, set()).add(ev["commence_time"])
    for team, f in current_forms().items():
        out.setdefault(team, set()).update(f["_tum"])
    return {t: sorted(v) for t, v in out.items()}


def rest_info(m: dict) -> dict | None:
    """Takımların önceki maçından bu yana geçen gün ve arka arkaya ikinci gece (back-to-back)."""
    start = parse_time(m["baslama_utc"])
    out = {}
    for team, key in ((m["ev_sahibi"], "ev"), (m["deplasman"], "dep")):
        prev = [parse_time(t) for t in scheduled_starts().get(team, []) if parse_time(t) < start - timedelta(hours=6)]
        if not prev:
            continue
        hours = (start - max(prev)).total_seconds() / 3600
        if hours > 24 * 6:
            continue
        out[key] = {"gun": int(hours // 24), "arka_arkaya": hours <= 30}
    return out or None


def form_facts(m: dict, forms: dict[str, dict]) -> list[str]:
    facts = []
    for team, venue, venue_name, key in ((m["ev_sahibi"], "ic_saha", "iç sahada", "ev"),
                                        (m["deplasman"], "deplasman", "deplasmanda", "dep")):
        name = display_name(team)
        f = forms.get(team)
        if f and f["son"]["mac"] >= FORM_MIN_AI:
            s = f["son"]
            facts.append(f"{name} son {s['mac']} maçında {s['galibiyet']} galibiyet, {s['maglubiyet']} mağlubiyet aldı; "
                         f"maç başına ortalama {s['atilan_ort']:.0f} sayı attı, {s['yenilen_ort']:.0f} sayı yedi.")
            v = f[venue]
            if v["mac"] >= FORM_MIN_AI:
                facts.append(f"{name} {venue_name} son {v['mac']} maçında {v['galibiyet']} galibiyet, "
                             f"{v['maglubiyet']} mağlubiyet aldı.")
        r = (rest_info(m) or {}).get(key)
        if r and r["arka_arkaya"]:
            facts.append(f"{name} bu maça arka arkaya ikinci gün çıkıyor (önceki maçından sonra dinlenme günü yok).")
        elif r and r["gun"] >= 3:
            facts.append(f"{name} önceki maçından bu yana {r['gun']} gün dinlendi.")
    return facts


def bucket_of(conf: float) -> str:
    for name, lo, hi in CONFIDENCE_BUCKETS:
        if lo <= conf < hi:
            return name
    return CONFIDENCE_BUCKETS[-1][0]


class RecordBuilder:
    """İsabet istatistikleri: genel, lig, güven aralığı, lig × güven, ay (maç gecesine göre)."""

    def __init__(self) -> None:
        self.overall = self._empty()
        self.by_league: dict[str, dict] = {}
        self.by_bucket = self._buckets()
        self.by_league_bucket: dict[str, dict] = {}
        self.by_month: dict[str, dict] = {}
        self.pending = 0

    @staticmethod
    def _empty() -> dict:
        return {"toplam_tahmin": 0, "tutan": 0, "isabet_orani": None, "beklenen_isabet": None,
                "sonuc_bekleyen": 0, "_olasilik_toplami": 0.0}

    @classmethod
    def _buckets(cls) -> dict:
        return {name: cls._empty() for name, _, _ in CONFIDENCE_BUCKETS}

    def add(self, league: str, kickoff: str, confidence: float, pick_prob: float, hit: bool | None) -> None:
        bucket = bucket_of(confidence)
        month = night_of(kickoff)[:7]
        month_stats = self.by_month.setdefault(month, {"genel": self._empty(), **self._buckets()})
        targets = (self.overall, self.by_league.setdefault(league, self._empty()), self.by_bucket[bucket],
                   self.by_league_bucket.setdefault(league, self._buckets())[bucket],
                   month_stats["genel"], month_stats[bucket])
        if hit is None:
            self.pending += 1
            for stats in targets:
                stats["sonuc_bekleyen"] += 1
            return
        for stats in targets:
            stats["toplam_tahmin"] += 1
            stats["tutan"] += int(hit)
            stats["_olasilik_toplami"] += pick_prob

    def build(self) -> dict:
        all_stats = (self.overall, *self.by_league.values(), *self.by_bucket.values(),
                     *(s for lb in self.by_league_bucket.values() for s in lb.values()),
                     *(s for mb in self.by_month.values() for s in mb.values()))
        for stats in all_stats:
            prob_sum = stats.pop("_olasilik_toplami", 0.0)
            if stats["toplam_tahmin"]:
                stats["isabet_orani"] = round(stats["tutan"] / stats["toplam_tahmin"], 4)
                stats["beklenen_isabet"] = round(prob_sum / stats["toplam_tahmin"], 4)
        return {
            **self.overall,
            "lig_bazinda": dict(sorted(self.by_league.items())),
            "guven_araligi_bazinda": self.by_bucket,
            "lig_guven_bazinda": dict(sorted(self.by_league_bucket.items())),
            "aylik": dict(sorted(self.by_month.items(), reverse=True)),
        }


def calibration(rows: list[tuple[float, bool]]) -> list[dict]:
    """Favoriye verdiğimiz olasılık dilimlerinde söylenen ve gerçekleşen (uygulamadaki kalibrasyon grafiği)."""
    out = []
    for lo, hi in CALIBRATION_BINS:
        part = [(p, h) for p, h in rows if lo <= p < hi]
        out.append({"alt": lo, "ust": min(hi, 1.0), "mac": len(part),
                    "soylenen": round(statistics.fmean(p for p, _ in part), 4) if part else None,
                    "gerceklesen": round(sum(h for _, h in part) / len(part), 4) if part else None})
    return out


def points_accuracy(rows: list[tuple[dict, dict]]) -> dict:
    """Beklenen toplam ve farkın gerçekleşenden ortalama sapması (tahmin değil; bilginin ne kadar isabetli olduğu)."""
    tot = [abs(s["toplam"] - r["toplam"]) for s, r in rows if s.get("toplam") is not None]
    mar = [abs(s["fark"] - r["fark"]) for s, r in rows if s.get("fark") is not None]
    within = [abs(s["toplam"] - r["toplam"]) <= 10 for s, r in rows if s.get("toplam") is not None]
    return {"toplam_mac": len(tot), "toplam_ort_sapma": round(statistics.fmean(tot), 1) if tot else None,
            "toplam_10_icinde": round(sum(within) / len(within), 4) if within else None,
            "fark_mac": len(mar), "fark_ort_sapma": round(statistics.fmean(mar), 1) if mar else None}


def update_track_record() -> None:
    preds = load_all_predictions()
    results = load_final_scores()
    free_ids = {mid for ids in read_json(FREE_PICKS, {}).values() for mid in ids}
    h2h = RecordBuilder()
    calib: list[tuple[float, bool]] = []
    pts: list[tuple[dict, dict]] = []
    history = []
    for p in preds:
        res = results.get(p["mac_id"])
        hit = p["tahmin"] == res["sonuc"] if res else None
        prob = p["olasiliklar"][p["tahmin"]]
        h2h.add(p["lig"], p["baslama_utc"], p["guven"], prob, hit)
        if res:
            calib.append((prob, hit))
            if p.get("sayi"):
                pts.append((p["sayi"], res))
        if parse_time(p["baslama_utc"]) <= NOW:
            history.append({
                "mac_id": p["mac_id"],
                "lig": p["lig"],
                "ev_sahibi": display_name(p["ev_sahibi"]),
                "deplasman": display_name(p["deplasman"]),
                "baslama_utc": p["baslama_utc"],
                "gece": night_of(p["baslama_utc"]),
                "olasiliklar": p["olasiliklar"],
                "tahmin": p["tahmin"],
                "guven": p["guven"],
                "sayi": p.get("sayi"),
                "ai_metin": p["ai_metin"],
                "ai_metinler": p.get("ai_metinler") or None,
                "gercek_sonuc": res["sonuc"] if res else None,
                "skor": res["skor"] if res else None,
                "toplam": res["toplam"] if res else None,
                "fark": res["fark"] if res else None,
                "periyotlar": res["periyotlar"] if res else None,
                "uzatma": res["uzatma"] if res else None,
                "tuttu": hit,
                "ucretsiz": p["mac_id"] in free_ids,
            })
    record = {"guncelleme_utc": iso(NOW), **h2h.build(), "kalibrasyon": calibration(calib),
              "sayi_isabeti": points_accuracy(pts)}
    write_json(TRACK_RECORD, record)
    write_json(PUBLIC_RECORD, record)
    history.sort(key=lambda x: x["baslama_utc"], reverse=True)
    write_json(PUBLIC_HISTORY, {"guncelleme_utc": iso(NOW), "mac_sayisi": len(history),
                                "maclar": history[:HISTORY_LIMIT]})
    log(f"track record: {record['tutan']}/{record['toplam_tahmin']}, {h2h.pending} bekliyor")
    HEALTH["sayilar"].update(sonuclanan=record["toplam_tahmin"], tutan=record["tutan"], bekleyen=h2h.pending)

    for p in preds:
        start = parse_time(p["baslama_utc"])
        fetched_today = any((base / TODAY_STR / f"{p['lig']}.json").exists() for base in (RAW_SCORES, RAW_SCORES_FREE))
        if fetched_today and p["mac_id"] not in results and NOW - timedelta(days=3) < start <= NOW - timedelta(hours=8):
            warn(f"{p['ev_sahibi']} - {p['deplasman']} ({p['baslama_utc']}) için skor gelmedi; "
                 "maç ertelenmiş ya da ad eşleşmemiş olabilir")


# ---------------------------------------------------------- uygulama çıktısı

MOVEMENT_LOOKBACK_DAYS = 5


def odds_movement(ids: set[str], pc: dict) -> dict[str, dict]:
    """Maç başlamadan önceki ilk ve son görüntüdeki kazanma olasılıkları (uygulamadaki "olasılık değişimi")."""
    oldest = (TODAY - timedelta(days=MOVEMENT_LOOKBACK_DAYS)).isoformat()
    files = [f for base in (RAW_ODDS, DATA / "raw" / "_onceki" / "odds") if base.exists()
             for f in base.glob("*/*.json") if f.parent.name >= oldest]
    seen: dict[str, dict[str, dict]] = {}
    for f in files:
        raw = read_json(f, {}) or {}
        fetched = raw.get("fetched_at_utc")
        if not fetched:
            continue
        for ev in raw.get("response") or []:
            if ev.get("id") not in ids or parse_time(fetched) >= parse_time(ev["commence_time"]):
                continue
            c = compute_event({**ev, "_league": raw.get("league") or f.stem.split("@")[0]}, pc)
            if c["durum"] == "ok":
                seen.setdefault(ev["id"], {})[fetched] = c["olasiliklar"]
    out = {}
    for mid, snaps in seen.items():
        if len(snaps) < 2:
            continue
        first, last = min(snaps), max(snaps)
        if abs(snaps[first]["1"] - snaps[last]["1"]) < 0.005:
            continue
        out[mid] = {"ilk_utc": first, "son_utc": last, "ilk": snaps[first], "son": snaps[last]}
    return out


def public_form(team: str) -> dict | None:
    f = current_forms().get(team)
    if not f:
        return None
    return {k: v for k, v in f.items() if not k.startswith("_") and k != "son_mac_utc"}


def write_public(computed: list[dict], cfg: dict, slot: str) -> None:
    end = window_end(computed, cfg)
    saved = {p["mac_id"]: p for p in load_all_predictions()}
    history = list(saved.values())
    sel_log = read_json(SELECTION_LOG, {})
    matches = []
    for m in computed:
        start = parse_time(m["baslama_utc"])
        if not (NOW < start <= end):
            continue
        p = saved.get(m["mac_id"])
        item = {
            "mac_id": m["mac_id"],
            "lig": m["lig"],
            "ev_sahibi": display_name(m["ev_sahibi"]),
            "deplasman": display_name(m["deplasman"]),
            "baslama_utc": m["baslama_utc"],
            "gece": night_of(m["baslama_utc"]),
        }
        if p:  # kilitli tahmin (sonradan değişmez)
            item.update(durum="ok", olasiliklar=p["olasiliklar"], tahmin=p["tahmin"], guven=p["guven"],
                        sayi=p.get("sayi"), dinlenme=p.get("dinlenme"), ai_metin=p["ai_metin"],
                        ai_metinler=p.get("ai_metinler") or None, kilit_utc=p.get("kayit_utc"))
        elif m["durum"] == "ok":
            # Henüz kilitlenmedi: olasılık gösterilmez (sonradan değişebilecek bir tahmin yayınlamıyoruz).
            item.update(durum="kilit_bekliyor", olasiliklar=None, tahmin=None, guven=None, sayi=None,
                        dinlenme=rest_info(m), ai_metin=None, ai_metinler=None, kilit_utc=lock_time_text(m, cfg))
        elif cfg["lig_ayarlari"].get(m["lig"], {}).get("yetersiz_gizle"):
            continue  # çok maçlı ligde (NCAAB) yetersiz verili maçlar listeyi doldurmasın
        else:
            item.update(durum="yetersiz_veri", olasiliklar=None, tahmin=None, guven=None, sayi=None,
                        dinlenme=rest_info(m), ai_metin=None, ai_metinler=None, kilit_utc=None)
        item["form"] = {"ev_sahibi": public_form(m["ev_sahibi"]), "deplasman": public_form(m["deplasman"])}
        inj = current_injuries(m["lig"])
        team_inj = {"ev_sahibi": inj.get(m["ev_sahibi"], []), "deplasman": inj.get(m["deplasman"], [])} if inj else None
        # Uygulamada yalnız oynamayacak/şüpheli oyuncular görünür; "belirsiz" sadece seçim kuralında kullanılır.
        item["sakatlik"] = ({k: [i for i in v if i["durum"] != "belirsiz"] for k, v in team_inj.items()}
                            if team_inj else None)
        item["secim"] = None
        if item["durum"] == "ok":
            dec = secim.decide(item, item.get("dinlenme") or rest_info(m), team_inj)
            item["secim"] = {**dec, "secildi": False}
            secim.record(item, dec, NOW, sel_log)
        matches.append(item)
    matches.sort(key=lambda x: x["baslama_utc"])
    try:
        movement = odds_movement({m["mac_id"] for m in matches if m["durum"] == "ok"}, cfg["probability"])
    except Exception as e:
        warn(f"olasılık değişimi hesaplanamadı: {e}")
        movement = {}
    for item in matches:
        item["hareket"] = movement.get(item["mac_id"])

    write_json(SELECTION_LOG, dict(sorted(sel_log.items())))
    free = choose_free_picks(matches, cfg["premium"]["gunluk_ucretsiz_guclu"], slot)
    top_ids = choose_top_picks(matches, slot)
    chosen = free | {mid for ids in top_ids.values() for mid in ids}
    for item in matches:
        item["ucretsiz"] = item["mac_id"] in free
        if item.get("secim"):
            item["secim"]["secildi"] = item["mac_id"] in chosen
    top = top_picks_public(top_ids, saved, load_final_scores())
    try:
        uclu = analysis_trio(matches, slot, cfg)
    except Exception as e:
        warn(f"analiz üçlüsü hesaplanamadı: {type(e).__name__}: {e}")
        uclu = None
    try:
        kombo = combinations(matches, slot, cfg)
    except Exception as e:
        warn(f"kombinasyonlar hazırlanamadı: {type(e).__name__}: {e}")
        kombo = None
    league_avgs = {}
    for lg in cfg["leagues"]:
        a = league_avg_total(history, lg)
        if a:
            league_avgs[lg] = {"ortalama_toplam": round(a[0], 1), "mac": a[1]}
    write_json(PUBLIC_TODAY, {"guncelleme_utc": iso(NOW), "slot": slot, "mac_sayisi": len(matches),
                              "maclar": matches, "en_guclu_3": top, "analiz_uclu": uclu,
                              "kombinasyonlar": kombo, "lig_ortalamalari": league_avgs,
                              # Zorunlu güncelleme: bu sürümün altındaki uygulamalar (1.2 ve sonrası) güncelleme ister.
                              "min_surum": (cfg.get("uygulama") or {}).get("min_surum")})
    log(f"public/bugun.json: {len(matches)} maç")
    HEALTH["sayilar"]["bugun_mac"] = len(matches)


SELECTION_WINDOW_H = 24  # günlük seçim: önümüzdeki 24 saatte başlayacak kesinleşmiş tahminler


def selection_due(slot: str) -> bool:
    """Günün seçimi (3'lü ve ücretsiz tahmin) akşam çalışmasında yapılır: NBA tahminleri sakatlık raporlarından
    sonra o çalışmada kesinleşir. Akşam çalışması atlandıysa, akşam kilit saatinden sonraki ilk asıl çalışmada."""
    if slot == "aksam":
        return True
    hour, minute = SLOT_LOCK_TIME["aksam"]
    return slot in SLOT_LOCK_TIME and (NOW.hour, NOW.minute) >= (hour, minute)


def day_pick_ok(m: dict) -> bool:
    """Günün 3'lüsü ve ücretsiz tahmin hangi liglerden seçilir (config gunun_secimi, varsayılan açık)."""
    return load_config()["lig_ayarlari"].get(m["lig"], {}).get("gunun_secimi", True)


def selection_candidates(matches: list[dict]) -> list[dict]:
    """Seçime girebilecek tahminler: kesinleşmiş, henüz BAŞLAMAMIŞ ve önümüzdeki 24 saatte başlayacak maçlar.
    Başlamış ya da bitmiş maç asla seçilmez (seçim sonucu bilinmeden yapılmalı)."""
    horizon = NOW + timedelta(hours=SELECTION_WINDOW_H)
    # Yeni eklenen ligler isabetleri ölçülene kadar günün seçimlerine girmez (config: secime_uygun=false).
    la = load_config()["lig_ayarlari"]
    return [m for m in matches if m["durum"] == "ok" and NOW < parse_time(m["baslama_utc"]) <= horizon
            and la.get(m["lig"], {}).get("secime_uygun", True)]


def trio_context(m: dict) -> list[str]:
    """Analiz üçlüsü için kendi verimizden olgular: form, dinlenme, sakatlık (yıldız işaretli), seçim notu."""
    forms = current_forms()
    lines = form_facts(m, forms)
    # Futboldaki gibi maç maç son sonuçlar (kendi skoru önce) ve arşivdeki karşılaşmalar.
    for team in (m["ev_sahibi"], m["deplasman"]):
        last = (forms.get(team) or {}).get("son_maclar") or []
        if last:
            lines.append(f"{display_name(team)} son maçları (kendi skoru önce): " + "; ".join(
                f"{g['tarih'][5:]} {'ev' if g['ic_saha'] else 'deplasman'} {g['rakip']} {g['atilan']}-{g['yenilen']}"
                for g in last[:5]))
    h2h = sorted((x for x in load_finished_matches().values()
                  if {x["ev_sahibi"], x["deplasman"]} == {m["ev_sahibi"], m["deplasman"]}),
                 key=lambda x: x["baslama_utc"], reverse=True)[:3]
    if h2h:
        lines.append("Aralarındaki son maçlar: " + "; ".join(
            f"{x['baslama_utc'][:10]} {display_name(x['ev_sahibi'])} {x['ev_sayi']}-{x['dep_sayi']} "
            f"{display_name(x['deplasman'])}" for x in h2h))
    for key, team in (("ev_sahibi", m["ev_sahibi"]), ("deplasman", m["deplasman"])):
        inj = ((m.get("sakatlik") or {}).get(key) or []) + [
            x for x in current_injuries(m["lig"]).get(team, []) if x["durum"] == "belirsiz"]
        if inj:
            lines.append(f"{team} sakatlık listesi: " + ", ".join(
                f"{x['oyuncu']} ({x['durum']}{', sayı lideri' if x.get('yildiz') else ''})" for x in inj[:6]))
    sel = m.get("secim") or {}
    if sel.get("net_favori"):
        lines.append("Favori çok belirgin (%85 ve üzeri).")
    why = secim.reason_text_tr(m, sel) if sel.get("elenme") else None
    if why:
        lines.append(f"Seçim notumuz: {why}.")
    return lines


def analysis_trio(matches: list[dict], slot: str, cfg: dict) -> dict | None:
    """Günün Analiz Üçlüsü: günün seçimiyle aynı anda (akşam, NBA kilidinden sonra) bir kez seçilir, değişmez.
    Adaylar: kilitli, henüz başlamamış, önümüzdeki 24 saatte başlayacak maçlar."""
    ac = cfg.get("analiz_uclu") or {}
    store = read_json(analiz_uclu.STORE, {})
    day = tonight()
    if ac.get("acik") and OPENROUTER_API_KEY:
        if day not in store and selection_due(slot) and ai_budget_ok(cfg):
            rec = analiz_uclu.choose_day(day, selection_candidates(matches), trio_context, ac["model"],
                                         OPENROUTER_API_KEY, log, today=NOW.astimezone(LOCAL_TZ).date().isoformat())
            if rec:
                store[day] = rec
                HEALTH["sayilar"]["ai_maliyet_usd"] = round(HEALTH["sayilar"].get("ai_maliyet_usd", 0)
                                                            + rec["maliyet_usd"], 5)
                write_json(analiz_uclu.STORE, dict(sorted(store.items())))
        # Gerekçe çevirileri (uygulama kullanıcının dilinde gösterir; çeviri yoksa gerekçeyi göstermez).
        langs = [l for l in cfg["openrouter"].get("ceviri_dilleri", []) if l in TRANSLATION_LANGS]
        changed = False
        for d, rec in store.items():
            if d < day:
                continue
            for item in rec["secimler"] + rec.get("elenenler", []):
                field = "gerekce" if "gerekce" in item else "neden"
                tr = item.setdefault(field + "_ceviri", {})
                for lang in langs:
                    if lang in tr or not ai_budget_ok(cfg):
                        continue
                    t = translate_ai(item[field], lang, cfg, item["mac_id"])
                    if t:
                        tr[lang] = t
                        changed = True
        if changed:
            write_json(analiz_uclu.STORE, dict(sorted(store.items())))
    if not store:
        return None
    yesterday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    return analiz_uclu.public(store, load_final_scores(), day, yesterday)


def combinations(matches: list[dict], slot: str, cfg: dict) -> dict | None:
    """Günün Kombinasyonları (Sağlam/Dengeli/Cesur): günün seçimiyle aynı anda (akşam, NBA kilidinden sonra) bir kez
    seçilir, değişmez. Öğrenme: kendi karnemizden tercih türü başına olasılık düzeltmesi + yapay zekaya geri bildirim."""
    ac = cfg.get("analiz_uclu") or {}
    store = read_json(kombinasyon.STORE, {})
    results = load_final_scores()
    day = tonight()
    trio_store = read_json(analiz_uclu.STORE, {})
    legs = kombinasyon.graded_legs([(store, "kombo"), (trio_store, "uclu")], results, day)
    stats = kombinasyon.learn(legs)
    HEALTH["sayilar"]["kombinasyon_ogrenme"] = {k: v for k, v in stats.items() if v["n"] >= 5}
    if day not in store and selection_due(slot):
        feedback = kombinasyon.feedback_lines(stats, kombinasyon.package_history(store, results, day))
        use_ai = bool(ac.get("acik") and OPENROUTER_API_KEY and ai_budget_ok(cfg))
        notes = (trio_store.get(day) or {}).get("arastirma") or {}
        rec = kombinasyon.choose_day(day, selection_candidates(matches), trio_context, notes, stats, feedback,
                                     ac.get("kombinasyon_model") or ac.get("model", ""),
                                     OPENROUTER_API_KEY if use_ai else "", log)
        if rec:
            store[day] = rec
            HEALTH["sayilar"]["ai_maliyet_usd"] = round(HEALTH["sayilar"].get("ai_maliyet_usd", 0)
                                                        + rec["maliyet_usd"], 5)
            write_json(kombinasyon.STORE, dict(sorted(store.items())))
    # Paket gerekçelerinin çevirileri (Analiz Üçlüsü ile aynı yöntem)
    langs = [l for l in cfg["openrouter"].get("ceviri_dilleri", []) if l in TRANSLATION_LANGS]
    changed = False
    for d, rec in store.items():
        if d < day:
            continue
        for pk in (rec.get("paketler") or {}).values():
            if not pk.get("mantik"):
                continue
            tr = pk.setdefault("mantik_ceviri", {})
            for lang in langs:
                if lang in tr or not ai_budget_ok(cfg):
                    continue
                t = translate_ai(pk["mantik"], lang, cfg, pk["secimler"][0]["mac_id"])
                if t:
                    tr[lang] = t
                    changed = True
    if changed:
        write_json(kombinasyon.STORE, dict(sorted(store.items())))
    if not store:
        return None
    return kombinasyon.public(store, results, day, (date.fromisoformat(day) - timedelta(days=1)).isoformat())


def choose_free_picks(matches: list[dict], per_day: int, slot: str) -> set[str]:
    """Her gün en güçlü N yüksek güvenli tahmini herkese açar (seçim günü anahtarıyla). Kaydedilir, değişmez."""
    picks: dict[str, list[str]] = read_json(FREE_PICKS, {})
    race = read_json(kural_yarisi.STORE, {})
    day = tonight()
    rule, race_scores = kural_yarisi.active_rule(race, load_final_scores(), day, race.get("_aktif"))
    if rule != race.get("_aktif", kural_yarisi.DEFAULT):
        warn(f"kural yarışı: ücretsiz tahmin kuralı {race.get('_aktif', kural_yarisi.DEFAULT)} -> {rule} "
             f"(son {kural_yarisi.WINDOW_DAYS} gün: {race_scores})")
    race["_aktif"] = rule
    HEALTH["sayilar"]["kural_yarisi"] = {"aktif": rule, "skorlar": race_scores}
    if day not in picks and selection_due(slot):
        strong = [m for m in selection_candidates(matches) if (m.get("secim") or {}).get("guclu") and day_pick_ok(m)]
        kural_yarisi.record(day, strong, race)
        ordered = sorted(strong, key=lambda x: x["guven"], reverse=True)
        if strong:
            first = kural_yarisi.RULES[rule](strong)
            ordered = [first] + [m for m in ordered if m is not first]
        picks[day] = [m["mac_id"] for m in ordered[:per_day]]
    write_json(FREE_PICKS, dict(sorted(picks.items())))
    write_json(kural_yarisi.STORE, dict(sorted(race.items())))
    return {mid for ids in picks.values() for mid in ids}


def choose_top_picks(matches: list[dict], slot: str) -> dict[str, list[str]]:
    """Günün En Güçlü 3'ü: günde bir kez, akşam çalışmasında, henüz başlamamış güçlü adaylar (secim.py) arasından
    güveni en yüksek 3'ü. Seçim günü anahtarıyla kaydedilir ve değişmez. 3 güçlü aday yoksa o gün 3'lü olmaz."""
    picks: dict[str, list[str]] = read_json(TOP_PICKS, {})
    day = tonight()
    if day not in picks and selection_due(slot):
        # Aday: güçlü bantta (%70-85) ve hiçbir eleme kuralına takılmamış, henüz başlamamış tahmin (secim.py).
        candidates = [m for m in selection_candidates(matches) if (m.get("secim") or {}).get("guclu") and day_pick_ok(m)]
        if len(candidates) >= TOP_PICKS_SIZE:
            best = sorted(candidates, key=lambda x: x["guven"], reverse=True)[:TOP_PICKS_SIZE]
            picks[day] = [m["mac_id"] for m in best]
        else:
            log(f"günün 3'lüsü seçilmedi: başlamamış güçlü aday sayısı {len(candidates)}")
    write_json(TOP_PICKS, dict(sorted(picks.items())))
    return picks


def top_picks_public(picks: dict[str, list[str]], saved: dict[str, dict], results: dict[str, dict]) -> dict:
    today = tonight()

    def item(mid: str) -> dict | None:
        p = saved.get(mid)
        if not p:
            return None
        res = results.get(mid)
        return {"mac_id": mid, "lig": p["lig"], "ev_sahibi": display_name(p["ev_sahibi"]),
                "deplasman": display_name(p["deplasman"]), "baslama_utc": p["baslama_utc"], "tahmin": p["tahmin"],
                "olasilik": p["olasiliklar"][p["tahmin"]], "guven": p["guven"], "skor": res["skor"] if res else None,
                "tuttu": p["tahmin"] == res["sonuc"] if res else None}

    def night(d: str) -> dict:
        items = [x for x in (item(mid) for mid in picks[d]) if x]
        return {"tarih": d, "maclar": items, "tutan": sum(x["tuttu"] is True for x in items),
                "sonuclanan": sum(x["tuttu"] is not None for x in items)}

    nights = [night(d) for d in sorted(picks)]
    done = [d for d in nights if d["tarih"] < today and d["sonuclanan"] == len(d["maclar"]) > 0]
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    return {
        "gunler": [d for d in nights if d["tarih"] >= today],
        "dun": next((d for d in nights if d["tarih"] == yesterday), None),
        "genel": {"gun": len(done), "tam_isabet_gun": sum(d["tutan"] == len(d["maclar"]) for d in done),
                  "tahmin": sum(len(d["maclar"]) for d in done), "tutan": sum(d["tutan"] for d in done)},
    }


# ---------------------------------------------------------------------- main

def step(name: str, fn, *args) -> bool:
    log(f"== {name}")
    try:
        fn(*args)
        return True
    except Exception:
        log(traceback.format_exc())
        error(f"'{name}' adımı çöktü: {traceback.format_exc(limit=1).strip().splitlines()[-1]}")
        return False


def main() -> int:
    cfg = load_config()
    leagues = cfg["leagues"]
    slot = current_slot(cfg)
    HEALTH["sayilar"]["slot"] = slot
    ok = True

    client = None
    if AI_ONLY:
        log("Kredisiz güncelleme: The Odds API'ye istek yok; ücretsiz skorlar, sakatlıklar ve eksik AI yorumları")
        ok &= step("ÜCRETSİZ SONUÇ", fetch_free_scores, leagues, cfg)
        ok &= step("SAKATLIK", fetch_injuries, leagues)
    elif ODDS_API_KEY:
        client = OddsClient(cfg["odds"]["min_remaining_credits"])
        active = []
        try:
            active = fetch_active_leagues(client, leagues)
        except Exception as e:
            ok = False
            error(f"aktif lig kontrolü: {e}")
        ok &= step("SAKATLIK", fetch_injuries, active)
        odds_leagues = plan_odds(active, cfg, client.remaining, slot) if active else []
        if odds_leagues:
            ok &= step("ORAN ÇEK", fetch_odds, client, odds_leagues, cfg, slot)
        HEALTH["sayilar"]["oran_ligleri"] = odds_leagues
        ok &= step("ÜCRETSİZ SONUÇ", fetch_free_scores, leagues, cfg)
        score_leagues = leagues_needing_scores(leagues, cfg)
        HEALTH["sayilar"]["skor_ligleri"] = score_leagues
        if score_leagues:
            ok &= step("SONUÇ ÇEK", fetch_scores, client, score_leagues, cfg)
    else:
        ok = False
        error("ODDS_API_KEY yok; sadece mevcut veriyle devam edildi")

    computed = []
    try:
        events = latest_odds_events(leagues, cfg["odds"]["stale_odds_max_days"])
        computed = [compute_event(ev, cfg["probability"]) for ev in events]
        log(f"== OLASILIK: {len(computed)} maç, {sum(m['durum'] != 'ok' for m in computed)} yetersiz veri")
    except Exception:
        ok = False
        log(traceback.format_exc())
        error(f"'OLASILIK' adımı çöktü: {traceback.format_exc(limit=1).strip().splitlines()[-1]}")

    ok &= step("EKSİK AI TAMAMLA", fill_missing_ai, cfg)
    if not AI_ONLY:
        ok &= step("TAHMİN KİLİTLE", save_new_predictions, computed, cfg, slot)
    ok &= step("AI ÇEVİRİ", fill_ai_translations, cfg)
    ok &= step("SONUÇ EŞLEŞTİR", update_track_record)
    ok &= step("UYGULAMA ÇIKTISI", write_public, computed, cfg, slot)

    ok = ok and not HEALTH["hatalar"]
    if client is not None:
        HEALTH["sayilar"].update(kalan_kredi=client.remaining, harcanan_kredi=client.spent)
    write_health(slot)
    log("Bitti" + ("" if ok else " (bazı adımlarda hata var, yukarıya bakın)"))
    return 0 if ok else 1


def write_health(slot: str) -> None:
    """Durum dosyası slot başına: data/health/YYYY-MM-DD-<slot>.json. Sadece-AI çalışması slot dosyasını ezmez."""
    name = f"{TODAY_STR}-{'ai' if AI_ONLY else slot}.json"
    try:
        path = HEALTH_DIR / name
        if AI_ONLY and path.exists():
            old = read_json(path, {}) or {}
            HEALTH["hatalar"] = old.get("hatalar", []) + HEALTH["hatalar"]
            HEALTH["uyarilar"] = list(dict.fromkeys(old.get("uyarilar", []) + HEALTH["uyarilar"]))
        write_json(path, {"tarih": TODAY_STR, "zaman_utc": iso(NOW), **HEALTH})
    except Exception as e:
        log(f"durum dosyası yazılamadı: {e}")


if __name__ == "__main__":
    sys.exit(main())
