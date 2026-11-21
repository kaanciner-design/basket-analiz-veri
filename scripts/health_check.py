#!/usr/bin/env python3
"""Günlük çalışmanın ardından sistem durumunu değerlendirir ve sahibine haber verir.

- Sorun varsa "sistem-uyarisi" etiketli bir GitHub Issue açar (ya da açık olana yorum ekler).
  GitHub, issue ve yorumları repo sahibine e-postayla bildirir.
- Sorun kalmadıysa açık uyarıyı kapatır.
- Pazartesileri haftalık özet issue'su açıp kapatır (e-posta olarak gelir).

GITHUB_TOKEN yoksa (yerelde) sadece raporu yazdırır.
"""

from __future__ import annotations

import csv
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
HEALTH_DIR = DATA / "health"
CREDIT_LOG = DATA / "kredi_log.csv"
PREDICTIONS = DATA / "predictions"
PUBLIC = ROOT / "public"

NOW = datetime.now(timezone.utc)
TODAY = NOW.date()

TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
OWNER = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
RUN_URL = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{REPO}/actions/runs/"
           f"{os.environ.get('GITHUB_RUN_ID', '')}")

ALERT_LABEL = "sistem-uyarisi"
SUMMARY_LABEL = "haftalik-ozet"
TIERS = (("0.40+", "Güçlü (favori ≥ %70)"), ("0.20-0.40", "Orta (%60–70)"), ("0-0.20", "Dengeli (< %60)"))


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def pct(x: float | None) -> str:
    return "—" if x is None else f"%{x * 100:.0f}"


def tier_of(conf: float) -> str:
    return "0.40+" if conf >= 0.40 else "0.20-0.40" if conf >= 0.20 else "0-0.20"


