from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.models import ApprovalStep, AuditEvent, Quote, QuoteFlag, QuoteLine
from app.routing import approval_level
from app.rules import load_rules


@pytest.fixture()
def loaded(client, worker):
    client.post("/api/drafts/import-sample")
    worker.drain()
    return client


def as_user(client, uid):
    client.cookies.set("user_id", uid)


def qid(db, draft_id):
    return db.scalars(select(Quote).where(Quote.draft_id == draft_id)).one().id


def get(client, q):
    r = client.get("/api/quotes/%d" % q)
    assert r.status_code == 200, r.text
    return r.json()


def pending(d):
    return [s for s in d["steps"] if s["status"] == "pending"]


def step_for(d, seq):
    return [s for s in d["steps"] if s["sequence"] == seq and s["status"] in ("pending", "waiting")][0]


def act(client, uid, path, q, body=None, method="post", **extra):
    as_user(client, uid)
    d = get(client, q)
    body = dict(body or {}, version=d["version"], **extra)
    return getattr(client, method)("/api/quotes/%d/%s" % (q, path), json=body)


def approve(client, uid, q, seq, comment=None):
    d = get(client, q)
    return act(client, uid, "steps/%d/approve" % step_for(d, seq)["id"], q, {"comment": comment})


def complete(client, uid, q):
    d = get(client, q)
    return act(client, uid, "steps/%d/complete-review" % step_for(d, 0)["id"], q)


def flag_id(d, code, line_no=None):
    lines = {l["id"]: l["line_no"] for l in d["lines"]}
    return [f for f in d["flags"] if f["code"] == code and f["status"] == "open"
            and (line_no is None or lines.get(f["line_id"]) == line_no)][0]["id"]


def resolve(client, uid, q, code, resolution, line_no=None, **kw):
    d = get(client, q)
    return act(client, uid, "flags/%d/resolve" % flag_id(d, code, line_no), q, {"resolution": resolution, **kw})


def line_id(d, line_no):
    return [l["id"] for l in d["lines"] if l["line_no"] == line_no][0]


def audit_of(db, q, action=None):
    s = select(AuditEvent).where(AuditEvent.quote_id == q).order_by(AuditEvent.id)
    if action:
        s = s.where(AuditEvent.action == action)
    return list(db.scalars(s))


# ---- read API ----
def test_list_detail_audit(loaded, db):
    q = qid(db, "DQ-24101")
    assert len(loaded.get("/api/quotes").json()) == 9
    d = get(loaded, q)
    assert d["status"] == "pending_signoff" and d["version"] == 1
    assert len(d["lines"]) == 3 and d["steps"][0]["assigned_to"] == "S01"
    assert loaded.get("/api/quotes/%d/audit" % q).json()[0]["action"] == "quote.created"
    assert loaded.get("/api/quotes/9999").status_code == 404


def test_mutations_need_login(loaded, db):
    q = qid(db, "DQ-24101")
    loaded.cookies.clear()
    s = get(loaded, q)["steps"][0]["id"]
    r = loaded.post("/api/quotes/%d/steps/%d/approve" % (q, s), json={"version": 1})
    assert r.status_code == 401


# ---- full flows ----
def test_specialist_only_flow(loaded, db):
    q = qid(db, "DQ-24101")
    r = approve(loaded, "S01", q, 2, "looks good")
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "approved" and d["version"] == 2
    assert d["steps"][0]["status"] == "approved" and d["steps"][0]["comment"] == "looks good"
    acts = [e.action for e in audit_of(db, q)]
    assert "step.approved" in acts and "quote.status_changed" in acts
    ev = audit_of(db, q, "step.approved")[0]
    assert ev.actor_id == "S01" and ev.before["status"] == "pending" and ev.after["status"] == "approved"
    sc = audit_of(db, q, "quote.status_changed")[0]
    assert sc.before == {"status": "pending_signoff"} and sc.after == {"status": "approved"}


def test_manager_path(loaded, db):
    q = qid(db, "DQ-24102")
    d = get(loaded, q)
    assert d["status"] == "pending_approval" and step_for(d, 1)["assigned_to"] == "U01"
    r = approve(loaded, "U01", q, 1)
    assert r.json()["status"] == "pending_signoff"
    assert step_for(r.json(), 2)["status"] == "pending"
    r = approve(loaded, "S02", q, 2)
    assert r.json()["status"] == "approved"


