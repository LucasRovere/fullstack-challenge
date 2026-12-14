# Implementation Plan: Ridgeline Quote Approvals

Source of truth for all phases. Domain rules: `data/approval_rules.md`. Stock API: `data/stock_api.md`.
Never modify anything under `data/`. Never write to SAP or the reporting export (our SQLite copy is ours).

## Global conventions

- Python **3.9.6**: `Optional[...]`, `List[...]`, no `X | Y`, no `match`.
- FastAPI + SQLAlchemy 2.x (sync) + SQLite + Jinja2. Schema via `Base.metadata.create_all` (no Alembic). Reset = delete `quotes.db`.
- Money: `Decimal` everywhere, never float. Line totals rounded to cents with `ROUND_HALF_UP`. Percentages stored as Decimal percent (e.g. `18.2000`).
- Datetimes stored naive UTC (matches existing `ReferenceDataMeta`). Display in America/Chicago.
- **Clock**: injectable `app/clock.py` with `now()`; default fixed `2026-10-12T09:30:00-05:00` via setting `APP_NOW` (empty string = real time). "Today" = date of `now()` in America/Chicago.
- Settings in `app/config.py` (env vars): `DATABASE_URL`, `APP_NOW`, `STOCK_API_URL` (default `http://localhost:8080`), `WORKER_ENABLED` (default true), `WORKER_POLL_SECONDS`.
- Every state change writes an `audit_events` row **in the same transaction**. Worker actor = `"system"`.
- Tests: pytest, in-memory/temp SQLite, no network (stock client faked with `httpx.MockTransport` or a fake class backed by `data/stock_fixture.json`).
- Each phase: all tests green, README updated, one commit on `main`, pushed.

## Approval workflow (decided)

```
received -> processing -> [pending_review] -> pending_approval -> pending_signoff -> approved
                          (step 0, only if        (step 1, only if      (step 2, always)
                           open flags)             manager/VP needed)
any reject -> rejected
```

- **Step 0 `specialist_review`**: only when the quote has open flags (rules 8-10 + others below). Assigned to draft `prepared_by` (OOO -> backup chain). Specialist resolves every flag; then routing runs.
- **Step 1 `manager_approval`**: regional manager of customer region or VP Sales per rules. Skipped when specialist-only.
- **Step 2 `specialist_signoff`**: always. Assigned to `prepared_by` (OOO -> backup chain).
- Editing price/quantity/part/removing a line at step 1 or 2 (specialist only, at step 2): all non-final steps become `superseded`, quote re-priced, flags re-evaluated, routing re-run (may go back to step 0 or 1).
- Only the step's `assigned_to` user may act on it. Reject requires a comment.

## Business rules (precise)

- **Pricing** (per line): contract price for (customer, part) valid today (`valid_from <= today <= valid_to`) -> `price_source=contract`; else list price. If a contract row exists for the pair but all are expired (`valid_to < today`) -> list price + flag `expired_contract`. Future-dated contracts: ignore, no flag.
- Discount: `net_unit = unit_price * (1 - proposed_discount_pct/100)`. `line_net_total = round(qty * net_unit)`; `line_list_total = round(qty * list_price)`.
- `effective_discount_pct = (1 - net_total / list_total) * 100`, over non-removed lines.
- **Routing** (thresholds in `app/rules.json`, versioned, quote stores `rules_version`):
  - eff > 25 -> `vp_sales`
  - eff > 15, or `net_total >= 25000` -> `regional_manager` (role regional_manager, region = customer region)
  - else -> specialist only. Boundaries: exactly 15 -> specialist only; exactly 25 -> manager.
- **OOO**: user is out if `out_of_office_from <= today <= out_of_office_to`. Follow `backup_approver_id` chain until someone available; stop on cycle or missing backup -> flag `no_available_approver` (quote-level) and leave step unassigned to the original. `routing_reason` records the chain, e.g. `discount 18.20% > 15%; U02 OOO -> U04`.
- **Flags** (`quote_flags.code`):
  - `low_confidence`: `extraction_confidence < 0.85`.
  - `out_of_stock`: all warehouses 0. `part_not_found`: stock API 404 or part missing from `products`.
  - `stale_stock`: stock `as_of` older than 24h vs now. `stale_export`: `reference_data_meta.exported_at` older than 36h vs now (quote-level).
  - `stock_unavailable`: stock API still failing after 3 attempts (honour `retry_after_seconds`; sleep injectable). Processing continues with the flag.
  - `discontinued`: product status `discontinued`; detail includes `replaced_by`. Never auto-substitute.
  - `expired_contract` (see pricing). `manual_price`: a person set a price (`price_source=manual`).
  - **Manual price rule (rule 2)**: any non-removed line with `price_source=manual` forces step 1 to at least `regional_manager`, so a different person approves the price change. `manual_price` and `no_available_approver` do not trigger or block step 0.
- Flag resolutions: `confirmed` (data ok / accept as-is), `backorder`, `substitute` (part number change -> re-price + re-check stock), `remove` (line `removed=true`), `accepted` (keep list price). Resolution requires a note for `confirmed`.
- **Duplicates**: same `rfq_id` and same `lines_hash` (sha256 of lines normalised to sorted `(part_number, quantity, unit)`) as another draft whose `created_at` is within 24h before this one -> draft `status=duplicate`, `duplicate_of` set, no quote, no approval request, audit `draft.duplicate`.

## Schema (new tables; existing reference tables unchanged except composite index `contract_prices(customer_id, part_number)`)

