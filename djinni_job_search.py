#!/usr/bin/env python3
"""
Djinni Job Search Automation
============================

Збирає вакансії з Djinni через RSS-фід (djinni.co/jobs/rss/), скорить їх
під твій профіль (n8n, Claude API, ElevenLabs, TTS, ComfyUI, automation,
generative stack) і пише результат у CSV та (опційно) Google Sheets з
дедуплікацією за URL і колонкою Status для трекінгу відгуків.

ЧОМУ RSS, А НЕ API:
    Djinni не має публічного API для кандидатів. API існує тільки для
    роботодавців (доступ вручну через magic@djinni.co). RSS-фід офіційно
    віддається платформою і стабільніший за парсинг HTML, тому він тут
    основне джерело. HTML лишений як fallback (parse_html_fallback).

ЗАКОННІСТЬ / ЕТИКА:
    Особисте використання — ок. Але поважай rate limits: реальний
    User-Agent, паузи між запитами (REQUEST_DELAY), не гати частіше
    ніж раз на кілька годин.

Залежності:
    pip install feedparser requests gspread google-auth

Запуск:
    python djinni_job_search.py            # збере і запише в djinni_jobs.csv
    python djinni_job_search.py --sheets   # + синхронізація в Google Sheets
"""

from __future__ import annotations

import argparse
import csv
import html
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests

try:
    import feedparser
except ImportError:
    feedparser = None

# Консоль Windows часто в cp1251 — примусово переводимо stdout/stderr у UTF-8,
# інакше print() кирилиці або символів на кшталт → падає з UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


# ---------------------------------------------------------------------------
# КОНФІГ — крути під себе
# ---------------------------------------------------------------------------

# Ролі/ключові слова, за якими шукаємо. Кожен елемент = окремий RSS-запит.
SEARCH_QUERIES = [
    "AI automation",
    "n8n",
    "prompt engineer",
    "generative AI",
    "automation engineer",
]

# Фільтри Djinni через URL query-параметри (застосовуються до кожного запиту).
# Значення відповідають тим, що Djinni кладе в URL на djinni.co/jobs/.
DJINNI_FILTERS = {
    "primary_keyword": "",     # заповнюється з SEARCH_QUERIES на льоту
    "exp_level": "",           # "" = будь-який; "no_exp","1y","2y","3y","5y"
    "english_level": "",       # "no_english","basic","pre","intermediate",...
    "employment": "remote",    # "remote" / "office" / "" (будь-який)
    "region": "",              # напр. "UKR", "EUROPE" — або порожньо
}

RSS_BASE = "https://djinni.co/jobs/rss/"
HTML_BASE = "https://djinni.co/jobs/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REQUEST_DELAY = 3.0   # секунди паузи між запитами до Djinni
REQUEST_TIMEOUT = 20

CSV_PATH = "djinni_jobs.csv"

# Мінімальний скор, нижче якого вакансію не пишемо взагалі.
MIN_SCORE = 5


# ---------------------------------------------------------------------------
# СКОРИНГ — під технічний AI/automation профіль
# ---------------------------------------------------------------------------
# Позитивні ваги: збіг ключа в title/description додає бали (title × 2).
SCORING_WEIGHTS = {
    # Ядро стеку — найвищі ваги
    "n8n": 15,
    "claude": 12,
    "claude api": 14,
    "anthropic": 10,
    "elevenlabs": 14,
    "eleven labs": 14,
    "tts": 10,
    "text-to-speech": 10,
    "comfyui": 12,
    "comfy ui": 12,
    "automation": 10,
    "workflow automation": 12,
    # AI/LLM загальне
    "generative": 8,
    "genai": 8,
    "llm": 8,
    "prompt": 8,
    "rag": 7,
    "openai": 6,
    "gpt": 5,
    "langchain": 6,
    "agent": 6,
    "ai integration": 9,
    # Суміжне корисне
    "python": 5,
    "api integration": 6,
    "no-code": 7,
    "low-code": 7,
    "make.com": 8,
    "zapier": 6,
    "voice": 6,
    "video generation": 8,
    "stable diffusion": 8,
}

# Негативні маркери — те, що не наш профіль.
PENALTY_WEIGHTS = {
    "sales": -15,
    "sales manager": -20,
    "account manager": -12,
    "recruiter": -12,
    "accountant": -15,
    "6+ years": -10,
    "7+ years": -12,
    "8+ years": -14,
    "10+ years": -16,
    "phd": -10,
    "ph.d": -10,
    "senior": -6,
    "lead": -5,
    "principal": -8,
    "staff engineer": -8,
    "tech lead": -6,
}

