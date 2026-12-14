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
- `process_draft` detects duplicates (same `rfq_id` + same lines, other draft created within the previous
  24h, inclusive), runs `DRAFT_PIPELINE` (`app/handlers.py`) for the rest and marks drafts `processed`/`duplicate`.
- `audit_events` is append-only (SQLite triggers abort UPDATE/DELETE).

Phase 2 (pricing and stock):

- `app/pricing.py` (pure Decimal functions: contract lookup, line pricing, totals, effective discount),
  `app/stock_client.py` (httpx; batch endpoint in chunks of 50; 3 attempts honouring `retry_after_seconds`; injectable
  `sleep`; `unavailable` when exhausted; `set_stock_client()` swaps the client), `app/flags.py` (all flag codes;
  `sync_flags` is idempotent: resolved flags stay resolved, gone conditions auto-clear as `condition_cleared`),
  `app/quoting.py` (pipeline step: quote + lines + totals + flags, status `processing`, audits `quote.created`,
  `quote.priced`, `flag.raised`). `manual_price` and `no_available_approver` are defined but raised in later phases.
- The worker talks to `STOCK_API_URL` (default `http://localhost:8080`); run the mock with
  `MOCK_FAILURE_RATE=0 python data/mock_stock_api.py`. Staleness (24h stock, 36h export) uses business time (`APP_NOW`).
- `GET /quotes` - quotes with totals, effective discount and open flag count. Tests never touch the network
  (autouse fixture injects a fixture-backed stock fake).

Phase 3 (approval routing):

- `app/rules.json` (versioned thresholds and roles) + `app/rules.py` loader; quotes store `rules_version` and `approval_level`.
- `app/routing.py`: `approval_level` (eff > 25 -> `vp_sales`; eff > 15 or net >= 25000 -> `regional_manager` of the customer's
  region; else specialist), OOO backup chain (`resolve_available`; stops on cycle/missing backup and raises the open
  quote-level flag `no_available_approver`, keeping `assigned_to` = original), and `route_quote(db, quote, actor_id)`.
- Steps: 0 `specialist_review` (only with open flags, assigned to the draft's `prepared_by`; quote `pending_review`),
  else 1 `manager_approval` (if needed) and 2 `specialist_signoff`; first step `pending`, others `waiting`.
  `route_quote` is re-runnable: non-final steps become `superseded`. Audit: `quote.routed`, `step.created`, `step.superseded`.
- `DRAFT_PIPELINE` now ends with `route_quote_step`; `/quotes` shows approval level, current assignee and steps.

Phase 4 (review and approve):

- `app/review.py` services, each in one transaction (the router commits), audited with before/after of changed fields,
  checking `quote.version` (atomic compare-and-bump; mismatch -> 409): `resolve_flag`, `edit_line`, `complete_review`,
  `approve_step`, `reject_step`. Only the step's `assigned_to` may act (403); approved/rejected quotes are read-only (409).
  Specialists edit lines at step 0 or 2 (managers cannot); an edit at step 2 re-prices, re-syncs flags and re-routes.
- Flag resolutions: `confirmed` (note required), `backorder`, `accepted`, `remove` (line removed), `substitute`
  (new part number: re-priced, stock re-checked; reopened if the new part has the same problem).
- Manual price (`unit_price` on a line): `price_source=manual`, flag `manual_price`. A price change needs a different
  person's approval (rule 2), so it does not block step 0 but forces step 1 to at least `regional_manager`.
- API: `GET /api/quotes`, `GET /api/quotes/{id}`, `GET /api/quotes/{id}/audit`, `POST .../flags/{flag_id}/resolve`,
  `PATCH .../lines/{line_id}`, `POST .../steps/{step_id}/approve|reject|complete-review`. Mutating bodies include
  `version`; they use the cookie user (401 without one). Errors: 403, 404, 409, 422.
- UI: `/inbox` (landing page after picking a user; nav shows the count), `/quotes` (links to detail), `/quotes/{id}`
  (lines, flags with resolve forms, line edit forms, steps, approve/reject/complete-review forms for the assignee, audit
  timeline in America/Chicago). Forms POST then 303; errors render on the page with the HTTP status.

Current user is kept in the `user_id` cookie (no authentication). Use the
`get_current_user` / `get_current_user_optional` dependencies from `app/deps.py`.
