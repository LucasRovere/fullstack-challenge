# Expected results for the 10 sample drafts

Derived by hand from `data/` (drafts, `reporting_db/*.csv`, `stock_fixture.json`, `approval_rules.md`) at the policy clock
**Monday 2026-10-12 09:30 CDT**, before comparing with the code (a standalone script that reads only the CSV/JSON files
reproduced the same numbers; the code's output was compared afterwards). The tests in `tests/test_e2e.py` assert this table.

## Method

- **Price source (rules 3, 4):** a contract row for (customer, part) with `valid_from <= 2026-10-12 <= valid_to` wins; otherwise list price.
  A contract row that exists but expired (`valid_to < today`) gives list price plus an `expired_contract` flag. Only one such case exists:
  C1003 / RL171482 (valid 2025-01-01..2025-12-31).
- **Line net (rule 5):** `round_half_up(qty * unit_price * (1 - discount/100), 2)`; line list = `round(qty * list_price, 2)`.
- **Effective discount (rule 6):** `1 - net_total / list_total`, shown to 4 dp.
- **Flags (rules 8-10):** confidence < 0.85; stock all-zero or part absent from the stock API; stock `as_of` older than 24 h
  (only `RL107944`, read 2026-10-10 08:00 = 49.5 h old); export older than 36 h (export is 2026-10-11 02:00 CDT = 31.5 h old: not stale).
- **Approver (rule table + 7):** eff > 25% VP (U05); eff > 15% or net >= 25,000 regional manager of the customer's region; else specialist only.
  U02 (Central) is out 10/12-10/16, backup U04. Specialist sign-off is always the last step, assigned to `prepared_by`.
- **Flagged quotes** get step 0 (`specialist_review`, preparer) first; the approver shown is what step 1 uses once review is complete.
- **Duplicates (rule 11):** same `rfq_id` and same lines as a draft received in the previous 24 h.

## Table

| Draft | Customer (region) | List | Net | Eff. discount | Flags | Duplicate | Level | Steps and assignees |
|---|---|---|---|---|---|---|---|---|
| DQ-24101 | C1002 (West) | 473.08 | 435.23 | 8.0008% | none | no | specialist | 2 sign-off: S01 |
| DQ-24102 | C1008 (West) | 161.54 | 132.46 | 18.0017% | none | no | regional_manager | 1: U01 (West); 2: S02 |
| DQ-24103 | C1007 (Central) | 987.82 | 728.80 | 26.2214% | `part_not_found` L3 (RL120374 absent from stock API) | no | vp_sales | 0 review: S01; then 1: U05; 2: S01 |
| DQ-24104 | C1005 (East) | 3,130.00 | 2,191.00 | 30.0000% | `stale_stock` L1 (RL107944, 49.5 h) | no | vp_sales | 0 review: S03; then 1: U05; 2: S03 |
| DQ-24105 | C1004 (Central) | 496.00 | 471.20 | 5.0000% | `low_confidence` L3 (0.62) | no | specialist | 0 review: S02; then 2: S02 |
| DQ-24106 | C1001 (Central) | 50,160.00 | 47,652.00 | 5.0000% | none | no | regional_manager (net >= 25,000) | 1: U04 (U02 OOO -> U04); 2: S03 |
| DQ-24107 | C1003 (West) | 539.50 | 456.54 | 15.3772% | `expired_contract` L1 | no | regional_manager | 0 review: S01; then 1: U01 (West); 2: S01 |
| DQ-24108 | C1009 (East) | 1,686.00 | 1,517.40 | 10.0000% | `out_of_stock` L1 (RL110322 all 0) | no | specialist | 0 review: S02; then 2: S02 |
| DQ-24109 | C1010 (Central) | 1,727.00 | 1,409.86 | 18.3636% | `low_confidence` L3 (0.79), `stale_stock` L6 | no | regional_manager | 0 review: S03; then 1: U04 (U02 OOO -> U04); 2: S03 |
| DQ-24110 | C1008 | - | - | - | - | **yes, of DQ-24102** (same RFQ-1010, same 3 lines, 09:25 vs 08:11) | - | none (no quote, no approval request) |

Routing reasons (stored in `approval_steps.routing_reason`, level reasons in the `quote.routed` audit event):
24101 `discount 8.00% <= 15% and net total 435.23 < 25,000.00`; 24102 `discount 18.00% > 15%`; 24103 `discount 26.22% > 25%`;
24104 `discount 30.00% > 25%`; 24106 `net total 47,652.00 >= 25,000.00; U02 OOO -> U04`; 24107 `discount 15.38% > 15%`;
24109 `discount 18.36% > 15%` (step 1 adds `; U02 OOO -> U04`). Note 24107 is only 0.38 points over the 15% line, and 24106 has a low
discount but crosses the $25,000 net threshold.

## Working per draft (price source / line net)

Format: `line part qty source unit-price -> line net`.

- **DQ-24101** (8%): 1 RL104165 x30 list 9.30 -> 256.68; 2 RL134671 x8 list 12.76 -> 93.91; 3 RL159429 x2 list 46.00 -> 84.64.
  List 279.00+102.08+92.00 = 473.08; net 435.23; eff 8.0008%.
- **DQ-24102** (18%): 1 RL142504 x3 list 19.00 -> 46.74; 2 RL153354 x5 list 14.50 -> 59.45; 3 RL165909 x4 list 8.01 -> 26.27. List 161.54, net 132.46, eff 18.0017%.
  (RL153354 is 0 in DAL but 66 elsewhere: not out of stock.)
- **DQ-24103** (22%): 1 RL178907 x12 **contract** 9.53 (list 11.21) -> 89.20; 2 RL125203 x4 list 19.25 -> 60.06; 3 RL120374 x25 list 11.90 -> 232.05
  (not in stock API: flag); 4 RL194646 x6 **contract** 31.45 (list 37.00; confidence 0.88 >= 0.85, no flag) -> 147.19; 5 RL131850 x12 list 6.90 -> 64.58; 6 RL185180 x3 list 58.00 -> 135.72.
  List 987.82, net 728.80, eff 26.2214% > 25%.
- **DQ-24104** (30%): 1 RL107944 x20 list 96.00 -> 1,344.00 (stale reading); 2 RL195448 x10 list 121.00 -> 847.00 (C1005 has no contract for it). List 3,130.00, net 2,191.00.
- **DQ-24105** (5%): 1 RL104165 x30 list 9.30 -> 265.05; 2 RL177128 x50 list 2.90 -> 137.75 (confidence 0.91 ok); 3 RL195561 x1 list 72.00 -> 68.40 (0.62: flag). List 496.00, net 471.20.
- **DQ-24106** (5%): 1 RL109071 x40 list 1,174.00 -> 44,612.00; 2 RL115129 x80 list 17.50 -> 1,330.00; 3 RL185717 x80 list 22.50 -> 1,710.00. List 50,160.00, net 47,652.00.
  (C1001 has contracts for other parts only.)
- **DQ-24107** (12%): 1 RL171482 x20 list 8.40 (contract 6.89 **expired** 2025-12-31: flag) -> 147.84; 2 RL112676 x10 list 12.04 -> 105.95;
  3 RL159429 x3 **contract** 39.10 (list 46.00) -> 103.22; 4 RL165435 x2 list 56.55 -> 99.53. List 539.50, net 456.54, eff 15.3772%.
- **DQ-24108** (10%): 1 RL110322 x2 list 618.00 -> 1,112.40 (all warehouses 0: flag; C1009 has no contract); 2 RL118373 x40 list 2.40 -> 86.40; 3 RL184696 x3 list 118.00 -> 318.60. List 1,686.00, net 1,517.40.
- **DQ-24109** (16%): 1 RL134741 x15 list 19.00 -> 239.40; 2 RL179507 x10 **contract** 22.14 (list 27.00) -> 185.98; 3 RL172063 x10 list 14.00 -> 117.60 (0.79: flag);
  4 RL118373 x40 list 2.40 -> 80.64; 5 RL124050 x40 list 3.20 -> 107.52; 6 RL107944 x6 list 96.00 -> 483.84 (stale: flag); 7 RL149009 x4 list 58.00 -> 194.88. List 1,727.00, net 1,409.86.

## Comparison with the code

The code's output (`python -m app.demo --fake-stock`, and `tests/test_e2e.py::test_expected_table_after_intake`) matches every cell above:
totals, effective discount, flags, duplicate status, level, step assignees and reasons. **No disagreements** between the hand derivation and the code.
Differences of presentation only: the demo prints list/net with thousands separators and the discount to 4 dp.

## Final states driven in `test_drive_every_quote_to_final_state`

24101, 24102, 24103, 24105, 24106, 24107, 24108, 24109 end `approved` (each signed off by a quote specialist as the last step);
**24104 ends `rejected`** (VP U05 rejects the 30% discount after S03's review; the unused sign-off step becomes `superseded`).
Resolutions used: `backorder` (24103), `confirmed` with a note (24104, 24105, 24109), `accepted` (24107), `remove` the out-of-stock line (24108: list 450.00,
net 405.00, still 10%). Every HTTP action is checked to have written an audit event with the acting user as actor.

## Requested checks

All implemented in `tests/test_requested.py` (and `tests/test_e2e.py` for the whole-sample case).

1. **Stock API down.** A stub returning 503 on every attempt: each line of each quote gets `stock_unavailable`, the quote is created and priced (totals unchanged),
   step 0 `specialist_review` is `pending` for the preparer, the job ends `done` (not dead), and the client makes exactly 3 attempts per chunk (2 waits,
   honouring `retry_after_seconds`). Sample-wide: 27 calls for 9 quotes. Partial failure (chunk size 1): the failing part is requested 3 times and only its line is flagged;
   the other chunk's line is `in_stock` without a flag. A live run against `MOCK_FAILURE_RATE=1 python data/mock_stock_api.py` gave 9 `pending_review` quotes, all lines flagged, totals as in the table.
2. **Duplicates.** DQ-24110 is `duplicate` of DQ-24102 with no quote, no approval steps and a `draft.duplicate` audit event; re-importing the sample is idempotent
   (everything skipped, no jobs); a new `draft_id` with the same `rfq_id` and the same lines in another order is a duplicate; a different quantity is not;
   the same lines 24 h 01 min later are not; exactly 24 h later **is** a duplicate (the window is inclusive).
3. **Quote discount edits (rule 2).** A specialist assigned to step 0 or 2 can change the quote discount (`PATCH /api/quotes/{id}` or the form on the detail page).
   Lines and totals are re-priced; a change at step 2 supersedes the pending steps and re-routes. A changed discount behaves like a manual price: a
   `discount_changed` flag forces step 1 to at least `regional_manager`, so a different person approves it. Observed on DQ-24106:
   - after intake: step 1 U04 (original U02, `U02 OOO -> U04`), step 2 S03 waiting;
   - U04 approves; S03 raises the discount to 26%: net 37,118.40, eff 26.0000%, level vp_sales; step 2 `superseded`, new step 1 `pending` U05, new step 2 `waiting` S03;
     U05 approves, S03 signs off -> `approved`; the earlier approver U04 can no longer act on the live step (403);
   - lowering to 10% instead: eff 10.0000%, still `regional_manager` U04 (reason lists both the net total and the discount change). On DQ-24101 (8% -> 6%, net 444.70) the discount change alone sends it to West manager U01 (`discount changed by a specialist needs approval by a different person`);
   - U04 also OOO: step 1 goes to U05 (`U02 OOO -> U04 OOO -> U05`); U04 OOO with backup U02 (cycle): step stays with U02 and `no_available_approver` is raised;
   - S03 OOO: sign-off goes to S01 (original S03) and review of DQ-24104 goes to S01; S03 gets 403;
   - managers (U04, U05) and non-assigned specialists get 403 changing the discount; stale `version` gets 409; unchanged or out-of-range values get 422; approved quotes are read-only (409);
   - audit: `quote.discount_changed` (actor S03, before/after discount, net, effective discount), `flag.raised`, `step.superseded`, `step.created`, `quote.routed` (before `regional_manager`, after `vp_sales`), each with actor.