# Жорсткі сеньйор-маркери: якщо в тексті є хоч один — усі активні штрафи
# множаться на цей коефіцієнт (щоб позитивні ключі не «перебивали» seniority).
HARD_SENIOR_MARKERS = [
    "6+ years", "7+ years", "8+ years", "10+ years",
    "phd", "ph.d", "principal", "staff engineer",
]
HARD_SENIOR_MULTIPLIER = 3.0


# ---------------------------------------------------------------------------
# МОДЕЛЬ ДАНИХ
# ---------------------------------------------------------------------------
@dataclass
class Job:
    title: str
    company: str
    url: str
    description: str = ""
    salary: str = ""
    published: str = ""
    score: int = 0
    matched: list[str] = field(default_factory=list)
    status: str = "New"          # New / Applied / Interview / Rejected
    found_at: str = ""

    def key(self) -> str:
        """Ключ дедуплікації — нормалізований URL."""
        return normalize_url(self.url)


# ---------------------------------------------------------------------------
# ХЕЛПЕРИ
# ---------------------------------------------------------------------------
def normalize_url(url: str) -> str:
    """Прибирає query/фрагмент і трейлінг-слеш, щоб один і той самий
    оффер з різними utm-мітками не дублювався."""
    if not url:
        return ""
    url = url.split("?")[0].split("#")[0]
    return url.rstrip("/").lower()


def clean_text(raw: str) -> str:
    """HTML-теги геть, entities декодуємо, зайві пробіли стискаємо."""
    if not raw:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def build_rss_url(query: str) -> str:
    params = {k: v for k, v in DJINNI_FILTERS.items() if v}
    params["primary_keyword"] = query
    return f"{RSS_BASE}?{urlencode(params)}"


def build_html_url(query: str) -> str:
    params = {k: v for k, v in DJINNI_FILTERS.items() if v}
    params["primary_keyword"] = query
    return f"{HTML_BASE}?{urlencode(params)}"


def extract_salary(text: str) -> str:
    """Витягує згадку зарплати ($3000, $2000-4000, 3000 USD тощо)."""
    m = re.search(r"\$\s?\d[\d\s,–-]*\d?(?:\s?(?:k|К|usd|USD))?", text)
    if m:
        return m.group(0).strip()
    m = re.search(r"\d[\d\s,]*\s?(?:usd|USD|грн|EUR|€)", text)
    return m.group(0).strip() if m else ""


# ---------------------------------------------------------------------------
# СКОРИНГ
# ---------------------------------------------------------------------------
def score_job(job: Job) -> Job:
    title = job.title.lower()
    desc = job.description.lower()
    blob = f"{title} {desc}"

    score = 0.0
    matched: list[str] = []

    # Позитив: title важить удвічі проти опису.
    for key, weight in SCORING_WEIGHTS.items():
        in_title = key in title
        in_desc = key in desc
        if in_title:
            score += weight * 2
            matched.append(key)
        elif in_desc:
            score += weight
            matched.append(key)

    # Штрафи + перевірка жорстких сеньйор-маркерів.
    hard_senior = any(m in blob for m in HARD_SENIOR_MARKERS)
    penalty = 0.0
    for key, weight in PENALTY_WEIGHTS.items():
        if key in blob:
            penalty += weight
    if hard_senior:
        penalty *= HARD_SENIOR_MULTIPLIER

    score += penalty

    job.score = int(round(score))
    job.matched = matched
    return job


# ---------------------------------------------------------------------------
# ПАРСЕРИ
# ---------------------------------------------------------------------------
def fetch(url: str) -> str | None:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    try:
        resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        if resp.status_code == 200:
            return resp.text
        print(f"  [!] {resp.status_code} для {url}", file=sys.stderr)
    except requests.RequestException as e:
        print(f"  [!] помилка запиту {url}: {e}", file=sys.stderr)
    return None


def parse_rss(query: str) -> list[Job]:
    """Основне джерело: RSS-фід Djinni."""
    if feedparser is None:
        print("  [!] feedparser не встановлено — RSS недоступний", file=sys.stderr)
        return []

    url = build_rss_url(query)
    print(f"  RSS: {url}")
    raw = fetch(url)
    if not raw:
        return []

    feed = feedparser.parse(raw)
    now = datetime.now(timezone.utc).isoformat()
    jobs: list[Job] = []

    for entry in feed.entries:
        title = clean_text(entry.get("title", ""))
        # Djinni кладе компанію в title як "Role at Company" або в author.
        company = clean_text(entry.get("author", ""))
        if not company and " at " in title:
            company = title.split(" at ")[-1].strip()
        description = clean_text(entry.get("summary", ""))
        link = entry.get("link", "")

        jobs.append(Job(
            title=title,
            company=company,
            url=link,
            description=description,
            salary=extract_salary(description),
            published=entry.get("published", ""),
            found_at=now,
        ))
    print(f"    → {len(jobs)} вакансій")
    return jobs


