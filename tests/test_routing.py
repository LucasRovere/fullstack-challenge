from datetime import date, datetime
from decimal import Decimal as D
from itertools import count

import pytest
from sqlalchemy import select

from app import clock
from app.models import ApprovalStep, AuditEvent, Quote, QuoteFlag, User
from app.routing import approval_level, resolve_available, route_quote
from app.rules import load_rules

RULES = load_rules()
_ids = count(1)


def make_quote(db, customer="C1001", prepared_by="S01", eff="5", net="1000", flags=()):
    now = datetime(2026, 10, 12, 14, 30)
    q = Quote(
        draft_id="T-%d" % next(_ids), rfq_id="R", customer_id=customer, prepared_by=prepared_by, status="processing",
        proposed_discount_pct=D("0"), list_total=D("1000"), net_total=D(net), effective_discount_pct=D(eff),
        version=1, created_at=now, updated_at=now,
    )
    db.add(q)
    db.flush()
    for code in flags:
        db.add(QuoteFlag(quote_id=q.id, code=code, status="open"))
    db.flush()
    return q


def steps_of(db, q, status=None):
    s = select(ApprovalStep).where(ApprovalStep.quote_id == q.id).order_by(ApprovalStep.id)
    if status:
        s = s.where(ApprovalStep.status == status)
    return list(db.scalars(s))


def brief(steps):
    return [(s.sequence, s.assigned_to, s.status) for s in steps]


# ---- thresholds / boundaries (pure) ----
@pytest.mark.parametrize("eff,net,level", [
    ("0", "0", "specialist"),
    ("15", "24999.99", "specialist"),  # exactly 15 -> specialist only
    ("15.0001", "100", "regional_manager"),
    ("15", "25000", "regional_manager"),  # exactly 25000 -> manager
    ("5", "25000.00", "regional_manager"),
    ("25", "100", "regional_manager"),  # exactly 25 -> manager, not VP
    ("25", "30000", "regional_manager"),
    ("25.0001", "100", "vp_sales"),
    ("10", "90000", "regional_manager"),  # high value alone never means VP
])
def test_approval_level_boundaries(eff, net, level):
    assert approval_level(RULES, D(eff), D(net))[0] == level


def test_rules_loaded_with_version():
    assert RULES.version and RULES.manager_net_total_at_least == D("25000")


def test_reason_text():
    assert approval_level(RULES, D("18.00"), D("100"))[1] == "discount 18.00% > 15%"
    assert approval_level(RULES, D("26.2214"), D("100"))[1] == "discount 26.22% > 25%"
    assert approval_level(RULES, D("5"), D("47652"))[1] == "net total 47,652.00 >= 25,000.00"


# ---- region mapping ----
@pytest.mark.parametrize("customer,manager", [("C1002", "U01"), ("C1004", "U04"), ("C1005", "U03")])
def test_region_to_manager(db, customer, manager):
    # West -> U01, Central -> U02 (OOO today -> U04), East -> U03
    q = make_quote(db, customer=customer, eff="20")
    route_quote(db, q)
    s1 = steps_of(db, q)[0]
    assert (s1.sequence, s1.step_type, s1.assigned_to) == (1, "manager_approval", manager)
    assert q.status == "pending_approval" and q.approval_level == "regional_manager"
    assert q.rules_version == RULES.version


def test_vp_for_big_discount_any_region(db):
    q = make_quote(db, customer="C1005", eff="30")
    route_quote(db, q)
    assert brief(steps_of(db, q)) == [(1, "U05", "pending"), (2, "S01", "waiting")]
    assert q.approval_level == "vp_sales"


def test_specialist_only(db):
    q = make_quote(db, eff="15", net="1000", prepared_by="S02")
    route_quote(db, q)
    assert brief(steps_of(db, q)) == [(2, "S02", "pending")]
    assert q.status == "pending_signoff" and q.approval_level == "specialist"


# ---- OOO ----
def test_u02_ooo_goes_to_u04_with_reason(db):
    q = make_quote(db, customer="C1001", eff="18.00")
    route_quote(db, q)
    s1 = steps_of(db, q)[0]
    assert (s1.assigned_to, s1.original_assignee) == ("U04", "U02")
    assert s1.routing_reason == "discount 18.00% > 15%; U02 OOO -> U04"


def test_u02_back_after_ooo_window(db):
    clock.set_clock(lambda: datetime(2026, 10, 17, 15, 0).astimezone())  # 17th local: window over
    try:
        q = make_quote(db, customer="C1001", eff="18")
        route_quote(db, q)
    finally:
        clock.set_clock(None)
    assert steps_of(db, q)[0].assigned_to == "U02"


def test_ooo_window_edges(db):
    u = db.get(User, "U02")
    assert resolve_available(db, u, date(2026, 10, 12)).assigned == "U04"
    assert resolve_available(db, u, date(2026, 10, 16)).assigned == "U04"
    assert resolve_available(db, u, date(2026, 10, 11)).assigned == "U02"
    assert resolve_available(db, u, date(2026, 10, 17)).assigned == "U02"


