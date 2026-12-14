import copy
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app import clock, flags
from app.audit import SYSTEM
from app.intake import SAMPLE_PATH
from app.models import AuditEvent, Quote, QuoteFlag, QuoteLine, ReferenceDataMeta
from tests.fakes import FIXTURE


def sample():
    return json.loads(SAMPLE_PATH.read_text())["drafts"]


# Hand-derived from data/draft_quotes.json, reporting_db/*.csv, stock_fixture.json at 2026-10-12 09:30 CDT
# (stock readings: 08:00 CDT = 1.5h old, fine; RL107944 reading 2026-10-10 08:00 = 49.5h old -> stale;
#  export 2026-10-11 02:00 CDT = 31.5h old -> under 36h, not stale).
# draft: (list_total, net_total, effective_discount_pct, {(line_no, code)})
EXPECTED = {
    "DQ-24101": ("473.08", "435.23", "8.0008", set()),
    "DQ-24102": ("161.54", "132.46", "18.0017", set()),
    # RL120374 absent from stock API (it is the *active* replacement of discontinued RL150432); 0.88 conf is >= 0.85
    "DQ-24103": ("987.82", "728.80", "26.2214", {(3, "part_not_found")}),
    "DQ-24104": ("3130.00", "2191.00", "30.0000", {(1, "stale_stock")}),
    "DQ-24105": ("496.00", "471.20", "5.0000", {(3, "low_confidence")}),
    "DQ-24106": ("50160.00", "47652.00", "5.0000", set()),  # no flags; net >= 25000 is a routing matter
    "DQ-24107": ("539.50", "456.54", "15.3772", {(1, "expired_contract")}),
    "DQ-24108": ("1686.00", "1517.40", "10.0000", {(1, "out_of_stock")}),
    "DQ-24109": ("1727.00", "1409.86", "18.3636", {(3, "low_confidence"), (6, "stale_stock")}),
}
CONTRACT_LINES = {"DQ-24103": {1, 4}, "DQ-24107": {3}, "DQ-24109": {2}}


@pytest.fixture()
def frozen():
    yield
    clock.set_clock(None)


def import_and_drain(client, worker):
    client.post("/api/drafts/import-sample")
    worker.drain()


def flag_set(db, quote):
    lines = {l.id: l.line_no for l in db.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote.id))}
    return {
        (lines.get(f.line_id), f.code)
        for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == quote.id))
        if f.status == "open"
    }


def test_sample_quotes_totals_and_flags(client, db, worker):
    import_and_drain(client, worker)
    quotes = {q.draft_id: q for q in db.scalars(select(Quote))}
    assert set(quotes) == set(EXPECTED)  # DQ-24110 is a duplicate: no quote
    for did, (lt, nt, eff, flg) in EXPECTED.items():
        q = quotes[did]
        assert (q.list_total, q.net_total, q.effective_discount_pct) == (D(lt), D(nt), D(eff)), did
        assert flag_set(db, q) == flg, did
        assert q.status.startswith("pending_") and q.version == 1  # routed (see test_sample_routing)
        assert q.reference_exported_at == datetime(2026, 10, 11, 7, 0)
    # contract lines: exactly the ones derived from the CSV (valid today)
    for did, q in quotes.items():
        src = {l.line_no for l in db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id)) if l.price_source == "contract"}
        assert src == CONTRACT_LINES.get(did, set()), did
    assert not any(f.code == "stale_export" for f in db.scalars(select(QuoteFlag)))


def test_expired_contract_line_uses_list_price(client, db, worker):
    import_and_drain(client, worker)
    q = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24107")).one()
    l1, l3 = [db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id, QuoteLine.line_no == n)).one() for n in (1, 3)]
    assert (l1.price_source, l1.unit_price, l1.contract_price, l1.list_price) == ("list", D("8.4"), None, D("8.4"))
    assert (l3.price_source, l3.unit_price, l3.contract_price) == ("contract", D("39.1"), D("39.1"))
    assert l3.net_unit_price == D("34.4080") and l3.line_net_total == D("103.22") and l3.line_list_total == D("138.00")
    f = db.scalars(select(QuoteFlag).where(QuoteFlag.code == "expired_contract")).one()
    assert f.line_id == l1.id and f.detail == {"contract_price": "6.8900", "valid_to": "2025-12-31"}


def test_line_stock_fields(client, db, worker):
    import_and_drain(client, worker)
    q = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24103")).one()
    l3 = db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id, QuoteLine.line_no == 3)).one()
    assert (l3.stock_status, l3.stock_by_warehouse, l3.stock_as_of) == ("not_found", None, None)
    q8 = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24108")).one()
    l1 = db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q8.id, QuoteLine.line_no == 1)).one()
    assert (l1.stock_status, l1.stock_by_warehouse) == ("out_of_stock", {"DAL": 0, "PHX": 0, "ATL": 0})
    assert l1.stock_as_of == datetime(2026, 10, 12, 13, 0)