def parse_html_fallback(query: str) -> list[Job]:
    """Fallback: грубий парс HTML-сторінки, якщо RSS порожній/недоступний.
    Селектори Djinni час від часу міняються — тут навмисно консервативно:
    витягуємо посилання на /jobs/<id>-.../ і текст навколо них."""
    url = build_html_url(query)
    print(f"  HTML fallback: {url}")
    raw = fetch(url)
    if not raw:
        return []

    now = datetime.now(timezone.utc).isoformat()
    jobs: list[Job] = []
    seen: set[str] = set()

    # Посилання виду /jobs/123456-role-name/
    for m in re.finditer(r'href="(/jobs/\d+[^"]*)"[^>]*>(.*?)</a>', raw, re.S):
        href, inner = m.group(1), clean_text(m.group(2))
        full = "https://djinni.co" + href
        k = normalize_url(full)
        if not inner or k in seen:
            continue
        seen.add(k)
        jobs.append(Job(
            title=inner,
            company="",
            url=full,
            description="",
            found_at=now,
        ))
    print(f"    → {len(jobs)} вакансій (HTML)")
    return jobs


def collect_jobs() -> list[Job]:
    """Проходить усі запити, дедуплікує за URL, скорить, фільтрує за MIN_SCORE."""
    all_jobs: dict[str, Job] = {}

    for i, query in enumerate(SEARCH_QUERIES):
        print(f"[{i+1}/{len(SEARCH_QUERIES)}] '{query}'")
        jobs = parse_rss(query)
        if not jobs:
            jobs = parse_html_fallback(query)

        for job in jobs:
            k = job.key()
            if not k:
                continue
            if k in all_jobs:
                # Уже бачили — лишаємо той запис, у якого багатший опис.
                if len(job.description) > len(all_jobs[k].description):
                    all_jobs[k] = job
            else:
                all_jobs[k] = job

        if i < len(SEARCH_QUERIES) - 1:
            time.sleep(REQUEST_DELAY)

    scored = [score_job(j) for j in all_jobs.values()]
    scored = [j for j in scored if j.score >= MIN_SCORE]
    scored.sort(key=lambda j: j.score, reverse=True)
    return scored


# ---------------------------------------------------------------------------
# ВИХІД: CSV
# ---------------------------------------------------------------------------
CSV_COLUMNS = ["score", "title", "company", "salary", "status",
               "url", "matched", "published", "found_at"]


def load_existing_csv(path: str) -> dict[str, dict]:
    """Читає наявний CSV, щоб зберегти вручну виставлені Status при перезаписі."""
    existing: dict[str, dict] = {}
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                existing[normalize_url(row.get("url", ""))] = row
    except FileNotFoundError:
        pass
    return existing


def write_csv(jobs: list[Job], path: str = CSV_PATH) -> None:
    existing = load_existing_csv(path)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for job in jobs:
            row = asdict(job)
            # Зберігаємо вручну проставлений статус зі старого файлу.
            prev = existing.get(job.key())
            if prev and prev.get("status"):
                row["status"] = prev["status"]
            row["matched"] = ", ".join(job.matched)
            writer.writerow({c: row.get(c, "") for c in CSV_COLUMNS})
    print(f"\n✓ Записано {len(jobs)} вакансій у {path}")