def test_multi_hop_chain(db):
    db.get(User, "U04").out_of_office_from = date(2026, 10, 1)
    db.get(User, "U04").out_of_office_to = date(2026, 10, 31)
    q = make_quote(db, customer="C1001", eff="18")
    route_quote(db, q)
    s1 = steps_of(db, q)[0]
    assert (s1.assigned_to, s1.original_assignee) == ("U05", "U02")
    assert s1.routing_reason == "discount 18.00% > 15%; U02 OOO -> U04 OOO -> U05"
    assert not db.scalars(select(QuoteFlag).where(QuoteFlag.code == "no_available_approver")).all()


def test_cycle_raises_no_available_approver(db):
    for uid in ("S01", "S02", "S03"):  # S01 -> S02 -> S03 -> S01, all out
        u = db.get(User, uid)
        u.out_of_office_from, u.out_of_office_to = date(2026, 10, 1), date(2026, 10, 31)
    q = make_quote(db, prepared_by="S01", eff="5")
    route_quote(db, q)
    (s2,) = steps_of(db, q)
    assert (s2.assigned_to, s2.original_assignee, s2.status) == ("S01", "S01", "pending")
    flag = db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id)).one()
    assert (flag.code, flag.status, flag.line_id) == ("no_available_approver", "open", None)
    assert "cycle" in s2.routing_reason


def test_missing_backup_raises_flag(db):
    u = db.get(User, "U05")  # VP has no backup
    u.out_of_office_from, u.out_of_office_to = date(2026, 10, 1), date(2026, 10, 31)
    q = make_quote(db, customer="C1005", eff="30")
    route_quote(db, q)
    assert steps_of(db, q)[0].assigned_to == "U05"
    assert db.scalars(select(QuoteFlag).where(QuoteFlag.code == "no_available_approver")).one().status == "open"


def test_specialist_ooo_goes_to_backup(db):
    u = db.get(User, "S01")
    u.out_of_office_from, u.out_of_office_to = date(2026, 10, 12), date(2026, 10, 12)
    q = make_quote(db, prepared_by="S01", eff="5")
    route_quote(db, q)
    (s2,) = steps_of(db, q)
    assert (s2.assigned_to, s2.original_assignee) == ("S02", "S01")
    assert "S01 OOO -> S02" in s2.routing_reason


# ---- flags and re-routing ----
def test_flagged_quote_only_step_zero(db):
    q = make_quote(db, prepared_by="S03", eff="30", flags=("low_confidence", "stale_stock"))
    route_quote(db, q)
    assert brief(steps_of(db, q)) == [(0, "S03", "pending")]
    assert steps_of(db, q)[0].step_type == "specialist_review"
    assert q.status == "pending_review" and q.approval_level == "vp_sales"
    assert "low_confidence, stale_stock" in steps_of(db, q)[0].routing_reason


def test_reroute_supersedes_and_follows_flags(db):
    q = make_quote(db, customer="C1002", prepared_by="S01", eff="18")
    first = route_quote(db, q)
    assert [s.status for s in first] == ["pending", "waiting"]
    q.effective_discount_pct = D("30")
    route_quote(db, q, actor_id="S01")
    all_steps = steps_of(db, q)
    assert [s.status for s in all_steps] == ["superseded", "superseded", "pending", "waiting"]
    assert all_steps[2].assigned_to == "U05" and q.approval_level == "vp_sales"
    # flag appears -> back to step 0
    db.add(QuoteFlag(quote_id=q.id, code="low_confidence", status="open"))
    db.flush()
    route_quote(db, q, actor_id="S01")
    assert brief(steps_of(db, q, "pending")) == [(0, "S01", "pending")]
    assert q.status == "pending_review"
    assert [s.status for s in steps_of(db, q)].count("superseded") == 4
    # flags resolved -> forward again
    for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id)):
        f.status = "resolved"
    db.flush()
    route_quote(db, q, actor_id="S01")
    assert q.status == "pending_approval"
    assert len(steps_of(db, q, "waiting")) == 1


def test_reroute_keeps_final_steps(db):
    q = make_quote(db, eff="5")
    (s,) = route_quote(db, q)
    s.status = "approved"
    db.flush()
    route_quote(db, q)
    assert steps_of(db, q)[0].status == "approved"


def test_reroute_clears_stale_no_approver_flag(db):
    u = db.get(User, "U05")
    u.out_of_office_from, u.out_of_office_to = date(2026, 10, 1), date(2026, 10, 31)
    q = make_quote(db, customer="C1005", eff="30")
    route_quote(db, q)
    u.out_of_office_from = None
    route_quote(db, q)
    flags = db.scalars(select(QuoteFlag).where(QuoteFlag.code == "no_available_approver")).all()
    assert [f.status for f in flags] == ["resolved"]


def test_audit_events(db):
    q = make_quote(db, eff="18", customer="C1002")
    route_quote(db, q)
    route_quote(db, q, actor_id="S01")
    ev = list(db.scalars(select(AuditEvent).where(AuditEvent.quote_id == q.id).order_by(AuditEvent.id)))
    actions = [e.action for e in ev]
    assert actions.count("step.created") == 4 and actions.count("step.superseded") == 2
    routed = [e for e in ev if e.action == "quote.routed"]
    assert len(routed) == 2
    assert routed[0].before["status"] == "processing" and routed[0].after["status"] == "pending_approval"
    assert routed[0].after["approval_level"] == "regional_manager"
    assert routed[1].actor_id == "S01"
    sup = [e for e in ev if e.action == "step.superseded"][0]
    assert sup.before["status"] in ("pending", "waiting") and sup.after == {"status": "superseded"}