def test_audit_trail_for_quote(client, db, worker):
    import_and_drain(client, worker)
    q = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24109")).one()
    evs = db.scalars(select(AuditEvent).where(AuditEvent.quote_id == q.id).order_by(AuditEvent.id)).all()
    assert [e.action for e in evs] == ["quote.created", "quote.priced", "flag.raised", "flag.raised", "step.created", "quote.routed"]
    assert {e.actor_id for e in evs} == {SYSTEM}
    assert evs[1].after == {"list_total": "1727.00", "net_total": "1409.86", "effective_discount_pct": "18.3636"}
    assert {e.after["code"] for e in evs[2:4]} == {"low_confidence", "stale_stock"}
    dup_quotes = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24110")).all()
    assert dup_quotes == []


def test_reprocessing_does_not_create_second_quote(client, db, worker, queue, session_factory):
    import_and_drain(client, worker)
    with session_factory() as s:
        queue.enqueue(s, "process_draft", {"draft_id": "DQ-24101"})
        s.commit()
    worker.drain()
    assert db.query(Quote).count() == 9


# ---- staleness (business time) ----

def one_line_draft(part="RL104165"):
    return {
        "draft_id": "DQ-S1", "rfq_id": "RFQ-S", "customer_id": "C1001", "created_at": "2026-10-12T08:00:00-05:00",
        "prepared_by": "S01", "proposed_discount_pct": 0,
        "lines": [{"line": 1, "part_number": part, "quantity": 1, "unit": "EA", "extraction_confidence": 0.99}],
    }


def run_one(client, db, worker):
    assert client.post("/api/drafts", json=one_line_draft()).status_code == 201
    worker.drain()
    db.expire_all()
    return db.scalars(select(Quote)).one()


NOW = datetime(2026, 10, 12, 9, 30, tzinfo=timezone(timedelta(hours=-5)))


@pytest.mark.parametrize("age,stale", [
    (timedelta(hours=24), False),
    (timedelta(hours=24, seconds=1), True),
    (timedelta(hours=1), False),
])
def test_stock_staleness_uses_business_time(client, db, worker, stock_client, frozen, age, stale):
    stock_client.fixture = copy.deepcopy(FIXTURE)
    stock_client.fixture["RL104165"]["as_of"] = (NOW - age).isoformat()
    q = run_one(client, db, worker)
    assert (( 1, "stale_stock") in flag_set(db, q)) is stale


def test_stock_staleness_follows_clock_not_wall_time(client, db, worker, frozen):
    # Fixture reading is 08:00 on 2026-10-12; moving business time a day+ later makes it stale.
    clock.set_clock(lambda: NOW + timedelta(hours=25))
    q = run_one(client, db, worker)
    assert (1, "stale_stock") in flag_set(db, q)
    assert (None, "stale_export") in flag_set(db, q)


@pytest.mark.parametrize("extra,stale", [(timedelta(0), False), (timedelta(seconds=1), True)])
def test_export_staleness_36h_edge(client, db, worker, session_factory, frozen, extra, stale):
    with session_factory() as s:
        exported = s.scalars(select(ReferenceDataMeta)).one().exported_at  # naive UTC
    clock.set_clock(lambda: (exported + timedelta(hours=36) + extra).replace(tzinfo=timezone.utc))
    q = run_one(client, db, worker)
    assert ((None, "stale_export") in flag_set(db, q)) is stale


# ---- other flag paths ----

def test_stock_unavailable_flag_and_processing_continues(client, db, worker, stock_client):
    stock_client.unavailable = {"RL104165"}
    q = run_one(client, db, worker)
    l1 = db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id)).one()
    assert l1.stock_status == "unavailable" and l1.stock_as_of is None
    assert flag_set(db, q) == {(1, "stock_unavailable")}
    assert q.status == "pending_review" and q.list_total == D("9.30")


def test_part_missing_from_products_is_not_found_flag(client, db, worker):
    assert client.post("/api/drafts", json=one_line_draft("RL999999")).status_code == 201
    worker.drain()
    q = db.scalars(select(Quote)).one()
    f = db.scalars(select(QuoteFlag)).all()
    assert [(x.code, x.detail) for x in f] == [("part_not_found", {"reason": "stock_api_404"})]
    assert q.list_total == D(0)


def test_discontinued_flag_has_replaced_by(client, db, worker):
    # RL150432 is the discontinued part (replaced_by RL120374); no sample draft orders it.
    assert client.post("/api/drafts", json=one_line_draft("RL150432")).status_code == 201
    worker.drain()
    q = db.scalars(select(Quote)).one()
    flag = db.scalars(select(QuoteFlag).where(QuoteFlag.code == "discontinued")).one()
    assert flag.detail == {"replaced_by": "RL120374"}


# ---- idempotent re-evaluation ----