def test_ooo_backup_path(loaded, db):
    q = qid(db, "DQ-24106")
    s1 = step_for(get(loaded, q), 1)
    assert (s1["assigned_to"], s1["original_assignee"]) == ("U04", "U02")
    assert "U02 OOO -> U04" in s1["routing_reason"]
    assert approve(loaded, "U02", q, 1).status_code == 403  # the original is out: not theirs to act on
    assert approve(loaded, "U04", q, 1).status_code == 200
    assert approve(loaded, "S03", q, 2).json()["status"] == "approved"


def test_flagged_flow_low_confidence(loaded, db):
    q = qid(db, "DQ-24105")
    d = get(loaded, q)
    assert d["status"] == "pending_review" and pending(d)[0]["sequence"] == 0
    # confirmed needs a note
    r = resolve(loaded, "S02", q, "low_confidence", "confirmed")
    assert r.status_code == 422
    # still blocked while the flag is open
    assert complete(loaded, "S02", q).status_code == 409
    r = resolve(loaded, "S02", q, "low_confidence", "confirmed", note="checked against the RFQ")
    assert r.status_code == 200
    f = [f for f in r.json()["flags"] if f["code"] == "low_confidence"][0]
    assert (f["status"], f["resolution"], f["resolved_by"], f["note"]) == ("resolved", "confirmed", "S02", "checked against the RFQ")
    r = complete(loaded, "S02", q)
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "pending_signoff" and step_for(d, 2)["assigned_to"] == "S02"
    assert [s["status"] for s in d["steps"] if s["sequence"] == 0] == ["approved"]
    assert approve(loaded, "S02", q, 2).json()["status"] == "approved"
    res = audit_of(db, q, "flag.resolved")[0]
    assert res.before["status"] == "open" and res.after["resolution"] == "confirmed"


def test_flagged_vp_flow_stale_stock(loaded, db):
    q = qid(db, "DQ-24104")  # 30% discount, stale stock: step 0 then VP then sign-off
    assert resolve(loaded, "S03", q, "stale_stock", "confirmed", note="called the warehouse").status_code == 200
    d = complete(loaded, "S03", q).json()
    assert d["status"] == "pending_approval" and step_for(d, 1)["assigned_to"] == "U05"
    assert approve(loaded, "U05", q, 1).json()["status"] == "pending_signoff"
    assert approve(loaded, "S03", q, 2).json()["status"] == "approved"


def test_remove_resolution_reprices(loaded, db):
    q = qid(db, "DQ-24103")
    before = get(loaded, q)
    r = resolve(loaded, "S01", q, "part_not_found", "remove", line_no=3)
    assert r.status_code == 200
    d = r.json()
    assert [l["removed"] for l in d["lines"] if l["line_no"] == 3] == [True]
    assert D(d["net_total"]) < D(before["net_total"]) and d["version"] == before["version"] + 1
    ev = audit_of(db, q, "line.edited")[0]
    assert ev.before["removed"] is False and ev.after["removed"] is True
    rp = audit_of(db, q, "quote.repriced")[-1]
    assert rp.before["net_total"] == before["net_total"] and rp.after["net_total"] == d["net_total"]


def test_backorder_and_accepted(loaded, db):
    q = qid(db, "DQ-24108")
    assert resolve(loaded, "S02", q, "out_of_stock", "backorder").status_code == 200
    assert complete(loaded, "S02", q).status_code == 200


def test_substitute_reprices_and_rechecks_stock(loaded, db, stock_client):
    q = qid(db, "DQ-24108")
    before = get(loaded, q)
    old = [l for l in before["lines"] if l["line_no"] == 1][0]
    assert old["stock_status"] == "out_of_stock"
    assert resolve(loaded, "S02", q, "out_of_stock", "substitute", line_no=1).status_code == 422  # needs a part
    r = resolve(loaded, "S02", q, "out_of_stock", "substitute", line_no=1, part_number="RL104165")
    assert r.status_code == 200, r.text
    d = r.json()
    new = [l for l in d["lines"] if l["line_no"] == 1][0]
    assert new["part_number"] == "RL104165" and new["stock_status"] == "in_stock"
    assert new["list_price"] != old["list_price"] and new["line_net_total"] != old["line_net_total"]
    assert ["RL104165"] in stock_client.calls
    assert all(f["status"] == "resolved" for f in d["flags"] if f["code"] == "out_of_stock")
    ev = audit_of(db, q, "line.edited")[0]
    assert ev.before["part_number"] == "RL110322" and ev.after["part_number"] == "RL104165"