# ---------------------------------------------------------------------------
# ВИХІД: Google Sheets (опційно)
# ---------------------------------------------------------------------------
def sync_to_sheets(jobs: list[Job], sheet_name: str = "Djinni Job Tracker") -> None:
    """
    Пише в Google Sheets з дедуплікацією за URL. Наявні рядки не чіпає
    (зберігає Status), нові — додає.

    НАЛАШТУВАННЯ (одноразово, ~10 хв):
      1. console.cloud.google.com → новий проєкт.
      2. Увімкни Google Sheets API і Google Drive API.
      3. Створи Service Account → ключ JSON → збережи як service_account.json
         поруч зі скриптом.
      4. Створи Google Sheet з назвою sheet_name і розшар його на email
         сервіс-акаунта (client_email з JSON) з правом Editor.
    """
    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError:
        print("[!] Встанови: pip install gspread google-auth", file=sys.stderr)
        return

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    try:
        creds = Credentials.from_service_account_file(
            "service_account.json", scopes=scopes)
        client = gspread.authorize(creds)
    except FileNotFoundError:
        print("[!] Немає service_account.json — див. інструкцію в sync_to_sheets()",
              file=sys.stderr)
        return

    try:
        sh = client.open(sheet_name).sheet1
    except gspread.SpreadsheetNotFound:
        print(f"[!] Не знайдено таблицю '{sheet_name}'. Створи її і розшар "
              f"на сервіс-акаунт.", file=sys.stderr)
        return

    header = ["Score", "Title", "Company", "Salary", "Status",
              "URL", "Matched", "Published", "Found"]
    existing = sh.get_all_values()

    # Зберігаємо все, що вже є в таблиці (разом із вручну проставленими статусами):
    # беремо будь-який рядок, де в колонці URL є посилання на Djinni — тож не
    # залежимо від того, чи шапка на місці (самолікує зламаний стан).
    merged: dict[str, list] = {}
    for r in existing:
        if len(r) > 5 and "djinni.co/jobs" in (r[5] or ""):
            merged[normalize_url(r[5])] = (list(r) + [""] * len(header))[:len(header)]

    # Додаємо нові вакансії цього прогону; наявні не чіпаємо (зберігаємо статус).
    added = 0
    for job in jobs:
        k = job.key()
        if k in merged:
            continue
        merged[k] = [job.score, job.title, job.company, job.salary, job.status,
                     job.url, ", ".join(job.matched), job.published, job.found_at]
        added += 1

    def _score_key(row):
        try:
            return int(row[0])
        except (ValueError, TypeError):
            return -10 ** 9

    all_rows = sorted(merged.values(), key=_score_key, reverse=True)

    # Повний перезапис одним запитом: шапка завжди в рядку 1, колонки рівні.
    sh.clear()
    sh.batch_update([{"range": "A1", "values": [header] + all_rows}],
                    value_input_option="USER_ENTERED")
    print(f"✓ Google Sheets: +{added} нових (усього {len(all_rows)})")

    # Оформлення — не критичне: якщо впаде, дані вже записані.
    try:
        style_sheet(sh)
        print("✓ Оформлення застосовано")
    except Exception as e:
        print(f"[!] Оформлення пропущено: {e}", file=sys.stderr)


def _rgb(hex_color: str) -> dict:
    """'#2C3E50' → {'red':.., 'green':.., 'blue':..} у форматі Sheets API (0–1)."""
    h = hex_color.lstrip("#")
    return {"red": int(h[0:2], 16) / 255,
            "green": int(h[2:4], 16) / 255,
            "blue": int(h[4:6], 16) / 255}


# Ширини колонок (px) у порядку header: Score, Title, Company, Salary,
# Status, URL, Matched, Published, Found.
_COL_WIDTHS = [60, 300, 160, 110, 100, 230, 320, 150, 160]

# Кольори плашок за статусом.
_STATUS_COLORS = {
    "New":       "#FFF3CD",   # тепло-жовтий
    "Applied":   "#CFE2FF",   # блакитний
    "Interview": "#D1E7DD",   # зелений
    "Rejected":  "#F8D7DA",   # червонуватий
}


