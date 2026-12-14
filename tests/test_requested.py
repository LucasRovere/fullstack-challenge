"""Requested checks: stock API down, duplicates caught, discount edits with backup approvers and re-routing."""
from decimal import Decimal as D

from datetime import date

import httpx
import pytest
from sqlalchemy import select, update

from app.models import ApprovalStep, AuditEvent, Draft, Job, Quote, QuoteFlag, QuoteLine, User
from app.stock_client import HttpStockClient, set_stock_client
from tests.fakes import FIXTURE


def draft(draft_id, rfq, lines, created="2026-10-12T08:00:00-05:00", customer="C1001", by="S01", disc=0):
    return {
        "draft_id": draft_id, "rfq_id": rfq, "customer_id": customer, "created_at": created, "prepared_by": by,
        "proposed_discount_pct": disc,
        "lines": [{"line": i, "part_number": l[0], "quantity": l[1], "unit": l[2] if len(l) > 2 else "EA",
                   "extraction_confidence": 0.99} for i, l in enumerate(lines, start=1)],
    }


def post_drain(client, worker, d):
    r = client.post("/api/drafts", json=d)
    assert r.status_code == 201, r.text
    worker.drain()
    return r


# ================= 1. stock API down =================
def test_stock_503_every_attempt_flags_every_line_and_continues(client, db, worker):
    hits, sleeps = [], []

    def down(request):
        hits.append(request.url.params["part_numbers"])
        return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 1})

    set_stock_client(HttpStockClient(
        base_url="http://stock.invalid", client=httpx.Client(transport=httpx.MockTransport(down)), sleep=sleeps.append))
    post_drain(client, worker, draft("D1", "R1", [("RL104165", 2), ("RL171482", 3), ("RL109071", 1)]))
    assert len(hits) == 3 and len(sleeps) == 2  # one chunk, 3 attempts, 2 waits (no wait after the last)
    q = db.scalars(select(Quote)).one()
    lines = list(db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id)))
    flags = list(db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id)))
    assert {(f.code, f.line_id) for f in flags} == {("stock_unavailable", l.id) for l in lines}
    step = db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == q.id)).one()
    assert (q.status, step.step_type, step.status, step.assigned_to) == ("pending_review", "specialist_review", "pending", "S01")
    assert [(j.status, j.attempts) for j in db.scalars(select(Job))] == [("done", 1)]  # not dead, not retried by the queue
    assert q.list_total > 0  # pricing does not depend on stock
    # the specialist can clear them: confirmed (note required) then review completes
    client.cookies.set("user_id", "S01")
    for f in flags:
        r = client.post("/api/quotes/%d/flags/%d/resolve" % (q.id, f.id),
                        json={"version": client.get("/api/quotes/%d" % q.id).json()["version"],
                              "resolution": "confirmed", "note": "stock checked by phone"})
        assert r.status_code == 200, r.text


def test_stock_partial_failure_flags_only_the_failed_chunk(client, db, worker):
    calls = []

    def flaky(request):
        part = request.url.params["part_numbers"]
        calls.append(part)
        if part == "RL104165":
            return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 0})
        item = FIXTURE[part]
        return httpx.Response(200, json={"items": [item], "not_found": []})

    set_stock_client(HttpStockClient(
        base_url="http://stock.invalid", client=httpx.Client(transport=httpx.MockTransport(flaky)),
        sleep=lambda s: None, chunk_size=1))
    post_drain(client, worker, draft("D2", "R2", [("RL104165", 2), ("RL171482", 3)]))
    assert sorted(calls) == ["RL104165"] * 3 + ["RL171482"]  # 3 attempts for the failing chunk, 1 for the good one
    q = db.scalars(select(Quote)).one()
    by_part = {l.part_number: l for l in db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id))}
    assert by_part["RL104165"].stock_status == "unavailable" and by_part["RL171482"].stock_status == "in_stock"
    flagged = {f.line_id: f.code for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id))}
    assert flagged == {by_part["RL104165"].id: "stock_unavailable"}
    assert q.status == "pending_review"