def credit_rows() -> list[dict]:
    try:
        with CREDIT_LOG.open(encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def credits_spent_since(since: datetime) -> int:
    total = 0
    for r in credit_rows():
        try:
            if parse_time(r["zaman_utc"]) >= since:
                total += int(float(r["son_istek_maliyeti"] or 0))
        except (KeyError, ValueError):
            continue
    return total


def last_remaining() -> int | None:
    for r in reversed(credit_rows()):
        try:
            return int(float(r["kalan"]))
        except (KeyError, ValueError, TypeError):
            continue
    return None


# ------------------------------------------------------------- kontroller

def collect_problems(cfg: dict) -> tuple[list[str], list[str]]:
    mon = cfg["izleme"]
    errors: list[str] = []
    warnings: list[str] = []

    # Basketbolda günde iki çalışma (sabah/aksam) ve kredisiz ara çalışmalar var; bu çalışmanın dosyası SLOT ile seçilir.
    slot = os.environ.get("HEALTH_SLOT") or ("sabah" if NOW.hour < cfg["slotlar"]["sabah_bitis_saati_utc"] else "aksam")
    health = read_json(HEALTH_DIR / f"{TODAY.isoformat()}-{slot}.json")
    for step, env in (("Günlük script", "DAILY_OUTCOME"), ("Commit", "COMMIT_OUTCOME"),
                      ("Uygulama verisini yayınlama", "PUBLISH_OUTCOME")):
        # Script hatası zaten durum dosyasında ayrıntılı yazıyorsa tekrar etme.
        if os.environ.get(env) == "failure" and not (env == "DAILY_OUTCOME" and health and health.get("hatalar")):
            errors.append(f"Workflow adımı başarısız: {step}")

    if health is None:
        errors.append("Bugünün durum dosyası yok: günlük script çalışmadı ya da erken çöktü.")
    else:
        errors += health.get("hatalar", [])
        warnings += health.get("uyarilar", [])

    # Çalışma atlanan günler (cron-job.org tetiklemediyse bir sonraki çalışmada fark edilir).
    days = sorted({date.fromisoformat(p.stem[:10]) for p in HEALTH_DIR.glob("*.json")} - {TODAY})
    if days and (TODAY - days[-1]).days > 1:
        missed = (TODAY - days[-1]).days - 1
        warnings.append(f"Son {missed} gün hiç çalışma yapılmadı ({days[-1]} → {TODAY}). "
                        "cron-job.org görevini kontrol et.")

    remaining = last_remaining()
    if remaining is not None and remaining < mon["kredi_uyari_kalan"]:
        warnings.append(f"The Odds API'de {remaining} kredi kaldı.")
    weekly = credits_spent_since(NOW - timedelta(days=7))
    projected = round(weekly * 30 / 7)
    if projected > mon["aylik_kredi_limiti"] * 0.9:
        warnings.append(f"Son 7 günde {weekly} kredi harcandı; bu hızla ayda ~{projected} kredi gider "
                        f"(limit {mon['aylik_kredi_limiti']}).")

    expires = date.fromisoformat(mon["tetikleyici_token_bitis"]) if mon.get("tetikleyici_token_bitis") else None
    left = (expires - TODAY).days if expires else 10**6
    if expires and left <= mon["token_uyari_gun"]:
        warnings.append(f"cron-job.org'un kullandığı GitHub token'ının süresi {left} gün sonra ({expires}) "
                        "doluyor. Yeni token oluşturup cron-job.org'daki Authorization başlığını güncelle, "
                        "ardından config.json'daki tarihi değiştir.")
    return errors, warnings


def weekly_summary() -> str:
    since = NOW - timedelta(days=7)
    new = [p for f in PREDICTIONS.glob("*.json") if date.fromisoformat(f.stem) > TODAY - timedelta(days=7)
           for p in read_json(f, [])]
    hist = read_json(PUBLIC / "gecmis.json", {}).get("maclar", [])
    resolved = [m for m in hist if m.get("tuttu") is not None and parse_time(m["baslama_utc"]) >= since]
    record = read_json(PUBLIC / "basari.json", {})
    runs = {p.stem[:10] for p in HEALTH_DIR.glob("*.json") if date.fromisoformat(p.stem[:10]) > TODAY - timedelta(days=7)}

    lines = [
        f"**{(TODAY - timedelta(days=7)).isoformat()} – {TODAY.isoformat()}**",
        "",
        "| | |",
        "|---|---|",
        f"| Çalışma yapılan gün | {len(runs)} / 7 |",
        f"| Harcanan kredi | {credits_spent_since(since)} |",
        f"| Kalan kredi | {last_remaining() if last_remaining() is not None else '—'} |",
        f"| Yeni tahmin | {len(new)} (yüksek güven: {sum(1 for p in new if p['guven'] >= 0.40)}) |",
        f"| Sonuçlanan tahmin | {len(resolved)} |",
        "",
        "**Bu haftanın sonuçları**",
        "",
        "| Seviye | Tutan | İsabet | Beklenen |",
        "|---|---|---|---|",
    ]
    for key, label in TIERS:
        ms = [m for m in resolved if tier_of(m["guven"]) == key]
        hits = sum(1 for m in ms if m["tuttu"])
        exp = sum(m["olasiliklar"][m["tahmin"]] for m in ms) / len(ms) if ms else None
        lines.append(f"| {label} | {hits}/{len(ms)} | {pct(hits / len(ms) if ms else None)} | {pct(exp)} |")
    lines += [
        "",
        "**Tüm zamanlar**",
        "",
        "| Seviye | Tutan | İsabet | Beklenen |",
        "|---|---|---|---|",
    ]
    for key, label in TIERS:
        s = record.get("guven_araligi_bazinda", {}).get(key, {})
        lines.append(f"| {label} | {s.get('tutan', 0)}/{s.get('toplam_tahmin', 0)} | "
                     f"{pct(s.get('isabet_orani'))} | {pct(s.get('beklenen_isabet'))} |")
    lines.append(f"| **Genel** | {record.get('tutan', 0)}/{record.get('toplam_tahmin', 0)} | "
                 f"{pct(record.get('isabet_orani'))} | {pct(record.get('beklenen_isabet'))} |")

    sp = record.get("sayi_isabeti") or {}
    lines += [
        "",
        "**Beklenen toplam sayı / fark (bilgi, tahmin değil)**",
        "",
        f"| Toplam: ortalama sapma | {sp.get('toplam_ort_sapma', '—')} sayı ({sp.get('toplam_mac', 0)} maç); "
        f"10 sayı içinde: {pct(sp.get('toplam_10_icinde'))} |",
        f"| Fark: ortalama sapma | {sp.get('fark_ort_sapma', '—')} sayı ({sp.get('fark_mac', 0)} maç) |",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------- GitHub API

def gh(method: str, path: str, **body):
    resp = requests.request(
        method,
        f"https://api.github.com/repos/{REPO}{path}",
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"},
        json=body or None,
        timeout=30,
    )
    if resp.status_code >= 400 and not (method == "POST" and path == "/labels" and resp.status_code == 422):
        raise RuntimeError(f"GitHub API {method} {path}: HTTP {resp.status_code} {resp.text[:200]}")
    return resp.json() if resp.content else None


def ensure_label(name: str, color: str, description: str) -> None:
    gh("POST", "/labels", name=name, color=color, description=description)  # varsa 422, sorun değil


def report_alerts(errors: list[str], warnings: list[str]) -> None:
    ensure_label(ALERT_LABEL, "d73a4a", "Günlük çalışmada sorun var")
    open_issues = gh("GET", f"/issues?labels={ALERT_LABEL}&state=open")
    if errors or warnings:
        body = [f"**{TODAY.isoformat()}** · [çalışma logu]({RUN_URL})", ""]
        if errors:
            body += ["**Hatalar**", *[f"- {e}" for e in errors], ""]
        if warnings:
            body += ["**Uyarılar**", *[f"- {w}" for w in warnings], ""]
        text = "\n".join(body)
        # Gün içinde birden çok çalışma olabilir: sorunlar bir öncekiyle aynıysa tekrar yazma (her yorum e-posta).
        problems = "\n".join(body[2:]).strip()
        if open_issues:
            issue = open_issues[0]
            last_page = max(1, -(-issue.get("comments", 0) // 100))
            comments = gh("GET", f"/issues/{issue['number']}/comments?per_page=100&page={last_page}") or []
            last_body = comments[-1]["body"] if comments else issue.get("body", "")
            if problems and problems in last_body:
                print(f"Aynı uyarı zaten bildirildi, tekrar yazılmadı: #{issue['number']}")
                return
            gh("POST", f"/issues/{issue['number']}/comments", body=f"@{OWNER}\n\n{text}")
            print(f"Açık uyarıya yorum eklendi: #{issue['number']}")
        else:
            title = "⚠️ Sistem uyarısı" + (" (hata)" if errors else "")
            issue = gh("POST", "/issues", title=title, labels=[ALERT_LABEL],
                       body=f"@{OWNER} günlük çalışmada dikkat edilmesi gereken bir durum var.\n\n{text}\n"
                            "Sorun giderildiğinde bu issue otomatik kapanır.")
            print(f"Uyarı açıldı: #{issue['number']}")
    else:
        for issue in open_issues or []:
            gh("POST", f"/issues/{issue['number']}/comments",
               body=f"✅ {TODAY.isoformat()}: sorun kalmadı, otomatik kapatılıyor.")
            gh("PATCH", f"/issues/{issue['number']}", state="closed", state_reason="completed")
            print(f"Uyarı kapatıldı: #{issue['number']}")


def post_weekly_summary(text: str) -> None:
    ensure_label(SUMMARY_LABEL, "0e8a16", "Haftalık otomatik özet")
    title = f"📊 Haftalık özet — {TODAY.isoformat()}"
    recent = gh("GET", f"/issues?labels={SUMMARY_LABEL}&state=all&per_page=5") or []
    if any(i["title"] == title for i in recent):
        print("Bu haftanın özeti zaten gönderilmiş")
        return
    issue = gh("POST", "/issues", title=title, labels=[SUMMARY_LABEL], body=f"@{OWNER}\n\n{text}")
    gh("PATCH", f"/issues/{issue['number']}", state="closed", state_reason="completed")
    print(f"Haftalık özet gönderildi: #{issue['number']}")


def main() -> int:
    cfg = read_json(ROOT / "config.json")
    errors, warnings = collect_problems(cfg)
    print("Hatalar:", *errors or ["yok"], sep="\n  ")
    print("Uyarılar:", *warnings or ["yok"], sep="\n  ")
    is_summary_day = TODAY.weekday() == cfg["izleme"]["haftalik_ozet_gunu"] or os.environ.get("FORCE_SUMMARY") == "1"
    summary = weekly_summary() if is_summary_day else None
    if summary:
        print("\n" + summary)

    if not (TOKEN and REPO):
        print("\nGITHUB_TOKEN yok: sadece rapor yazdırıldı.")
        return 0
    report_alerts(errors, warnings)
    if summary:
        post_weekly_summary(summary)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # bildirim hatası günlük işi başarısız saymasın ama logda görünsün
        print(f"::warning::Durum bildirimi gönderilemedi: {e}")
        sys.exit(0)