def test_substitute_with_unknown_part_reopens(loaded, db):
    q = qid(db, "DQ-24108")
    r = resolve(loaded, "S02", q, "out_of_stock", "substitute", line_no=1, part_number="RL000000")
    assert r.status_code == 200
    codes = {(f["code"], f["status"]) for f in r.json()["flags"] if f["line_id"] is not None}
    assert ("part_not_found", "open") in codes
    assert complete(loaded, "S02", q).status_code == 409


def test_resolve_needs_line_for_remove(loaded, db):
    q = qid(db, "DQ-24105")
    d = get(loaded, q)
    r = act(loaded, "S02", "flags/%d/resolve" % flag_id(d, "low_confidence"), q, {"resolution": "bogus"})
    assert r.status_code == 422


# ---- reject ----
def test_reject_requires_comment_and_final(loaded, db):
    q = qid(db, "DQ-24102")
    sid = step_for(get(loaded, q), 1)["id"]
    assert act(loaded, "U01", "steps/%d/reject" % sid, q, {"comment": "  "}).status_code == 422
    assert act(loaded, "U01", "steps/%d/reject" % sid, q).status_code == 422
    r = act(loaded, "U01", "steps/%d/reject" % sid, q, {"comment": "discount too deep"})
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "rejected"
    assert sorted(s["status"] for s in d["steps"]) == ["rejected", "superseded"]
    superseded = [s for s in d["steps"] if s["status"] == "superseded"][0]["id"]
    assert act(loaded, "S02", "steps/%d/approve" % superseded, q).status_code == 409  # final quote
    ev = audit_of(db, q, "step.rejected")[0]
    assert ev.after["comment"] == "discount too deep" and ev.before["status"] == "pending"


def test_reject_at_signoff(loaded, db):
    q = qid(db, "DQ-24101")
    sid = step_for(get(loaded, q), 2)["id"]
    assert act(loaded, "S01", "steps/%d/reject" % sid, q, {"comment": "customer withdrew"}).json()["status"] == "rejected"


# ---- permissions ----
def test_wrong_user_cannot_act(loaded, db):
    q = qid(db, "DQ-24101")
    s = step_for(get(loaded, q), 2)["id"]
    assert act(loaded, "S02", "steps/%d/approve" % s, q).status_code == 403
    assert act(loaded, "S02", "steps/%d/reject" % s, q, {"comment": "x"}).status_code == 403
    assert act(loaded, "U01", "steps/%d/approve" % s, q).status_code == 403
    assert get(loaded, q)["status"] == "pending_signoff"
    assert get(loaded, q)["version"] == 1


def test_wrong_user_cannot_resolve_or_edit(loaded, db):
    q = qid(db, "DQ-24105")
    d = get(loaded, q)
    r = act(loaded, "S01", "flags/%d/resolve" % flag_id(d, "low_confidence"), q, {"resolution": "accepted"})
    assert r.status_code == 403
    r = act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"quantity": 5}, method="patch")
    assert r.status_code == 403


def test_manager_cannot_edit_lines(loaded, db):
    q = qid(db, "DQ-24102")
    d = get(loaded, q)
    r = act(loaded, "U01", "lines/%d" % line_id(d, 1), q, {"quantity": 1}, method="patch")
    assert r.status_code == 403
    assert "specialist" in r.json()["detail"]


def test_complete_review_wrong_step_kinds(loaded, db):
    q = qid(db, "DQ-24105")
    s0 = step_for(get(loaded, q), 0)["id"]
    assert act(loaded, "S02", "steps/%d/approve" % s0, q).status_code == 422
    q2 = qid(db, "DQ-24101")
    s2 = step_for(get(loaded, q2), 2)["id"]
    assert act(loaded, "S01", "steps/%d/complete-review" % s2, q2).status_code == 422


# ---- edits ----
def test_edit_at_step_zero_does_not_route(loaded, db):
    q = qid(db, "DQ-24105")
    d = get(loaded, q)
    r = act(loaded, "S02", "lines/%d" % line_id(d, 1), q, {"quantity": 60}, method="patch")
    assert r.status_code == 200
    d2 = r.json()
    assert [l["quantity"] for l in d2["lines"] if l["line_no"] == 1] == [60]
    assert D(d2["net_total"]) > D(d["net_total"])
    assert d2["status"] == "pending_review" and len(d2["steps"]) == len(d["steps"])


