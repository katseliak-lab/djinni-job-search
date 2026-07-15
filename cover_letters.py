#!/usr/bin/env python3
"""
Cover Letter Generator (Claude API)
===================================

Генерує персоналізований cover letter під кожну вакансію зі скором вище порога,
підставляючи назву компанії, роль і ключові вимоги (matched-ключі з твого стеку).

Працює у двох режимах:
  1. Як модуль — головний скрипт передає готові Job-об'єкти (з повним описом):
         from cover_letters import generate_for_jobs
         generate_for_jobs(jobs, min_score=40)
  2. Standalone — читає djinni_jobs.csv і генерує для рядків зі score >= порога:
         python cover_letters.py                 # усі New зі score >= COVER_LETTER_MIN_SCORE
         python cover_letters.py --status Applied # інший статус
         python cover_letters.py --min-score 60

Модель: claude-opus-4-8 (найкраща Opus-tier), адаптивне мислення.

Автентифікація (одне з):
  - змінна оточення ANTHROPIC_API_KEY=sk-ant-...
  - або `ant auth login` (SDK підхопить профіль автоматично)

Залежності:
    pip install anthropic
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from dataclasses import dataclass, field

try:
    import anthropic
except ImportError:
    anthropic = None

# Спробуємо перевикористати Job/скоринг із головного скрипта (для standalone-режиму).
try:
    from djinni_job_search import Job, normalize_url  # type: ignore
except ImportError:
    normalize_url = None

    @dataclass
    class Job:  # мінімальний дублікат, якщо головний скрипт недоступний
        title: str = ""
        company: str = ""
        url: str = ""
        description: str = ""
        salary: str = ""
        score: int = 0
        matched: list[str] = field(default_factory=list)
        status: str = "New"


# ---------------------------------------------------------------------------
# КОНФІГ
# ---------------------------------------------------------------------------
MODEL = "claude-opus-4-8"
MAX_TOKENS = 3000               # cover letter (~350 слів) + запас на adaptive thinking
COVER_LETTER_MIN_SCORE = 40     # генеруємо тільки для вакансій зі score >= цього
OUTPUT_DIR = "cover_letters"
CSV_PATH = "djinni_jobs.csv"
LANGUAGE = "English"            # "English" або "Ukrainian" — мова листа

# ⚠️ ЗАПОВНИ ПІД СЕБЕ. Це основа персоналізації — що точніше, то кращі листи.
PROFILE = {
    "name": "<ТВОЄ ІМʼЯ>",
    "headline": "AI Automation Engineer",
    "years_experience": "3",
    "summary": (
        "Будую AI/automation-рішення: n8n-воркфлоу, інтеграції Claude API та "
        "OpenAI, генеративний стек (ComfyUI, Stable Diffusion), голосові/TTS-"
        "пайплайни на ElevenLabs. Сильний бік — звʼязати кілька сервісів у "
        "надійний автоматизований процес без ручної роботи."
    ),
    "key_skills": [
        "n8n / workflow automation",
        "Claude API, prompt engineering, RAG",
        "ElevenLabs / TTS / voice pipelines",
        "ComfyUI, Stable Diffusion, video generation",
        "Python, API integrations",
    ],
    # За бажанням — посилання, які підставляться в підпис (порожні пропускаються).
    "portfolio": "",   # напр. "github.com/username"
    "email": "",       # напр. "you@example.com"
}


# ---------------------------------------------------------------------------
# ПОБУДОВА ПРОМПТА (чиста функція — легко тестувати без API)
# ---------------------------------------------------------------------------
def build_prompt(job: dict, profile: dict, language: str = LANGUAGE) -> tuple[str, str]:
    """Повертає (system, user) для запиту. job — dict із полями title/company/
    salary/description/matched."""

    skills = "\n".join(f"- {s}" for s in profile.get("key_skills", []))
    matched = job.get("matched") or []
    if isinstance(matched, str):
        matched = [m.strip() for m in matched.split(",") if m.strip()]
    matched_str = ", ".join(matched) if matched else "(не визначено)"

    system = (
        "You are an expert career writer who crafts concise, specific cover "
        "letters for tech roles. You write in the candidate's authentic voice: "
        "direct, confident, no clichés, no filler. You never invent experience "
        "the candidate doesn't have. You connect the candidate's real stack to "
        "the specific role and company. Output ONLY the cover letter body — no "
        "preamble, no 'Here is', no markdown headers, no placeholders in square "
        f"brackets. Write in {language}."
    )

    desc = (job.get("description") or "").strip()
    desc_block = f"\nJOB DESCRIPTION:\n{desc[:2000]}\n" if desc else ""

    user = f"""Write a cover letter for this application.