# ================= 2. duplicates =================
@pytest.fixture()
def loaded(client, worker):
    client.post("/api/drafts/import-sample")
    worker.drain()
    return client


def test_sample_duplicate_has_no_quote_no_steps_and_is_audited(loaded, db):
    d = db.get(Draft, "DQ-24110")
    assert (d.status, d.duplicate_of) == ("duplicate", "DQ-24102")
    assert db.scalars(select(Quote).where(Quote.draft_id == "DQ-24110")).first() is None
    assert db.query(Quote).count() == 9
    steps_for_rfq = db.scalars(select(ApprovalStep).join(Quote, Quote.id == ApprovalStep.quote_id).where(Quote.rfq_id == "RFQ-1010")).all()
    assert {s.quote_id for s in steps_for_rfq} == {db.scalars(select(Quote.id).where(Quote.draft_id == "DQ-24102")).one()}
    ev = db.scalars(select(AuditEvent).where(AuditEvent.action == "draft.duplicate")).one()
    assert (ev.entity_id, ev.actor_id, ev.after, ev.context) == (
        "DQ-24110", "system", {"status": "duplicate", "duplicate_of": "DQ-24102"}, {"rfq_id": "RFQ-1010"})


def test_reimporting_sample_is_idempotent(loaded, db, worker):
    counts = lambda: (db.query(Quote).count(), db.query(ApprovalStep).count(), db.query(Draft).count(), db.query(Job).count())  # noqa: E731
    before = counts()
    r = loaded.post("/api/drafts/import-sample").json()
    assert r["imported"] == [] and len(r["skipped"]) == 10
    assert worker.drain() == 0
    db.expire_all()
    assert counts() == before


LINES = [("RL142504", 3, "BX"), ("RL153354", 5, "BX"), ("RL165909", 4, "PK")]  # DQ-24102


def test_new_id_same_rfq_same_lines_reordered_is_duplicate(loaded, db, worker):
    d = draft("DQ-X1", "RFQ-1010", list(reversed(LINES)), created="2026-10-12T10:00:00-05:00", customer="C1008", by="S02", disc=18)
    post_drain(loaded, worker, d)
    db.expire_all()
    x = db.get(Draft, "DQ-X1")
    assert (x.status, x.duplicate_of) == ("duplicate", "DQ-24102")
    assert db.query(Quote).count() == 9


def test_same_rfq_different_quantity_is_not_duplicate(loaded, db, worker):
    d = draft("DQ-X2", "RFQ-1010", [("RL142504", 4, "BX"), ("RL153354", 5, "BX"), ("RL165909", 4, "PK")],
              created="2026-10-12T10:00:00-05:00", customer="C1008", by="S02", disc=18)
    post_drain(loaded, worker, d)
    db.expire_all()
    assert db.get(Draft, "DQ-X2").status == "processed" and db.query(Quote).count() == 10


def test_same_rfq_and_lines_more_than_24h_later_is_not_duplicate(loaded, db, worker):
    # DQ-24102 was created 2026-10-12 08:11 -05:00; 24h01m later is outside the window
    d = draft("DQ-X3", "RFQ-1010", LINES, created="2026-10-13T08:12:00-05:00", customer="C1008", by="S02", disc=18)
    post_drain(loaded, worker, d)
    db.expire_all()
    assert db.get(Draft, "DQ-X3").status == "processed" and db.query(Quote).count() == 10


def test_exactly_24h_later_is_duplicate_current_behaviour(loaded, db, worker):
    d = draft("DQ-X4", "RFQ-1010", LINES, created="2026-10-13T08:11:00-05:00", customer="C1008", by="S02", disc=18)
    post_drain(loaded, worker, d)
    db.expire_all()
    assert db.get(Draft, "DQ-X4").status == "duplicate"  # window is inclusive: exactly 24h counts


# ================= 3. discount edits, backup approvers, re-routing =================
def get(client, q):
    r = client.get("/api/quotes/%d" % q)
    assert r.status_code == 200, r.text
    return r.json()


