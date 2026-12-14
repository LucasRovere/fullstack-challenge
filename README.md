# Ridgeline Quote Approvals

FastAPI + SQLite (SQLAlchemy 2.x) + Jinja2 service base. Python 3.9+.
Reference data is copied from `data/reporting_db/` CSVs into our own SQLite DB
(`quotes.db`, gitignored); the CSV export is never written to.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000/. Tables are created and seeded on startup (idempotent:
a table is loaded only if empty). To seed manually: `python -m app.seed`.
Delete `quotes.db` to reseed from scratch. Override the DB with `DATABASE_URL`.

## Test

```bash
pytest
```

Tests use an in-memory SQLite DB.

## Endpoints

- `GET /health`
- `GET /` - user picker, or home page when a user is selected (`/switch` clears the user)
- `GET /api/users`, `GET /api/me` (401 if none), `POST /api/session` `{"user_id": "U01"}`, `DELETE /api/session`

Phase 1 (queue, intake, duplicates, audit):

- `POST /api/drafts` (draft JSON as in `data/draft_quotes.json`; 201, 409 if the draft_id exists, 422 on bad refs),
  `POST /api/drafts/import-sample` (idempotent), `GET /api/drafts`, `GET /api/drafts/{id}`
- `GET /admin/queue` - jobs and drafts with statuses
- CLI: `python -m app.cli load-sample [--drain]`, `python -m app.cli drain`
- A background worker thread starts with the app (`WORKER_ENABLED`, `WORKER_POLL_SECONDS`). Business time comes from
  `APP_NOW` (default `2026-10-12T09:30:00-05:00`, empty = real time); job retry/backoff uses real wall time.
- `process_draft` currently only detects duplicates (same `rfq_id` + same lines, other draft created within the previous
  24h, inclusive) and marks drafts `processed`/`duplicate`. Phase 2 extends `DRAFT_PIPELINE` in `app/handlers.py`.
- `audit_events` is append-only (SQLite triggers abort UPDATE/DELETE).

Current user is kept in the `user_id` cookie (no authentication). Use the
`get_current_user` / `get_current_user_optional` dependencies from `app/deps.py`.
