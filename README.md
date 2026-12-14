# Ridgeline Quote Approvals

Service that takes draft quotes from the extraction team, prices them from the reporting export, checks stock, flags what a
specialist must confirm, routes the quote to the right approvers (with out-of-office backups) and records every action in an
append-only audit log. FastAPI + SQLAlchemy 2.x + SQLite + Jinja2, Python 3.9+. All data is fictional; `data/` is read-only
and nothing in this repo writes to it, to SAP or to the reporting export (we load a copy into our own SQLite DB).

Policy and plan: `data/approval_rules.md`, `docs/PLAN.md`. Hand-derived expected outcomes for the 10 sample drafts: `docs/EXPECTED_RESULTS.md`.

## Architecture

```
 extraction team            browser (cookie user: no auth)
      |  POST /api/drafts           |  /inbox /quotes /quotes/{id} /audit /admin/queue
      v                             v
 +----------------------------------------------------------+
 | FastAPI app (app/main.py, app/routers/*)                 |
 |  intake.py      store draft, lines_hash, enqueue, audit  |
 |  review.py      resolve_flag / edit_line / edit_discount |
 |                 / complete_review / approve / reject     |
 +--------------------+-------------------------------------+
                      | jobs table (SqliteQueue, app/queue/)
                      v
 worker thread (app/worker.py, WORKER_ENABLED) -- handlers.py: process_draft
   1. duplicate check (rule 11)                        -> draft `duplicate`
   2. quoting.py   price (pricing.py) + stock (stock_client.py -> Stock API) + flags (flags.py)
   3. routing.py   level, approvers, OOO backup chain, approval steps
                      |
                      v
 SQLite (quotes.db): reference copy (users, customers, products, contract_prices, reference_data_meta)
                     drafts, quotes, quote_lines, quote_flags, approval_steps, jobs, audit_events (triggers: no UPDATE/DELETE)

 Workflow:  received -> processing -> [pending_review (step 0)] -> [pending_approval (step 1)] -> pending_signoff (step 2) -> approved
            any reject -> rejected
```

## Run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1. mock stock API (failures off; the default mock fails 10% of requests)
MOCK_FAILURE_RATE=0 python data/mock_stock_api.py            # http://localhost:8080

# 2. the app (tables are created and seeded on startup; delete quotes.db to reset)
uvicorn app.main:app --reload                                # http://127.0.0.1:8000

# 3. load the sample (or POST /api/drafts/import-sample)
python -m app.cli load-sample                                # the running app's worker picks the jobs up

# demo: seed + import + drain + summary table, on a throw-away temp DB (never touches quotes.db)
python -m app.demo --fake-stock                              # fixture-backed stock, no server needed
STOCK_API_URL=http://localhost:8080 python -m app.demo       # against the mock; --db PATH keeps the DB (--force overwrites)

# tests (no network, no worker thread, in-memory DB)
pytest
```

Settings (env): `DATABASE_URL`, `APP_NOW` (default `2026-10-12T09:30:00-05:00`, empty = real time), `STOCK_API_URL`
(default `http://localhost:8080`), `WORKER_ENABLED`, `WORKER_POLL_SECONDS`, `DEMO_DB`.

## User guide

1. Open `/` and **pick a user** (no login; the choice is a cookie). Specialists S01-S03, regional managers U01-U03, U04 (sales operations director, backup), U05 (VP).
2. **Inbox** (`/inbox`, count in the nav): approval steps currently assigned to you. `/quotes` lists every quote with totals, effective discount, open flags, level and current assignee.
3. **Quote detail** (`/quotes/{id}`): lines (price source, stock), flags, steps with routing reasons, audit timeline.
   - Specialist at *review*: resolve each flag (`confirmed` needs a note, `backorder`, `accepted`, `remove`, `substitute` with a new part number), edit quantity/part/manual price/remove a line, change the quote discount, then **complete review**.
   - Manager / VP: **approve** or **reject** (reject needs a comment). Specialist: final **sign-off**.
   - Only the step's assignee can act; a stale page gives a 409 (optimistic lock on `quote.version`).
4. **Audit** (`/audit`, `GET /api/audit`): every action, newest first, filter by quote, actor, action; times in America/Chicago, before -> after per field. **Queue** (`/admin/queue`): jobs, drafts and recent failures.

## API

`GET /api/users`, `POST /api/session`; `POST /api/drafts`, `POST /api/drafts/import-sample`, `GET /api/drafts[/{id}]`;
`GET /api/quotes[/{id}[/audit]]`, `PATCH /api/quotes/{id}` (`proposed_discount_pct`, `version`), `POST /api/quotes/{id}/flags/{flag}/resolve`,
`PATCH /api/quotes/{id}/lines/{line}`, `POST /api/quotes/{id}/steps/{step}/approve|reject|complete-review`;
`GET /api/audit?quote_id=&actor=&action=&page=&page_size=`. Mutations take the cookie user (401 without), `version` in the body; errors 403/404/409/422.

