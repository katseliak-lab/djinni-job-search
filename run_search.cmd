@echo off
REM Щоденний автозапуск пошуку Djinni — БЕЗ cover letters (жодного Claude API, 0 токенів).
cd /d D:\claude
set PYTHONIOENCODING=utf-8
if not exist logs mkdir logs
echo ==== %DATE% %TIME% ==== >> logs\search.log
"C:\Users\Aliv\AppData\Local\Programs\Python\Python312\python.exe" djinni_job_search.py >> logs\search.log 2>&1