def test_edit_at_step2_supersedes_and_reroutes(loaded, db):
    q = qid(db, "DQ-24101")  # West, specialist only
    d = get(loaded, q)
    r = act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"quantity": 100000}, method="patch")
    assert r.status_code == 200, r.text
    d2 = r.json()
    assert D(d2["net_total"]) >= 25000
    assert d2["status"] == "pending_approval" and d2["approval_level"] == "regional_manager"
    statuses = [(s["sequence"], s["status"]) for s in d2["steps"]]
    assert statuses == [(2, "superseded"), (1, "pending"), (2, "waiting")]
    assert step_for(d2, 1)["assigned_to"] == "U01"
    assert d2["version"] > d["version"]
    sup = audit_of(db, q, "step.superseded")[0]
    assert sup.before == {"status": "pending"} and sup.after == {"status": "superseded"} and sup.actor_id == "S01"
    assert approve(loaded, "U01", q, 1).status_code == 200
    assert approve(loaded, "S01", q, 2).json()["status"] == "approved"


def test_edit_at_step2_can_go_back_to_review(loaded, db):
    q = qid(db, "DQ-24101")
    d = get(loaded, q)
    # swap in an unknown part: part_not_found flag -> step 0 again
    r = act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"part_number": "RL000000"}, method="patch")
    d2 = r.json()
    assert d2["status"] == "pending_review" and pending(d2)[0]["sequence"] == 0
    assert any(f["code"] == "part_not_found" and f["status"] == "open" for f in d2["flags"])


def test_manual_price_forces_regional_manager(loaded, db):
    q = qid(db, "DQ-24101")  # 8% discount, specialist-only
    d = get(loaded, q)
    price = D(d["lines"][0]["unit_price"])
    r = act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"unit_price": str(price)}, method="patch")
    assert r.status_code == 200, r.text
    d2 = r.json()
    assert D(d2["effective_discount_pct"]) <= 15 and D(d2["net_total"]) < 25000
    l1 = d2["lines"][0]
    assert l1["price_source"] == "manual"
    assert any(f["code"] == "manual_price" and f["status"] == "open" for f in d2["flags"])
    # manual_price does not send it back to step 0; it goes to the regional manager instead
    assert d2["status"] == "pending_approval" and d2["approval_level"] == "regional_manager"
    s1 = step_for(d2, 1)
    assert s1["assigned_to"] == "U01" and "manual price" in s1["routing_reason"]
    assert approve(loaded, "S01", q, 2).status_code == 409  # own step, but still waiting for the manager
    assert approve(loaded, "U01", q, 1).status_code == 200
    assert approve(loaded, "S01", q, 2).json()["status"] == "approved"
    ev = audit_of(db, q, "line.edited")[0]
    assert ev.after["price_source"] == "manual"
    assert audit_of(db, q, "flag.raised")[-1].after["code"] == "manual_price"


def test_manual_price_at_step_zero_then_review(loaded, db):
    q = qid(db, "DQ-24105")  # low confidence; eff 5%
    d = get(loaded, q)
    assert act(loaded, "S02", "lines/%d" % line_id(d, 1), q, {"unit_price": d["lines"][0]["unit_price"]}, method="patch").status_code == 200
    assert resolve(loaded, "S02", q, "low_confidence", "accepted").status_code == 200
    d = complete(loaded, "S02", q).json()  # manual_price flag still open but non-blocking
    assert d["status"] == "pending_approval" and step_for(d, 1)["required_role"] == "regional_manager"


def test_remove_line_via_edit(loaded, db):
    q = qid(db, "DQ-24101")
    d = get(loaded, q)
    r = act(loaded, "S01", "lines/%d" % line_id(d, 3), q, {"remove": True}, method="patch")
    assert r.status_code == 200
    d2 = r.json()
    assert [l["removed"] for l in d2["lines"]] == [False, False, True]
    assert D(d2["net_total"]) < D(d["net_total"])
    # removed line cannot be edited again
    assert act(loaded, "S01", "lines/%d" % line_id(d, 3), q, {"quantity": 2}, method="patch").status_code == 422
    # no-op and invalid edits
    assert act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {}, method="patch").status_code == 422
    assert act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"quantity": 0}, method="patch").status_code == 422
    assert act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"unit_price": "-1"}, method="patch").status_code == 422


