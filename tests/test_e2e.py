"""End-to-end: sample import -> worker -> expected table -> every quote driven to a final state over HTTP.

The EXPECTED table is hand-derived from data/ (see docs/EXPECTED_RESULTS.md), not from code output.
"""
import hashlib
import json
from decimal import Decimal as D

import httpx
import pytest
from sqlalchemy import select

from app.config import ROOT
from app.models import ApprovalStep, AuditEvent, Draft, Job, Quote, QuoteFlag, QuoteLine, User
from app.stock_client import HttpStockClient, set_stock_client

# draft: list, net, effective discount, open flags {(line, code)}, quote status after intake, approval level,
#        level reason (quote.routed context), steps [(sequence, assigned_to, original_assignee, status, reason)]
EXPECTED = {
    "DQ-24101": dict(
        list="473.08", net="435.23", eff="8.0008", flags=set(), status="pending_signoff", level="specialist",
        level_reason="discount 8.00% <= 15% and net total 435.23 < 25,000.00",
        steps=[(2, "S01", "S01", "pending", "final sign-off by preparing specialist")]),
    "DQ-24102": dict(
        list="161.54", net="132.46", eff="18.0017", flags=set(), status="pending_approval", level="regional_manager",
        level_reason="discount 18.00% > 15%",
        steps=[(1, "U01", "U01", "pending", "discount 18.00% > 15%"),
               (2, "S02", "S02", "waiting", "final sign-off by preparing specialist")]),
    "DQ-24103": dict(
        list="987.82", net="728.80", eff="26.2214", flags={(3, "part_not_found")}, status="pending_review",
        level="vp_sales", level_reason="discount 26.22% > 25%",
        steps=[(0, "S01", "S01", "pending", "open flags: part_not_found")]),
    "DQ-24104": dict(
        list="3130.00", net="2191.00", eff="30.0000", flags={(1, "stale_stock")}, status="pending_review",
        level="vp_sales", level_reason="discount 30.00% > 25%",
        steps=[(0, "S03", "S03", "pending", "open flags: stale_stock")]),
    "DQ-24105": dict(
        list="496.00", net="471.20", eff="5.0000", flags={(3, "low_confidence")}, status="pending_review",
        level="specialist", level_reason="discount 5.00% <= 15% and net total 471.20 < 25,000.00",
        steps=[(0, "S02", "S02", "pending", "open flags: low_confidence")]),
    "DQ-24106": dict(
        list="50160.00", net="47652.00", eff="5.0000", flags=set(), status="pending_approval",
        level="regional_manager", level_reason="net total 47,652.00 >= 25,000.00",
        steps=[(1, "U04", "U02", "pending", "net total 47,652.00 >= 25,000.00; U02 OOO -> U04"),
               (2, "S03", "S03", "waiting", "final sign-off by preparing specialist")]),
    "DQ-24107": dict(
        list="539.50", net="456.54", eff="15.3772", flags={(1, "expired_contract")}, status="pending_review",
        level="regional_manager", level_reason="discount 15.38% > 15%",
        steps=[(0, "S01", "S01", "pending", "open flags: expired_contract")]),
    "DQ-24108": dict(
        list="1686.00", net="1517.40", eff="10.0000", flags={(1, "out_of_stock")}, status="pending_review",
        level="specialist", level_reason="discount 10.00% <= 15% and net total 1,517.40 < 25,000.00",
        steps=[(0, "S02", "S02", "pending", "open flags: out_of_stock")]),
    "DQ-24109": dict(
        list="1727.00", net="1409.86", eff="18.3636", flags={(3, "low_confidence"), (6, "stale_stock")},
        status="pending_review", level="regional_manager", level_reason="discount 18.36% > 15%",
        steps=[(0, "S03", "S03", "pending", "open flags: low_confidence, stale_stock")]),
}
# Price source per line (rules 3/4): contract only where a valid contract row exists for the customer.
CONTRACT_LINES = {"DQ-24103": {1, 4}, "DQ-24107": {3}, "DQ-24109": {2}}

# Per draft the human path: [(user, action, args...)], hand-chosen sensible resolutions. Steps after review
# (user, assigned_to, original) are asserted when they appear.
FINAL = {
    "DQ-24101": "approved", "DQ-24102": "approved", "DQ-24103": "approved", "DQ-24104": "rejected",
    "DQ-24105": "approved", "DQ-24106": "approved", "DQ-24107": "approved", "DQ-24108": "approved",
    "DQ-24109": "approved",
}