## Rules to code

| Rule | Where it is enforced | Tests |
|---|---|---|
| 1 Person signs off every quote | `routing.route_quote` always ends with `specialist_signoff`; `review.approve_step` | `test_e2e::test_drive_every_quote_to_final_state` (manager approval does not complete a quote; last step by a specialist), `test_review::test_specialist_only_flow` |
| 2 Prices from the reporting DB; no change without a person approving | `quoting.create_quote` (reference prices only); manual price / discount change force a manager: `routing.approval_level`, `review.edit_line`, `review.edit_discount` | `test_review::test_manual_price_forces_regional_manager`, `test_requested::test_discount_change_alone_forces_manager...`, `test_e2e::test_expected_table_after_intake` |
| 3 Contract price when valid today | `pricing.select_price` | `test_pricing::test_valid_contract_wins`, `test_contract_bounds_inclusive`, `test_e2e` |
| 4 Expired contract: list price + flag | `pricing.select_price`, `flags.evaluate` (`expired_contract`) | `test_pricing::test_expired_contract_uses_list...`, `test_quotes::test_expired_contract_line_uses_list_price` |
| 5 Discount on top of line price | `pricing.price_line` | `test_pricing::test_discount_applies_on_top_of_contract_price`, `test_rounding_half_up_to_cents` |
| 6 Effective discount | `pricing.effective_discount_pct` | `test_pricing::test_effective_discount_*`, `test_e2e` table |
| Approver table (15% / 25% / $25,000) | `rules.json` + `routing.approval_level` | `test_routing::test_approval_level_boundaries`, `test_region_to_manager` |
| 7 OOO -> backup | `routing.resolve_available` (chain, cycle detection) | `test_routing::test_u02_ooo_goes_to_u04...`, `test_multi_hop_chain`, `test_cycle...`; `test_requested` (U02->U04->U05, cycle, specialist OOO) |
| 8 Confidence < 0.85 | `flags.evaluate` (`low_confidence`) | `test_hardening::test_rule8_confidence_boundary`, `test_quotes` |
| 9 Out of stock / not found | `quoting._stock_status`, `flags.evaluate` | `test_hardening::test_rule9_partially_zero...`, `test_quotes::test_line_stock_fields`, `test_e2e` |
| 10 Stock > 24 h, export > 36 h | `flags.evaluate` (`stale_stock`, `stale_export`) | `test_quotes::test_stock_staleness_uses_business_time`, `test_export_staleness_36h_edge` |
| 11 Duplicates | `handlers.find_original` | `test_drafts` (24 h edges), `test_requested` (reordered lines, quantity, 24 h, idempotent import) |
| 12 Audit everything with before/after | `audit.record` in every service, same transaction; append-only triggers | `test_audit`, `test_e2e` (each HTTP action audited with the right actor), `test_review::test_audit_trail_after_full_flow`, `test_audit_view` |

Hardening checks (`tests/test_hardening.py`): worker failure path (`job.failed` x retries, `job.dead`, draft `failed`, visible on `/admin/queue`),
no float in money code (AST scan), no writes to `data/` (static scan plus a fingerprint of `data/` around the end-to-end test).

## Key decisions and assumptions