def qid(db, draft_id):
    db.expire_all()
    return db.scalars(select(Quote).where(Quote.draft_id == draft_id)).one().id


def trace(label, d):
    steps = "; ".join(
        "%d:%s=%s%s" % (s["sequence"], s["status"], s["assigned_to"],
                        "" if s["original_assignee"] == s["assigned_to"] else "(orig %s)" % s["original_assignee"])
        for s in d["steps"])
    print("TRACE %-34s status=%s level=%s disc=%s eff=%s net=%s | %s" % (
        label, d["status"], d["approval_level"], d["proposed_discount_pct"], d["effective_discount_pct"], d["net_total"], steps))


def live(d):
    return [s for s in d["steps"] if s["status"] in ("pending", "waiting")]


def call(client, uid, method, path, q, body=None):
    client.cookies.set("user_id", uid)
    body = dict(body or {})
    body.setdefault("version", get(client, q)["version"])
    return getattr(client, method)("/api/quotes/%d%s" % (q, path), json=body)


def set_discount(client, uid, q, pct, **kw):
    return call(client, uid, "patch", "", q, {"proposed_discount_pct": str(pct), **kw})


def act_step(client, uid, q, seq, verb="approve"):
    s = [s for s in live(get(client, q)) if s["sequence"] == seq][0]
    return call(client, uid, "post", "/steps/%d/%s" % (s["id"], verb), q, {"comment": "ok"})


def test_backup_then_discount_raised_reroutes_to_vp(loaded, db):
    q = qid(db, "DQ-24106")  # Central; U02 OOO 10/12-10/16; net 47,652 on 5% discount
    d = get(loaded, q)
    trace("a. after intake", d)
    s1 = live(d)[0]
    assert (s1["assigned_to"], s1["original_assignee"]) == ("U04", "U02") and "U02 OOO -> U04" in s1["routing_reason"]

    d = act_step(loaded, "U04", q, 1).json()  # b. backup approves
    trace("b1. U04 approved step 1", d)
    assert d["status"] == "pending_signoff"
    r = set_discount(loaded, "S03", q, 26)  # S03 raises the discount at step 2
    assert r.status_code == 200, r.text
    d = r.json()
    trace("b2. S03 raised discount to 26%", d)
    assert (D(d["proposed_discount_pct"]), D(d["effective_discount_pct"]), D(d["net_total"])) == (D(26), D("26.0000"), D("37118.40"))
    assert d["status"] == "pending_approval" and d["approval_level"] == "vp_sales"
    got = [(s["sequence"], s["status"], s["assigned_to"]) for s in d["steps"]]
    assert got == [(1, "approved", "U04"), (2, "superseded", "S03"), (1, "pending", "U05"), (2, "waiting", "S03")]
    assert any(f["code"] == "discount_changed" for f in d["flags"])
    assert act_step(loaded, "U04", q, 1).status_code == 403  # the earlier approver no longer holds the live step
    d = act_step(loaded, "U05", q, 1).json()
    trace("b3. U05 approved new step 1", d)
    d = act_step(loaded, "S03", q, 2).json()
    trace("b4. S03 signed off", d)
    assert d["status"] == "approved"

    # g. audit trail: actor and before/after for the discount, totals, effective discount and level
    ev = list(db.scalars(select(AuditEvent).where(AuditEvent.quote_id == q).order_by(AuditEvent.id)))
    dc = [e for e in ev if e.action == "quote.discount_changed"][0]
    assert dc.actor_id == "S03"
    assert D(dc.before["proposed_discount_pct"]) == 5 and D(dc.after["proposed_discount_pct"]) == 26
    assert (dc.before["net_total"], dc.after["net_total"]) == ("47652.00", "37118.40")
    assert (D(dc.before["effective_discount_pct"]), dc.after["effective_discount_pct"]) == (5, "26.0000")
    rt = [e for e in ev if e.action == "quote.routed"][-1]
    assert (rt.actor_id, rt.before["approval_level"], rt.after["approval_level"]) == ("S03", "regional_manager", "vp_sales")
    assert [(e.actor_id, e.after["status"]) for e in ev if e.action == "step.superseded"] == [("S03", "superseded")]
    assert [(e.actor_id, e.action) for e in ev if e.action.startswith("flag.")] == [("S03", "flag.raised")]
    actors = [(e.action, e.actor_id) for e in ev if e.action in ("step.approved", "quote.discount_changed")]
    assert actors == [("step.approved", "U04"), ("quote.discount_changed", "S03"), ("step.approved", "U05"), ("step.approved", "S03")]
    for e in ev:
        print("AUDIT", e.id, e.actor_id, e.action, e.before, e.after)