def data_fingerprint():
    h = hashlib.sha256()
    for p in sorted((ROOT / "data").rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(p.relative_to(ROOT).as_posix().encode())
            h.update(p.read_bytes())
    return h.hexdigest()


@pytest.fixture()
def loaded(client, worker):
    fp = data_fingerprint()
    r = client.post("/api/drafts/import-sample")
    assert r.status_code == 200 and len(r.json()["imported"]) == 10
    assert worker.drain() == 10
    yield client
    assert data_fingerprint() == fp  # nothing wrote under data/


def quotes_by_draft(db):
    db.expire_all()
    return {q.draft_id: q for q in db.scalars(select(Quote))}


def test_expected_table_after_intake(loaded, db):
    quotes = quotes_by_draft(db)
    assert set(quotes) == set(EXPECTED)
    for did, exp in EXPECTED.items():
        q = quotes[did]
        # Decimal end to end (no float anywhere in money columns)
        assert all(isinstance(v, D) for v in (q.list_total, q.net_total, q.effective_discount_pct)), did
        assert (q.list_total, q.net_total, q.effective_discount_pct) == (D(exp["list"]), D(exp["net"]), D(exp["eff"])), did
        assert (q.status, q.approval_level) == (exp["status"], exp["level"]), did
        lines = {l.id: l for l in db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id))}
        open_flags = {
            (lines[f.line_id].line_no if f.line_id else None, f.code)
            for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id, QuoteFlag.status == "open"))
        }
        assert open_flags == exp["flags"], did
        contract = {l.line_no for l in lines.values() if l.price_source == "contract"}
        assert contract == CONTRACT_LINES.get(did, set()), did
        steps = [(s.sequence, s.assigned_to, s.original_assignee, s.status, s.routing_reason)
                 for s in db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == q.id).order_by(ApprovalStep.sequence))]
        assert steps == exp["steps"], did
        routed = db.scalars(select(AuditEvent).where(AuditEvent.quote_id == q.id, AuditEvent.action == "quote.routed")).one()
        assert routed.context["level_reason"] == exp["level_reason"], did
    dup = db.get(Draft, "DQ-24110")
    assert (dup.status, dup.duplicate_of) == ("duplicate", "DQ-24102")
    assert "DQ-24110" not in quotes
    assert db.scalars(select(Job.status).distinct()).all() == ["done"]
    # rule 2: pricing never invents a price; every line uses the reporting price, nobody edited anything yet
    assert not any(l.price_source == "manual" for l in db.scalars(select(QuoteLine)))
    # API serialises money as exact decimal strings
    r = loaded.get("/api/quotes").json()
    assert {x["draft_id"]: x["net_total"] for x in r}["DQ-24106"] == "47652.00"


# ---- drive every quote to a final state through the HTTP API ----
class Driver:
    def __init__(self, client, db):
        self.c, self.db, self.mutations = client, db, 0

    def get(self, q):
        r = self.c.get("/api/quotes/%d" % q)
        assert r.status_code == 200, r.text
        return r.json()

    def do(self, uid, q, path, action, body=None, expect=200):
        """POST as `uid`; assert status and that this request audited `action` with `uid` as actor."""
        self.c.cookies.set("user_id", uid)
        before = self.db.scalar(select(AuditEvent.id).order_by(AuditEvent.id.desc()).limit(1)) or 0
        d = self.get(q)
        r = self.c.post("/api/quotes/%d/%s" % (q, path), json=dict(body or {}, version=d["version"]))
        assert r.status_code == expect, r.text
        if expect != 200:
            return None
        self.mutations += 1
        self.db.expire_all()
        new = list(self.db.scalars(select(AuditEvent).where(AuditEvent.id > before).order_by(AuditEvent.id)))
        assert [e for e in new if e.action == action and e.actor_id == uid], (action, uid, [(e.action, e.actor_id) for e in new])
        # nothing in this request is attributed to anyone else except automatic flag bookkeeping
        assert all(e.actor_id == uid or (e.actor_id == "system" and e.action.startswith("flag.")) for e in new)
        assert all(e.quote_id == q for e in new)
        return r.json()

    def flag(self, d, code):
        return [f for f in d["flags"] if f["code"] == code and f["status"] == "open"][0]["id"]

    def resolve(self, uid, q, code, resolution, note=None):
        d = self.get(q)
        return self.do(uid, q, "flags/%d/resolve" % self.flag(d, code), "flag.resolved",
                       {"resolution": resolution, "note": note})

    def step(self, q, seq):
        return [s for s in self.get(q)["steps"] if s["sequence"] == seq and s["status"] in ("pending", "waiting")][0]

    def complete(self, uid, q):
        return self.do(uid, q, "steps/%d/complete-review" % self.step(q, 0)["id"], "step.approved")

    def approve(self, uid, q, seq, comment=None):
        return self.do(uid, q, "steps/%d/approve" % self.step(q, seq)["id"], "step.approved", {"comment": comment})

    def reject(self, uid, q, seq, comment):
        return self.do(uid, q, "steps/%d/reject" % self.step(q, seq)["id"], "step.rejected", {"comment": comment})