ROLE: {job.get('title', '')}
COMPANY: {job.get('company', '') or '(company not named in listing)'}
SALARY (if any): {job.get('salary', '') or 'n/a'}
KEY MATCHED REQUIREMENTS (candidate's stack that fits this role): {matched_str}
{desc_block}
CANDIDATE PROFILE:
- Name: {profile.get('name', '')}
- Headline: {profile.get('headline', '')}
- Experience: {profile.get('years_experience', '')} years
- Summary: {profile.get('summary', '')}
- Key skills:
{skills}

REQUIREMENTS FOR THE LETTER:
- 200–320 words, 3–4 short paragraphs.
- Open with a specific hook tied to THIS role/company — not "I am writing to apply".
- Reference 2–3 of the matched requirements above, showing concrete capability.
- Match tone to a technical AI/automation role: substance over buzzwords.
- End with a brief, confident closing and a sign-off with the candidate's name.
- If the company is not named, address it generically without inventing a name.
- Do NOT fabricate metrics, employers, or projects not implied by the profile."""

    return system, user


# ---------------------------------------------------------------------------
# ГЕНЕРАЦІЯ
# ---------------------------------------------------------------------------
def generate_cover_letter(client, job: dict, profile: dict,
                          language: str = LANGUAGE) -> str:
    system, user = build_prompt(job, profile, language)

    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        thinking={"type": "adaptive"},   # Claude сам вирішує глибину міркування
        system=system,
        messages=[{"role": "user", "content": user}],
    )

    if response.stop_reason == "refusal":
        raise RuntimeError("Модель відхилила запит (stop_reason=refusal).")

    # Беремо тільки текстові блоки (adaptive thinking додає порожні thinking-блоки).
    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise RuntimeError("Порожня відповідь від моделі.")
    return text


# ---------------------------------------------------------------------------
# ФАЙЛИ
# ---------------------------------------------------------------------------
def slugify(text: str, maxlen: int = 60) -> str:
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE).strip().lower()
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:maxlen].strip("-") or "job"


def save_letter(job: dict, letter: str, out_dir: str = OUTPUT_DIR) -> str:
    os.makedirs(out_dir, exist_ok=True)
    fname = f"{slugify(job.get('company') or 'company')}__{slugify(job.get('title'))}.md"
    path = os.path.join(out_dir, fname)
    header = (
        f"# {job.get('title', '')} — {job.get('company', '')}\n\n"
        f"**Score:** {job.get('score', '')}  |  **URL:** {job.get('url', '')}\n\n"
        f"---\n\n"
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(header + letter + "\n")
    return path


# ---------------------------------------------------------------------------
# ОРКЕСТРАЦІЯ
# ---------------------------------------------------------------------------
def _make_client():
    if anthropic is None:
        sys.exit("[!] Встанови залежність: pip install anthropic")
    try:
        return anthropic.Anthropic()
    except Exception as e:  # немає креденшелів тощо
        sys.exit(f"[!] Не вдалося ініціалізувати клієнт Anthropic: {e}\n"
                 "    Постав ANTHROPIC_API_KEY або зроби `ant auth login`.")


def generate_for_jobs(jobs, profile: dict = PROFILE, *,
                      min_score: int = COVER_LETTER_MIN_SCORE,
                      only_status: str | None = None,
                      language: str = LANGUAGE,
                      out_dir: str = OUTPUT_DIR) -> list[str]:
    """Генерує листи для переданих Job-обʼєктів (duck-typed dict або dataclass)."""
    client = _make_client()
    written: list[str] = []

    for job in jobs:
        j = job if isinstance(job, dict) else _job_to_dict(job)
        if j.get("score", 0) < min_score:
            continue
        if only_status and (j.get("status") or "").lower() != only_status.lower():
            continue

        title = j.get("title", "")
        print(f"  ✍️  {j.get('score'):>4}  {title[:55]}")
        try:
            letter = generate_cover_letter(client, j, profile, language)
            path = save_letter(j, letter, out_dir)
            written.append(path)
        except Exception as e:
            print(f"      [!] пропущено: {e}", file=sys.stderr)

    print(f"\n✓ Згенеровано {len(written)} листів у {out_dir}/")
    return written


def _job_to_dict(job) -> dict:
    return {
        "title": getattr(job, "title", ""),
        "company": getattr(job, "company", ""),
        "url": getattr(job, "url", ""),
        "description": getattr(job, "description", ""),
        "salary": getattr(job, "salary", ""),
        "score": getattr(job, "score", 0),
        "matched": getattr(job, "matched", []),
        "status": getattr(job, "status", "New"),
    }


def _load_jobs_from_csv(path: str) -> list[dict]:
    jobs: list[dict] = []
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                row["score"] = int(row.get("score") or 0)
                row["matched"] = [m.strip() for m in (row.get("matched") or "").split(",") if m.strip()]
                jobs.append(row)
    except FileNotFoundError:
        sys.exit(f"[!] Немає {path}. Спершу запусти djinni_job_search.py.")
    return jobs


def main() -> None:
    parser = argparse.ArgumentParser(description="Cover letter generator (Claude API)")
    parser.add_argument("--csv", default=CSV_PATH, help="джерело вакансій")
    parser.add_argument("--min-score", type=int, default=COVER_LETTER_MIN_SCORE)
    parser.add_argument("--status", default="New",
                        help="генерувати тільки для цього статусу (New/Applied/...); "
                             "порожнє = будь-який")
    parser.add_argument("--language", default=LANGUAGE, help="English / Ukrainian")
    parser.add_argument("--out", default=OUTPUT_DIR)
    args = parser.parse_args()

    if PROFILE["name"].startswith("<"):
        print("⚠️  Спершу заповни PROFILE (ім'я, досвід) у cover_letters.py.\n",
              file=sys.stderr)

    print("=== Cover Letter Generator ===\n")
    jobs = _load_jobs_from_csv(args.csv)
    generate_for_jobs(
        jobs,
        min_score=args.min_score,
        only_status=(args.status or None),
        language=args.language,
        out_dir=args.out,
    )


if __name__ == "__main__":
    main()