def test_discount_lowered_still_goes_to_regional_manager(loaded, db):
    q = qid(db, "DQ-24106")
    act_step(loaded, "U04", q, 1)
    d = set_discount(loaded, "S03", q, 10).json()  # 10% < 15%
    trace("c. S03 lowered discount to 10%", d)
    assert D(d["effective_discount_pct"]) == D("10.0000") and d["status"] == "pending_approval"
    s1 = live(d)[0]
    assert (s1["sequence"], s1["assigned_to"], s1["original_assignee"], s1["required_role"]) == (1, "U04", "U02", "regional_manager")
    assert "discount changed by a specialist" in s1["routing_reason"] and "U02 OOO -> U04" in s1["routing_reason"]


def test_discount_change_alone_forces_manager_even_when_small_and_low(loaded, db):
    q = qid(db, "DQ-24101")  # 8%, net 435.23: specialist only; West manager is U01
    assert [s["sequence"] for s in live(get(loaded, q))] == [2]
    d = set_discount(loaded, "S01", q, 6).json()
    trace("c2. DQ-24101 lowered to 6%", d)
    assert D(d["effective_discount_pct"]) < 15 and D(d["net_total"]) < 25000
    s1 = live(d)[0]
    assert (s1["sequence"], s1["assigned_to"]) == (1, "U01")
    assert s1["routing_reason"] == "discount changed by a specialist needs approval by a different person"
    assert act_step(loaded, "S01", q, 2).status_code == 409  # cannot sign off before the manager
    act_step(loaded, "U01", q, 1)
    assert act_step(loaded, "S01", q, 2).json()["status"] == "approved"


def test_discount_edit_at_step_zero_defers_routing_to_review(loaded, db):
    q = qid(db, "DQ-24105")  # flagged, 5%
    d = set_discount(loaded, "S02", q, 7).json()
    assert d["status"] == "pending_review" and [s["sequence"] for s in live(d)] == [0]
    f = [f for f in d["flags"] if f["code"] == "low_confidence"][0]
    call(loaded, "S02", "post", "/flags/%d/resolve" % f["id"], q, {"resolution": "confirmed", "note": "checked"})
    d = call(loaded, "S02", "post", "/steps/%d/complete-review" % live(get(loaded, q))[0]["id"], q).json()
    trace("c3. DQ-24105 after review", d)
    assert d["status"] == "pending_approval"
    s1 = live(d)[0]  # C1004 is Central: U02 is OOO -> U04
    assert (s1["required_role"], s1["assigned_to"], s1["original_assignee"]) == ("regional_manager", "U04", "U02")


def ooo(session_factory, user_id, backup=None):
    with session_factory() as s:
        vals = {"out_of_office_from": date(2026, 10, 12), "out_of_office_to": date(2026, 10, 16)}
        if backup:
            vals["backup_approver_id"] = backup
        s.execute(update(User).where(User.id == user_id).values(**vals))
        s.commit()


def test_backup_chain_u02_u04_u05(client, db, worker, session_factory):
    ooo(session_factory, "U04")
    client.post("/api/drafts/import-sample")
    worker.drain()
    d = get(client, qid(db, "DQ-24106"))
    trace("d1. U02 and U04 OOO", d)
    s1 = live(d)[0]
    assert (s1["assigned_to"], s1["original_assignee"]) == ("U05", "U02")
    assert "U02 OOO -> U04 OOO -> U05" in s1["routing_reason"]
    assert not [f for f in d["flags"] if f["code"] == "no_available_approver"]