- `jobs`: id, queue, job_type, payload JSON, status (`queued|processing|done|failed|dead`), attempts, max_attempts (3), available_at, locked_at, locked_by, last_error, created_at, updated_at. Index `(queue, status, available_at)`.
- `drafts`: id (draft_id PK), rfq_id (idx), customer_id FK, prepared_by FK users, proposed_discount_pct, created_at, received_at, lines_hash, raw_json, status (`received|processed|duplicate|failed`), duplicate_of FK drafts. Index `(rfq_id, lines_hash)`.
- `quotes`: id, draft_id FK unique, rfq_id, customer_id, prepared_by, status (`processing|pending_review|pending_approval|pending_signoff|approved|rejected`), proposed_discount_pct, list_total, net_total, effective_discount_pct, approval_level (`specialist|regional_manager|vp_sales`), rules_version, reference_exported_at, version (optimistic lock), created_at, updated_at.
- `quote_lines`: id, quote_id, line_no, part_number (no FK), description, quantity, unit, extraction_confidence, list_price, contract_price, price_source (`contract|list|manual`), unit_price, discount_pct, net_unit_price, line_list_total, line_net_total, stock_by_warehouse JSON, stock_as_of, stock_status (`in_stock|out_of_stock|not_found|unavailable`), removed bool.
- `quote_flags`: id, quote_id, line_id (nullable), code, detail JSON, status (`open|resolved`), resolution, resolved_by, resolved_at, note.
- `approval_steps`: id, quote_id, sequence (0/1/2), step_type (`specialist_review|manager_approval|specialist_signoff`), required_role, assigned_to FK users, original_assignee FK users, routing_reason, status (`waiting|pending|approved|rejected|superseded`), decided_by, decided_at, comment, created_at.
- `audit_events`: id, occurred_at, actor_id (str, no FK; user id or `system`), action, entity_type, entity_id, quote_id (idx, nullable), before JSON, after JSON, context JSON. SQLite triggers `RAISE(ABORT)` on UPDATE/DELETE.

## Phases

### Phase 1: Foundation (queue, intake, duplicates, audit)
- `app/config.py`, `app/clock.py`.
- Models: `jobs`, `drafts`, `audit_events` (+ triggers). Composite index on contract_prices.
- `app/audit.py`: `record(session, actor_id, action, entity_type, entity_id, before=None, after=None, quote_id=None, context=None)`; helper to diff dicts into before/after of changed fields only.
- `app/queue/`: `QueueBackend` protocol (`enqueue`, `claim`, `ack`, `fail`) + `SqliteQueue`. Atomic claim (UPDATE ... WHERE id=? AND status='queued'). `fail` -> backoff `available_at = now + 2**attempts s`, `dead` after max_attempts.
- `app/worker.py`: handler registry by job_type; `run_once()`, `drain()` for tests/CLI; background thread started in lifespan when `WORKER_ENABLED`, stopped on shutdown.
- Intake: `POST /api/drafts` (draft JSON as in `data/draft_quotes.json`), `POST /api/drafts/import-sample`, CLI `python -m app.cli load-sample`. Saves draft (`received`), enqueues `process_draft`, audits `draft.received`.
- `process_draft` handler for now: duplicate check -> mark `duplicate` or `processed` (quote creation comes in phase 2). Audit each.
- UI: `/admin/queue` page listing jobs and drafts with statuses.
- Tests: queue claim/ack/retry/dead, duplicate detection (incl. 24h window edge), audit immutability triggers, intake endpoints.

### Phase 2: Pricing and stock
- Models: `quotes`, `quote_lines`, `quote_flags`.
- `app/pricing.py`: pure functions (contract lookup, line pricing, totals, effective discount).
- `app/stock_client.py`: httpx client, batch endpoint (chunks of 50), retries per rules above, returns per-part result incl. `unavailable`.
- `app/flags.py`: evaluate all flags for a quote (idempotent re-evaluation: keep resolved flags whose condition still holds resolved; open new ones).
- `process_draft` now creates quote + lines + flags + totals, status `processing` (routing in phase 3). Audit `quote.created`, `quote.priced`, `flag.raised`.
- Tests: pricing cases (contract valid/expired/future, discount, rounding), stock client (404, 503 retry then success, 503 exhausted -> unavailable, staleness), flags per sample draft.

### Phase 3: Approval routing
- `app/rules.json` + loader; `app/routing.py`: approval level, approver resolution by role/region, OOO backup chain, `routing_reason`.
- Model `approval_steps`. After pricing: open flags -> step 0 + `pending_review`; else create steps 1 (if needed) and 2, first pending, rest `waiting`.
- `route_quote(quote)` callable again after edits (supersedes old non-final steps).
- Tests: thresholds and boundaries, region mapping, U02 OOO -> U04, chain + cycle, no flags vs flags paths.

### Phase 4: Review and approve
- Services: `resolve_flag`, `edit_line` (qty, part, price -> manual + `manual_price` flag, remove), `approve_step`, `reject_step`; optimistic lock via `quote.version`; permission = assigned user only; every action audited with before/after.
- After step 0 all flags resolved -> route. Approve step -> next step pending; last -> `approved`. Reject -> `rejected`.
- API under `/api/quotes...`; UI: `/inbox` (steps pending for current user), `/quotes` (all), `/quotes/{id}` (lines, flags with resolve forms, steps, approve/reject forms, audit timeline). Nav in base template.
- Tests: full flows for each path, permission denials, re-route on edit, version conflict.

### Phase 5: End-to-end demo and hardening
- `docs/EXPECTED_RESULTS.md`: per sample draft (all 10), hand-derived expected outcome (duplicate?, flags, effective discount, net total, approval level, assignees). Derive from data, not from code output.
- E2E test: load sample, drain queue with fixture-backed stock fake (no failures), assert against expected table; walk at least one quote through every step to `approved`.
- `/audit` page with filters (quote, actor, action). `python -m app.demo` script (seed, import sample, drain, print summary). README: architecture, how to run with `data/mock_stock_api.py`, decisions and assumptions.