def style_sheet(sh) -> None:
    """Застосовує оформлення до аркуша. Ідемпотентно: спершу знімає старі
    conditional-format правила та banding, потім накладає свіжі."""
    spreadsheet = sh.spreadsheet
    sheet_id = sh.id

    # 1. Дізнаємось, що вже накладено (щоб не плодити дублі при повторних прогонах).
    meta = spreadsheet.fetch_sheet_metadata()
    this = next(s for s in meta["sheets"] if s["properties"]["sheetId"] == sheet_id)
    n_cond = len(this.get("conditionalFormats", []))
    banded_ids = [b["bandedRangeId"] for b in this.get("bandedRanges", [])]

    requests: list[dict] = []

    # Прибрати старі conditional-format правила (з кінця, щоб індекси не зʼїхали).
    for i in range(n_cond - 1, -1, -1):
        requests.append({"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": i}})
    # Прибрати старий banding.
    for bid in banded_ids:
        requests.append({"deleteBanding": {"bandedRangeId": bid}})

    # 2. Закріпити шапку.
    requests.append({"updateSheetProperties": {
        "properties": {"sheetId": sheet_id,
                       "gridProperties": {"frozenRowCount": 1}},
        "fields": "gridProperties.frozenRowCount"}})

    # 3. Стиль шапки: темний фон, білий жирний текст, по центру.
    requests.append({"repeatCell": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
        "cell": {"userEnteredFormat": {
            "backgroundColor": _rgb("#2C3E50"),
            "horizontalAlignment": "CENTER",
            "verticalAlignment": "MIDDLE",
            "textFormat": {"foregroundColor": _rgb("#FFFFFF"),
                           "bold": True, "fontSize": 11}}},
        "fields": "userEnteredFormat(backgroundColor,horizontalAlignment,"
                  "verticalAlignment,textFormat)"}})

    # 4. Ширини колонок.
    for idx, width in enumerate(_COL_WIDTHS):
        requests.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                      "startIndex": idx, "endIndex": idx + 1},
            "properties": {"pixelSize": width}, "fields": "pixelSize"}})

    # 5. Перенос тексту у Title(1) та Matched(6); Score(0) — по центру.
    for col in (1, 6):
        requests.append({"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 1,
                      "startColumnIndex": col, "endColumnIndex": col + 1},
            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
            "fields": "userEnteredFormat.wrapStrategy"}})
    requests.append({"repeatCell": {
        "range": {"sheetId": sheet_id, "startRowIndex": 1,
                  "startColumnIndex": 0, "endColumnIndex": 1},
        "cell": {"userEnteredFormat": {"horizontalAlignment": "CENTER"}},
        "fields": "userEnteredFormat.horizontalAlignment"}})

    # 6. Смугастий фон рядків (banding) під шапку.
    requests.append({"addBanding": {"bandedRange": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0,
                  "startColumnIndex": 0, "endColumnIndex": len(_COL_WIDTHS)},
        "rowProperties": {
            "headerColor": _rgb("#2C3E50"),
            "firstBandColor": _rgb("#FFFFFF"),
            "secondBandColor": _rgb("#F2F6FA")}}}})

    # 7. Градієнт за балом (колонка Score, A2:A) — червоний→жовтий→зелений.
    requests.append({"addConditionalFormatRule": {"index": 0, "rule": {
        "ranges": [{"sheetId": sheet_id, "startRowIndex": 1,
                    "startColumnIndex": 0, "endColumnIndex": 1}],
        "gradientRule": {
            "minpoint": {"type": "NUMBER", "value": "0", "color": _rgb("#F8696B")},
            "midpoint": {"type": "NUMBER", "value": "40", "color": _rgb("#FFEB84")},
            "maxpoint": {"type": "NUMBER", "value": "90", "color": _rgb("#63BE7B")}}}}})

    # 8. Плашки за статусом (колонка Status, E2:E).
    for i, (status, color) in enumerate(_STATUS_COLORS.items(), start=1):
        requests.append({"addConditionalFormatRule": {"index": i, "rule": {
            "ranges": [{"sheetId": sheet_id, "startRowIndex": 1,
                        "startColumnIndex": 4, "endColumnIndex": 5}],
            "booleanRule": {
                "condition": {"type": "TEXT_EQ",
                              "values": [{"userEnteredValue": status}]},
                "format": {"backgroundColor": _rgb(color)}}}}})

    # 9. Базовий фільтр на всю таблицю.
    requests.append({"setBasicFilter": {"filter": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0,
                  "startColumnIndex": 0, "endColumnIndex": len(_COL_WIDTHS)}}}})

    spreadsheet.batch_update({"requests": requests})


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="Djinni job search + scoring")
    parser.add_argument("--sheets", action="store_true",
                        help="синхронізувати в Google Sheets")
    parser.add_argument("--csv", default=CSV_PATH, help="шлях до CSV-виходу")
    parser.add_argument("--cover-letters", action="store_true",
                        help="згенерувати cover letter для топових вакансій (Claude API)")
    parser.add_argument("--cover-min-score", type=int, default=40,
                        help="поріг скору для генерації cover letter")
    args = parser.parse_args()

    print("=== Djinni Job Search ===\n")
    jobs = collect_jobs()

    if not jobs:
        print("\nНічого не знайдено (можливо, Djinni повернув 403 або порожньо).")
        return

    print(f"\nТоп-{min(10, len(jobs))}:")
    for job in jobs[:10]:
        print(f"  {job.score:>4}  {job.title[:60]:<60}  {job.salary}")

    write_csv(jobs, args.csv)

    if args.sheets:
        sync_to_sheets(jobs)

    if args.cover_letters:
        try:
            from cover_letters import generate_for_jobs, PROFILE
        except ImportError:
            print("[!] cover_letters.py не знайдено поруч.", file=sys.stderr)
            return
        print("\n=== Генерація cover letters ===")
        generate_for_jobs(jobs, PROFILE, min_score=args.cover_min_score)


if __name__ == "__main__":
    main()
