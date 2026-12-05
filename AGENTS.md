# WeatherAggregator

FastAPI weather API, Celery Beat/Worker, and Aetherial Studio admin UI.
Verify: `.venv/bin/python scripts/check_invariants.py && .venv/bin/pytest -q`

Judgments:
- Fetcher errors: quota/auth -> `mark_invalid` + retry; `requests.RequestException` -> never ban key.
- Never leak plaintext keys or `ADMIN_LOGIN_KEY`.
- Admin UI: keep dark CSS tokens and escape dynamic HTML values.