def test_backup_cycle_raises_no_available_approver(client, db, worker, session_factory):
    ooo(session_factory, "U04", backup="U02")  # U02 -> U04 -> U02
    client.post("/api/drafts/import-sample")
    worker.drain()
    d = get(client, qid(db, "DQ-24106"))
    trace("d2. cycle U02 <-> U04", d)
    s1 = live(d)[0]
    assert (s1["assigned_to"], s1["original_assignee"]) == ("U02", "U02") and "cycle" in s1["routing_reason"]
    assert [f["status"] for f in d["flags"] if f["code"] == "no_available_approver"] == ["open"]


def test_specialist_ooo_steps_go_to_backup(client, db, worker, session_factory):
    ooo(session_factory, "S03")  # backup S01
    client.post("/api/drafts/import-sample")
    worker.drain()
    d = get(client, qid(db, "DQ-24106"))  # prepared by S03
    trace("e1. S03 OOO, DQ-24106", d)
    s2 = [s for s in d["steps"] if s["sequence"] == 2][0]
    assert (s2["assigned_to"], s2["original_assignee"]) == ("S01", "S03")
    d = get(client, qid(db, "DQ-24104"))  # flagged, prepared by S03
    trace("e2. S03 OOO, DQ-24104", d)
    s0 = live(d)[0]
    assert (s0["sequence"], s0["assigned_to"], s0["original_assignee"]) == (0, "S01", "S03")
    # the backup acts, the OOO original cannot
    q = qid(db, "DQ-24106")
    act_step(client, "U04", q, 1)
    assert act_step(client, "S03", q, 2).status_code == 403
    assert act_step(client, "S01", q, 2).json()["status"] == "approved"


def test_discount_permissions_and_conflicts(loaded, db):
    q = qid(db, "DQ-24106")
    assert set_discount(loaded, "U04", q, 20).status_code == 403  # assigned manager may not change the discount
    assert set_discount(loaded, "U05", q, 20).status_code == 403
    assert set_discount(loaded, "S01", q, 20).status_code == 403  # specialist who is not the assignee
    loaded.cookies.clear()
    assert loaded.patch("/api/quotes/%d" % q, json={"version": 1, "proposed_discount_pct": "20"}).status_code == 401
    act_step(loaded, "U04", q, 1)
    v = get(loaded, q)["version"]
    assert set_discount(loaded, "S03", q, 20, version=v - 1).status_code == 409  # stale version
    assert set_discount(loaded, "S03", q, 5).status_code == 422  # unchanged
    assert set_discount(loaded, "S03", q, 101).status_code == 422
    assert set_discount(loaded, "S03", q, -1).status_code == 422
    assert get(loaded, q)["version"] == v  # nothing changed by failures
    assert set_discount(loaded, "S03", q, 20).status_code == 200
    act_step(loaded, "U04", q, 1)
    act_step(loaded, "S03", q, 2)
    assert set_discount(loaded, "S03", q, 30).status_code == 409  # approved quotes are read-only


def test_discount_form_on_detail_page(loaded, db):
    q = qid(db, "DQ-24101")
    loaded.cookies.set("user_id", "S01")
    assert "/discount" in loaded.get("/quotes/%d" % q).text
    r = loaded.post("/quotes/%d/discount" % q, data={"version": 1, "proposed_discount_pct": "6"}, follow_redirects=False)
    assert r.status_code == 303
    assert D(get(loaded, q)["proposed_discount_pct"]) == 6
    r = loaded.post("/quotes/%d/discount" % q, data={"version": 2, "proposed_discount_pct": "abc"})
    assert r.status_code == 422 and "must be a number" in r.text
    loaded.cookies.set("user_id", "U01")
    r = loaded.post("/quotes/%d/discount" % q, data={"version": 2, "proposed_discount_pct": "7"})
    assert r.status_code == 403