- **Three-step flow.** Step 0 `specialist_review` exists only when there are open flags (assigned to the draft's `prepared_by`); step 1 manager/VP only when the rules require it; step 2 `specialist_signoff` always. The level is stored on the quote while flagged and used after review.
- **Manual price forces `regional_manager`** (rule 2): a specialist who sets a price cannot be the only approver, so step 1 goes to at least the regional manager (VP if the discount needs it). `manual_price` does not block step 0.
- **Discount changes are treated the same way**: a specialist can change the quote discount at step 0 or 2 (`edit_discount`); a sticky `discount_changed` flag forces step 1 to at least regional manager even if the new discount is low. Editing at step 2 supersedes pending steps and re-routes; earlier approved steps stay in the history.
- **Stock API failure -> flag and continue.** The client retries 3 times per chunk (honouring `retry_after_seconds`), then the lines get `stock_unavailable` and processing continues; the specialist confirms stock at review. The job does not fail.
- **Backup chain with cycle detection.** Follows `backup_approver_id` until someone is in; on a cycle or a missing backup the step stays with the original assignee and a quote-level `no_available_approver` flag is raised.
- **Discontinued parts are flagged, never auto-substituted** (`discontinued` carries `replaced_by`); the specialist chooses `substitute` and re-prices.
- **Unknown part: price 0 + `part_not_found` flag**; the specialist must remove or substitute it.
- **Queue mock.** `QueueBackend` (`enqueue/claim/ack/fail`) is implemented by `SqliteQueue` on the `jobs` table with an atomic claim, backoff `2**attempts` s and `dead` after 3 attempts. Swapping in SQS/RabbitMQ/Redis means implementing the same four methods and moving the handler loop to a worker process; handlers are already idempotent.
- **Wall-clock queue vs business clock.** Business time (`APP_NOW`, frozen at policy time by default) drives prices, OOO and staleness; job scheduling uses real wall time so retries progress.
- **Money** is `Decimal` end to end (line totals ROUND_HALF_UP to cents, percentages to 4 dp); floats exist only for the extraction confidence and timing values.
- Duplicate window is inclusive (exactly 24 h counts); duplicates get no quote and no approval request.

## Limitations and next steps

- No authentication: the user is a cookie. Next: SSO and per-role authorization instead of "assignee only".
- SQLite and `create_all` (no migrations); next: Postgres + Alembic. The worker runs in-process.
- Real queue (see swap path above) and a separate worker deployment; monitoring and alerts on dead jobs.
- No send step: an `approved` quote is not pushed to SAP or emailed. Next: an outbound job with idempotency keys.
- Region lookup picks the first manager of the customer's region; no delegation rules beyond `backup_approver_id`; no notifications.
- Pagination is offset-based; the audit log has no export.

## Future production architecture (speculative)

Target: AWS, provisioned with Terraform in this repo. Not implemented; this is the intended direction.

```mermaid
flowchart LR
    subgraph Users
        U[Specialists / Managers / VP<br/>browser]
    end

    subgraph Identity
        IDP[Corporate IdP<br/>SAML / OIDC]
        COG[Amazon Cognito<br/>federated user pool]
    end

    subgraph Edge
        CF[CloudFront + WAF]
        S3UI[(S3<br/>React SPA build)]
    end

    subgraph API
        APIGW[API Gateway HTTP API<br/>JWT authorizer]
        LAPI[Lambda: API<br/>FastAPI via Mangum]
    end

    subgraph Processing
        SQS[[SQS: drafts queue]]
        DLQ[[SQS: dead-letter queue]]
        LWORK[Lambda: draft consumer<br/>pricing, stock, flags, routing]
    end

    subgraph RefData[Reference data ingestion]
        S3EXP[(S3: nightly SAP export<br/>CSV drop)]
        LREF[Lambda: reference loader]
    end

    subgraph Data[VPC private subnets]
        PROXY[RDS Proxy]
        PG[(Aurora PostgreSQL<br/>Serverless v2)]
    end

    subgraph External
        EXTRACT[Extraction team<br/>draft producer]
        STOCK[Ridgeline Stock API<br/>owned by IT]
        EB[EventBridge<br/>quote.approved]
    end

    subgraph Ops
        SM[Secrets Manager]
        CFG[AppConfig<br/>approval rules]
        CW[CloudWatch logs, metrics,<br/>alarms, X-Ray]
        SES[SES: approver notifications]
    end

    U -->|HTTPS| CF
    CF -->|static| S3UI
    CF -->|/api/*| APIGW
    U -.->|login| COG
    COG -.->|federation| IDP
    APIGW -->|validates JWT| COG
    APIGW --> LAPI

    EXTRACT -->|POST /api/drafts<br/>IAM auth| APIGW
    LAPI -->|enqueue draft| SQS
    SQS --> LWORK
    SQS -->|maxReceiveCount 3| DLQ
    LWORK -->|batch lookup, retry| STOCK

    S3EXP -->|object created| LREF
    LREF --> PROXY
    LAPI --> PROXY
    LWORK --> PROXY
    PROXY --> PG

    LAPI --> SM
    LWORK --> SM
    LWORK --> CFG
    LAPI --> CFG
    LAPI -->|step assigned| SES
    LWORK -->|step assigned| SES
    LAPI -->|on final approval| EB

    LAPI -.-> CW
    LWORK -.-> CW
    LREF -.-> CW
    DLQ -.->|depth alarm| CW
```

Key changes from the current build: Cognito replaces the cookie user picker; SQS + DLQ replace the `jobs` table and in-process worker; Postgres + Alembic replace SQLite + `create_all` (audit immutability via triggers and revoked UPDATE/DELETE grants); rules move from `rules.json` to AppConfig; Python upgraded to 3.12+ (3.9 is EOL and no longer a Lambda runtime); `APP_NOW` must be unset in production.