def assert_steps(d, expected):
    got = [(s["sequence"], s["assigned_to"], s["original_assignee"], s["status"]) for s in d["steps"] if s["status"] != "superseded"]
    assert got == expected


def test_drive_every_quote_to_final_state(loaded, db):
    ids = {did: q.id for did, q in quotes_by_draft(db).items()}
    dr = Driver(loaded, db)

    # 24101: specialist only -> S01 signs off
    dr.approve("S01", ids["DQ-24101"], 2)

    # 24102: West manager U01, then S02 signs off; U01 may not do the specialist's sign-off (rule 1)
    q = ids["DQ-24102"]
    dr.approve("U01", q, 1, "within regional authority")
    dr.do("U01", q, "steps/%d/approve" % dr.step(q, 2)["id"], "step.approved", expect=403)
    assert dr.get(q)["status"] == "pending_signoff"  # manager approval alone never completes a quote
    dr.approve("S02", q, 2)

    # 24103: RL120374 not in stock API -> backorder; then VP (26.22% > 25%), then S01
    q = ids["DQ-24103"]
    dr.resolve("S01", q, "part_not_found", "backorder", "customer accepts backorder")
    d = dr.complete("S01", q)
    assert_steps(d, [(0, "S01", "S01", "approved"), (1, "U05", "U05", "pending"), (2, "S01", "S01", "waiting")])
    assert d["status"] == "pending_approval" and d["approval_level"] == "vp_sales"
    dr.approve("U05", q, 1)
    dr.approve("S01", q, 2)

    # 24104: stale stock confirmed, VP REJECTS the 30% discount
    q = ids["DQ-24104"]
    dr.resolve("S03", q, "stale_stock", "confirmed", "stock re-confirmed with DAL by phone")
    d = dr.complete("S03", q)
    assert_steps(d, [(0, "S03", "S03", "approved"), (1, "U05", "U05", "pending"), (2, "S03", "S03", "waiting")])
    dr.do("U05", q, "steps/%d/reject" % dr.step(q, 1)["id"], "step.rejected", {"comment": " "}, expect=422)  # comment required
    d = dr.reject("U05", q, 1, "30% discount not justified for this account")
    assert d["status"] == "rejected"
    assert [s["status"] for s in d["steps"]] == ["approved", "rejected", "superseded"]

    # 24105: low confidence confirmed -> specialist only
    q = ids["DQ-24105"]
    dr.resolve("S02", q, "low_confidence", "confirmed", "grease part number checked on the RFQ PDF")
    d = dr.complete("S02", q)
    assert_steps(d, [(0, "S02", "S02", "approved"), (2, "S02", "S02", "pending")])
    assert d["status"] == "pending_signoff" and d["approval_level"] == "specialist"
    dr.approve("S02", q, 2)

    # 24106: net >= 25,000: Central manager U02 is OOO -> backup U04, then S03
    q = ids["DQ-24106"]
    dr.do("U02", q, "steps/%d/approve" % dr.step(q, 1)["id"], "step.approved", expect=403)  # OOO manager is not the assignee
    dr.approve("U04", q, 1)
    dr.approve("S03", q, 2)

    # 24107: expired contract -> accept list price; West manager U01
    q = ids["DQ-24107"]
    dr.resolve("S01", q, "expired_contract", "accepted")
    d = dr.complete("S01", q)
    assert_steps(d, [(0, "S01", "S01", "approved"), (1, "U01", "U01", "pending"), (2, "S01", "S01", "waiting")])
    dr.approve("U01", q, 1)
    dr.approve("S01", q, 2)

    # 24108: out of stock -> remove the motor line (before/after audited); still specialist only
    q = ids["DQ-24108"]
    d = dr.resolve("S02", q, "out_of_stock", "remove")
    assert (D(d["list_total"]), D(d["net_total"]), D(d["effective_discount_pct"])) == (D("450.00"), D("405.00"), D("10.0000"))
    d = dr.complete("S02", q)
    assert_steps(d, [(0, "S02", "S02", "approved"), (2, "S02", "S02", "pending")])
    dr.approve("S02", q, 2)

    # 24109: two flags confirmed; Central manager U02 OOO -> U04; then S03
    q = ids["DQ-24109"]
    dr.resolve("S03", q, "low_confidence", "confirmed", "valve size confirmed with customer")
    dr.resolve("S03", q, "stale_stock", "confirmed", "hydraulic oil stock confirmed")
    d = dr.complete("S03", q)
    assert_steps(d, [(0, "S03", "S03", "approved"), (1, "U04", "U02", "pending"), (2, "S03", "S03", "waiting")])
    assert d["steps"][1]["routing_reason"] == "discount 18.36% > 15%; U02 OOO -> U04"
    dr.approve("U04", q, 1)
    dr.approve("S03", q, 2)

    # ---- final states ----
    quotes = quotes_by_draft(db)
    assert {did: q.status for did, q in quotes.items()} == FINAL
    users = {u.id: u for u in db.scalars(select(User))}
    for did, q in quotes.items():
        steps = list(db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == q.id).order_by(ApprovalStep.sequence)))
        assert not [s for s in steps if s.status in ("pending", "waiting")], did
        if q.status == "approved":
            # rule 1: a quote specialist signed off every approved quote, as the final decision
            final = steps[-1]
            assert (final.step_type, final.status) == ("specialist_signoff", "approved"), did
            assert users[final.decided_by].role == "quote_specialist", did
        # rule 2: nobody changed a price; lines still carry the reporting prices
        assert not any(l.price_source == "manual" for l in db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id)))

    # rule 12: every action audited with the right actor; final status change attributed to the deciding user
    status_changes = {
        e.quote_id: (e.actor_id, e.after["status"])
        for e in db.scalars(select(AuditEvent).where(AuditEvent.action == "quote.status_changed").order_by(AuditEvent.id))
        if e.after["status"] in ("approved", "rejected")
    }
    assert {quotes[d].id: v for d, v in {
        "DQ-24101": ("S01", "approved"), "DQ-24102": ("S02", "approved"), "DQ-24103": ("S01", "approved"),
        "DQ-24104": ("U05", "rejected"), "DQ-24105": ("S02", "approved"), "DQ-24106": ("S03", "approved"),
        "DQ-24107": ("S01", "approved"), "DQ-24108": ("S02", "approved"), "DQ-24109": ("S03", "approved"),
    }.items()} == status_changes
    human = db.scalars(select(AuditEvent).where(AuditEvent.actor_id != "system")).all()
    assert len(human) >= dr.mutations
    edit = db.scalars(select(AuditEvent).where(AuditEvent.action == "line.edited", AuditEvent.quote_id == ids["DQ-24108"])).one()
    assert (edit.actor_id, edit.before["removed"], edit.after["removed"]) == ("S02", False, True)
    # the UI shows it too
    page = loaded.get("/audit?quote=%d" % ids["DQ-24104"]).text
    assert "step.rejected" in page and "U05" in page


