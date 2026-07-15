# Djinni Job Search Automation

Автоматичний пошук вакансій на [Djinni](https://djinni.co) під мій стек, зі скорингом і трекером у Google Sheets. Працює щодня у хмарі через GitHub Actions.

## Як це працює

```
Djinni (RSS)  →  Скоринг  →  Google Sheets (трекер)  →  [ручне] Cover letter
```

- **`djinni_job_search.py`** — тягне вакансії з RSS-фіду Djinni, скорить під профіль (n8n, Claude API, ElevenLabs, TTS, ComfyUI, automation) з штрафами за senior/PhD/6+ років, дедуплікує за URL, пише в CSV та (з `--sheets`) у Google Sheets з кольоровим оформленням.
- **`cover_letters.py`** — генерує персональні cover letter через Claude API (запускається вручну, окремо).

## Локальний запуск

```bash
pip install -r requirements.txt
python djinni_job_search.py            # CSV
python djinni_job_search.py --sheets   # + Google Sheets
python cover_letters.py --min-score 60 # cover letters (потрібен ANTHROPIC_API_KEY)
```

## Запуск у хмарі (GitHub Actions)

Workflow [`.github/workflows/djinni.yml`](.github/workflows/djinni.yml) запускається щодня о 06:00 UTC (≈09:00 Київ) і вручну зі вкладки **Actions**.

Потрібен один секрет у **Settings → Secrets and variables → Actions**:

| Секрет | Значення |
|---|---|
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Повний вміст `service_account.json` (ключ Google-сервіс-акаунта) |

Google-таблиця має називатись `Djinni Job Tracker` і бути розшареною (Editor) на email сервіс-акаунта.

> `service_account.json` та інші секрети **не** зберігаються в репозиторії (див. `.gitignore`).

## Налаштування

Все вгорі файлів: `SEARCH_QUERIES`, `SCORING_WEIGHTS`, `MIN_SCORE` у `djinni_job_search.py`; `PROFILE` у `cover_letters.py`.