def test_sync_flags_idempotent_keeps_resolved_and_clears_gone(client, db, worker, stock_client):
    import_and_drain(client, worker)
    q = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24109")).one()
    before = db.query(QuoteFlag).count()
    assert flags.sync_flags(db, q) == []  # nothing new
    assert db.query(QuoteFlag).count() == before

    low = db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id, QuoteFlag.code == "low_confidence")).one()
    low.status, low.resolution, low.note = "resolved", "confirmed", "checked with customer"
    db.commit()
    assert flags.sync_flags(db, q) == []
    db.refresh(low)
    assert (low.status, low.resolution) == ("resolved", "confirmed")  # condition still holds: stays resolved

    # condition for stale_stock disappears (line removed) -> open flag auto-cleared, not deleted
    stale = db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id, QuoteFlag.code == "stale_stock")).one()
    line = db.get(QuoteLine, stale.line_id)
    line.removed = True
    db.flush()
    flags.sync_flags(db, q)
    db.refresh(stale)
    assert (stale.status, stale.resolution) == ("resolved", "condition_cleared")
    cleared = db.scalars(select(AuditEvent).where(AuditEvent.action == "flag.cleared")).all()
    assert len(cleared) == 1 and cleared[0].quote_id == q.id

    line.removed = False  # condition returns -> reopened
    db.flush()
    again = flags.sync_flags(db, q)
    assert [f.id for f in again] == [stale.id] and stale.status == "open"


def test_manual_flags_untouched_by_sync(client, db, worker):
    q = run_one(client, db, worker)
    for code in (flags.MANUAL_PRICE, flags.NO_AVAILABLE_APPROVER):
        db.add(QuoteFlag(quote_id=q.id, code=code, status="open"))
    db.flush()
    flags.sync_flags(db, q)
    assert {f.status for f in db.scalars(select(QuoteFlag).where(QuoteFlag.code.in_(["manual_price", "no_available_approver"])))} == {"open"}


# ---- UI ----

def test_quotes_page(client, worker):
    import_and_drain(client, worker)
    r = client.get("/quotes")
    assert r.status_code == 200
    row = r.text.split("DQ-24109")[1].split("</tr>")[0]
    assert "$1,409.86" in row and "18.36%" in row and "<td>2</td>" in row  # 2 open flags
    assert "DQ-24110" not in r.text  # duplicate: no quote
    assert "$47,652.00" in r.text and "Halvorsen Packaging" in r.text


# Hand-derived routing at 2026-10-12 (U02 Central manager OOO 10/12-10/16 -> backup U04).
# draft: (quote status, approval level, [(sequence, assigned_to, step status)])
# Flagged quotes get only step 0 (preparer); level shown is what step 1 will use after review.
EXPECTED_ROUTING = {
    "DQ-24101": ("pending_signoff", "specialist", [(2, "S01", "pending")]),  # 8.00%, net 435.23
    "DQ-24102": ("pending_approval", "regional_manager", [(1, "U01", "pending"), (2, "S02", "waiting")]),  # C1008 West
    "DQ-24103": ("pending_review", "vp_sales", [(0, "S01", "pending")]),  # 26.22% > 25
    "DQ-24104": ("pending_review", "vp_sales", [(0, "S03", "pending")]),  # 30%
    "DQ-24105": ("pending_review", "specialist", [(0, "S02", "pending")]),  # 5%, net 471.20
    "DQ-24106": ("pending_approval", "regional_manager", [(1, "U04", "pending"), (2, "S03", "waiting")]),  # net 47652, C1001 Central U02 OOO
    "DQ-24107": ("pending_review", "regional_manager", [(0, "S01", "pending")]),  # 15.38% > 15
    "DQ-24108": ("pending_review", "specialist", [(0, "S02", "pending")]),  # 10%
    "DQ-24109": ("pending_review", "regional_manager", [(0, "S03", "pending")]),  # 18.36%
}


def test_sample_routing(client, db, worker):
    from app.models import ApprovalStep

    import_and_drain(client, worker)
    quotes = {q.draft_id: q for q in db.scalars(select(Quote))}
    assert set(quotes) == set(EXPECTED_ROUTING)
    for draft_id, (status, level, steps) in EXPECTED_ROUTING.items():
        q = quotes[draft_id]
        got = [
            (s.sequence, s.assigned_to, s.status)
            for s in db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == q.id).order_by(ApprovalStep.sequence))
        ]
        assert (q.status, q.approval_level, got) == (status, level, steps), draft_id
        assert q.rules_version
    s1 = db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == quotes["DQ-24106"].id, ApprovalStep.sequence == 1)).one()
    assert s1.original_assignee == "U02"
    assert s1.routing_reason == "net total 47,652.00 >= 25,000.00; U02 OOO -> U04"


def test_quotes_page_shows_steps(client, worker):
    import_and_drain(client, worker)
    html = client.get("/quotes").text
    assert "pending_approval" in html and "manager_approval" in html and "U04" in html and "specialist_signoff" in html