# ---- optimistic lock and read-only ----
def test_version_conflict(loaded, db):
    q = qid(db, "DQ-24101")
    as_user(loaded, "S01")
    s = step_for(get(loaded, q), 2)["id"]
    r = loaded.post("/api/quotes/%d/steps/%d/approve" % (q, s), json={"version": 99})
    assert r.status_code == 409 and "version" in r.json()["detail"]
    assert get(loaded, q)["status"] == "pending_signoff"
    d = get(loaded, q)
    assert loaded.patch("/api/quotes/%d/lines/%d" % (q, line_id(d, 1)), json={"version": 0, "quantity": 2}).status_code == 409
    assert audit_of(db, q, "step.approved") == []


def test_stale_version_after_other_change(loaded, db):
    q = qid(db, "DQ-24105")
    d = get(loaded, q)
    assert act(loaded, "S02", "lines/%d" % line_id(d, 1), q, {"quantity": 31}, method="patch").status_code == 200
    r = loaded.patch("/api/quotes/%d/lines/%d" % (q, line_id(d, 1)), json={"version": d["version"], "quantity": 32})
    assert r.status_code == 409


def test_approved_and_rejected_quotes_are_read_only(loaded, db):
    q = qid(db, "DQ-24101")
    d0 = get(loaded, q)
    approve(loaded, "S01", q, 2)
    d = get(loaded, q)
    sid = d["steps"][0]["id"]
    assert act(loaded, "S01", "steps/%d/approve" % sid, q).status_code == 409
    assert act(loaded, "S01", "steps/%d/reject" % sid, q, {"comment": "x"}).status_code == 409
    assert act(loaded, "S01", "lines/%d" % line_id(d, 1), q, {"quantity": 2}, method="patch").status_code == 409
    fid = None
    q2 = qid(db, "DQ-24105")
    d2 = get(loaded, q2)
    s0 = step_for(d2, 0)["id"]
    fid = flag_id(d2, "low_confidence")
    act(loaded, "S02", "steps/%d/reject" % s0, q2, {"comment": "bad extraction"})
    assert act(loaded, "S02", "flags/%d/resolve" % fid, q2, {"resolution": "accepted"}).status_code == 409
    assert get(loaded, q2)["status"] == "rejected"


def test_child_must_belong_to_quote(loaded, db):
    q1, q2 = qid(db, "DQ-24101"), qid(db, "DQ-24105")
    s = step_for(get(loaded, q2), 0)["id"]
    as_user(loaded, "S02")
    r = loaded.post("/api/quotes/%d/steps/%d/approve" % (q1, s), json={"version": 1})
    assert r.status_code == 404


def test_audit_trail_after_full_flow(loaded, db):
    q = qid(db, "DQ-24105")
    resolve(loaded, "S02", q, "low_confidence", "confirmed", note="ok")
    complete(loaded, "S02", q)
    approve(loaded, "S02", q, 2)
    r = loaded.get("/api/quotes/%d/audit" % q).json()
    by = [(e["action"], e["actor_id"]) for e in r]
    assert ("flag.resolved", "S02") in by and ("step.approved", "S02") in by and ("quote.routed", "S02") in by
    assert r[-1]["action"] == "quote.status_changed" and r[-1]["after"] == {"status": "approved"}
    routed = [e for e in r if e["action"] == "quote.routed"]
    assert routed[-1]["before"]["status"] == "pending_review" and routed[-1]["after"]["status"] == "pending_signoff"


# ---- routing unit ----
def test_approval_level_manual_price():
    rules = load_rules()
    lvl, reason = approval_level(rules, D("5"), D("1000"), manual_price=True)
    assert lvl == "regional_manager" and "manual price" in reason
    assert approval_level(rules, D("5"), D("1000"))[0] == "specialist"
    assert approval_level(rules, D("30"), D("1000"), manual_price=True)[0] == "vp_sales"
    assert approval_level(rules, D("20"), D("1000"), manual_price=True)[1].startswith("discount 20.00% > 15%")