# ---- stock API down for every attempt ----
def test_stock_api_down_still_produces_quotes_with_flags(client, db, worker):
    hits, sleeps = [], []

    def always_503(request):
        hits.append(request.url.params["part_numbers"])
        return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 2})

    set_stock_client(HttpStockClient(
        base_url="http://stock.invalid", client=httpx.Client(transport=httpx.MockTransport(always_503)),
        sleep=sleeps.append,
    ))  # the autouse fixture resets the client after the test
    assert client.post("/api/drafts/import-sample").status_code == 200
    worker.drain()
    db.expire_all()
    quotes = quotes_by_draft(db)
    assert set(quotes) == set(EXPECTED)  # 9 quotes + 1 duplicate: processing continued
    assert len(hits) == 9 * 3 and sleeps == [2.0] * (9 * 2)  # retry 3x per quote (2 sleeps), honouring retry_after
    assert db.scalars(select(Job.status).distinct()).all() == ["done"]
    for did, q in quotes.items():
        lines = list(db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id)))
        flagged = {f.line_id for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id, QuoteFlag.code == "stock_unavailable"))}
        assert flagged == {l.id for l in lines}, did
        assert all(l.stock_status == "unavailable" and l.stock_as_of is None for l in lines)
        assert q.status == "pending_review", did  # specialist must confirm stock
        assert (q.list_total, q.net_total) == (D(EXPECTED[did]["list"]), D(EXPECTED[did]["net"])), did  # pricing unaffected
        step = db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == q.id, ApprovalStep.status == "pending")).one()
        assert (step.sequence, step.assigned_to) == (0, q.prepared_by)