# ---- UI ----
def test_inbox_and_detail_pages(loaded, db):
    as_user(loaded, "S02")
    r = loaded.get("/inbox")
    assert r.status_code == 200
    assert "DQ-24105" in r.text and "DQ-24102" not in r.text  # step 2 for DQ-24102 is only waiting
    assert 'href="/quotes/%d"' % qid(db, "DQ-24105") in r.text
    assert 'Inbox <span class="badge">' in r.text
    q = qid(db, "DQ-24105")
    page = loaded.get("/quotes/%d" % q)
    assert page.status_code == 200
    for needle in ("Rules version", "2026-10-r1", "low_confidence", "complete-review", "Reject", "Audit",
                   "specialist_review", "Resolve", "Edit lines", "CDT", "DAL"):
        assert needle in page.text, needle
    as_user(loaded, "S01")
    other = loaded.get("/quotes/%d" % q)
    assert "Complete review" not in other.text and "Resolve</button>" not in other.text


def test_login_lands_on_inbox(loaded):
    r = loaded.post("/login", data={"user_id": "S01"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/inbox"
    loaded.cookies.clear()
    assert loaded.get("/inbox", follow_redirects=False).status_code == 303


def test_quotes_list_links_to_detail(loaded, db):
    r = loaded.get("/quotes")
    assert 'href="/quotes/%d"' % qid(db, "DQ-24101") in r.text


def test_ui_forms_flow_and_errors(loaded, db):
    q = qid(db, "DQ-24105")
    as_user(loaded, "S02")
    v = get(loaded, q)["version"]
    fid = flag_id(get(loaded, q), "low_confidence")
    # 422: confirmed without a note, shown on the page
    r = loaded.post("/quotes/%d/flags/%d/resolve" % (q, fid), data={"version": v, "resolution": "confirmed"})
    assert r.status_code == 422 and "requires a note" in r.text and 'role="alert"' in r.text
    r = loaded.post("/quotes/%d/flags/%d/resolve" % (q, fid), data={"version": v, "resolution": "confirmed", "note": "ok"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/quotes/%d" % q
    # 409: stale version
    r = loaded.post("/quotes/%d/steps/%d/complete-review" % (q, step_for(get(loaded, q), 0)["id"]), data={"version": v})
    assert r.status_code == 409 and "changed by someone else" in r.text
    # 403: wrong user
    as_user(loaded, "S01")
    d = get(loaded, q)
    r = loaded.post("/quotes/%d/steps/%d/complete-review" % (q, step_for(d, 0)["id"]), data={"version": d["version"]})
    assert r.status_code == 403 and "not S01" in r.text
    # happy path through the forms
    as_user(loaded, "S02")
    d = get(loaded, q)
    r = loaded.post("/quotes/%d/steps/%d/complete-review" % (q, step_for(d, 0)["id"]), data={"version": d["version"]},
                    follow_redirects=False)
    assert r.status_code == 303
    d = get(loaded, q)
    r = loaded.post("/quotes/%d/steps/%d/approve" % (q, step_for(d, 2)["id"]), data={"version": d["version"], "comment": "ok"})
    assert r.status_code == 200 and "approved" in r.text and "Approve</button>" not in r.text


def test_ui_edit_form_and_bad_input(loaded, db):
    q = qid(db, "DQ-24101")
    as_user(loaded, "S01")
    d = get(loaded, q)
    base = "/quotes/%d/lines/%d/edit" % (q, line_id(d, 1))
    r = loaded.post(base, data={"version": d["version"], "quantity": "abc"})
    assert r.status_code == 422 and "whole number" in r.text
    r = loaded.post(base, data={"version": d["version"], "unit_price": "x"})
    assert r.status_code == 422 and "must be a number" in r.text
    r = loaded.post(base, data={"version": d["version"], "unit_price": "10"}, follow_redirects=False)
    assert r.status_code == 303
    page = loaded.get("/quotes/%d" % q).text
    assert "manual_price" in page and "line.edited" in page and "pending_approval" in page


def test_ui_reject_requires_comment(loaded, db):
    q = qid(db, "DQ-24102")
    as_user(loaded, "U01")
    d = get(loaded, q)
    path = "/quotes/%d/steps/%d/reject" % (q, step_for(d, 1)["id"])
    r = loaded.post(path, data={"version": d["version"], "comment": ""})
    assert r.status_code == 422 and "requires a comment" in r.text
    r = loaded.post(path, data={"version": d["version"], "comment": "no"})
    assert r.status_code == 200 and "rejected" in r.text


def test_detail_404(loaded):
    assert loaded.get("/quotes/999").status_code == 404
