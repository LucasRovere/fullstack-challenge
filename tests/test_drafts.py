import json
from datetime import datetime, timedelta, timezone

from app.audit import SYSTEM
from app.intake import SAMPLE_PATH, DraftIn, lines_hash
from app.models import AuditEvent, Draft, Job


def sample():
    return json.loads(SAMPLE_PATH.read_text())["drafts"]


def expected_duplicates(drafts):
    """Independent derivation from the data: same rfq_id + same sorted lines, other draft created 0-24h earlier."""

    def key(d):
        return d["rfq_id"], sorted((l["part_number"], l["quantity"], l["unit"]) for l in d["lines"])

    def ts(d):
        return datetime.fromisoformat(d["created_at"])

    out = {}
    for d in drafts:
        for o in drafts:
            if o is not d and key(o) == key(d) and timedelta(0) <= ts(d) - ts(o) <= timedelta(hours=24):
                out.setdefault(d["draft_id"], o["draft_id"])
    return out


def make(draft_id="DQ-X1", rfq="RFQ-X", created="2026-10-12T08:00:00-05:00", lines=None, **kw):
    d = {
        "draft_id": draft_id, "rfq_id": rfq, "customer_id": "C1001", "created_at": created,
        "prepared_by": "S01", "proposed_discount_pct": 5,
        "lines": lines if lines is not None else [{"line": 1, "part_number": "RL104165", "quantity": 2, "unit": "EA"}],
    }
    d.update(kw)
    return d


def post(client, d):
    return client.post("/api/drafts", json=d)


def statuses(db):
    db.expire_all()
    return {d.id: (d.status, d.duplicate_of) for d in db.query(Draft)}


def test_sample_expected_duplicates_derived_from_data():
    exp = expected_duplicates(sample())
    assert exp == {"DQ-24110": "DQ-24102"}  # RFQ-1010, identical lines, 08:11 -> 09:25 same day


def test_post_draft_saves_enqueues_audits(client, db):
    r = post(client, make())
    assert r.status_code == 201 and r.json()["status"] == "received"
    d = db.get(Draft, "DQ-X1")
    assert d.created_at == datetime(2026, 10, 12, 13, 0) and d.lines_hash
    job = db.query(Job).one()
    assert job.job_type == "process_draft" and job.payload == {"draft_id": "DQ-X1"} and job.status == "queued"
    ev = db.query(AuditEvent).one()
    assert (ev.action, ev.actor_id, ev.entity_id) == ("draft.received", SYSTEM, "DQ-X1")


def test_actor_is_selected_user(client, db):
    client.post("/login", data={"user_id": "S02"})
    post(client, make())
    assert db.query(AuditEvent).one().actor_id == "S02"


def test_post_draft_errors(client):
    assert post(client, make()).status_code == 201
    assert post(client, make()).status_code == 409
    assert post(client, make("DQ-X2", customer_id="NOPE")).status_code == 422
    assert post(client, make("DQ-X3", prepared_by="NOPE")).status_code == 422
    assert post(client, make("DQ-X4", lines=[])).status_code == 422
    assert client.get("/api/drafts/NOPE").status_code == 404


def test_import_sample_and_drain(client, db, worker):
    r = client.post("/api/drafts/import-sample")
    assert r.status_code == 200 and len(r.json()["imported"]) == 10 and r.json()["skipped"] == []
    again = client.post("/api/drafts/import-sample").json()
    assert again["imported"] == [] and len(again["skipped"]) == 10  # idempotent

    assert db.query(Job).count() == 10
    assert worker.drain() == 10
    st = statuses(db)
    exp = expected_duplicates(sample())
    for did, (status, dup_of) in st.items():
        if did in exp:
            assert (status, dup_of) == ("duplicate", exp[did])
        else:
            assert (status, dup_of) == ("processed", None)
    assert sum(1 for s, _ in st.values() if s == "duplicate") == len(exp) == 1
    assert {j.status for j in db.query(Job)} == {"done"}
    actions = [e.action for e in db.query(AuditEvent).order_by(AuditEvent.id) if e.entity_id == "DQ-24110"]
    assert actions == ["draft.received", "draft.duplicate"]
    dup_ev = db.query(AuditEvent).filter_by(action="draft.duplicate").one()
    assert dup_ev.after == {"status": "duplicate", "duplicate_of": "DQ-24102"} and dup_ev.actor_id == SYSTEM


def test_lines_hash_normalised():
    a = DraftIn.model_validate(make(lines=[
        {"part_number": "RL1", "quantity": 1, "unit": "EA"}, {"part_number": "RL2", "quantity": 3, "unit": "BX"}]))
    b = DraftIn.model_validate(make(lines=[
        {"line": 9, "part_number": " rl2", "quantity": 3, "unit": "bx"}, {"line": 1, "part_number": "RL1", "quantity": 1, "unit": "EA"}]))
    c = DraftIn.model_validate(make(lines=[{"part_number": "RL1", "quantity": 2, "unit": "EA"}]))
    assert lines_hash(a.lines) == lines_hash(b.lines) != lines_hash(c.lines)


def run(client, db, worker, *drafts):
    for d in drafts:
        assert post(client, d).status_code == 201
    worker.drain()
    return statuses(db)


def test_window_edge_exactly_24h_is_duplicate(client, db, worker):
    st = run(client, db, worker,
             make("A", created="2026-10-11T08:00:00-05:00"),
             make("B", created="2026-10-12T08:00:00-05:00"))
    assert st["A"][0] == "processed" and st["B"] == ("duplicate", "A")


def test_window_edge_just_over_24h_is_not_duplicate(client, db, worker):
    st = run(client, db, worker,
             make("A", created="2026-10-11T07:59:59-05:00"),
             make("B", created="2026-10-12T08:00:00-05:00"))
    assert st["A"][0] == "processed" and st["B"] == ("processed", None)


def test_different_lines_or_rfq_not_duplicate(client, db, worker):
    other = [{"part_number": "RL104165", "quantity": 3, "unit": "EA"}]
    st = run(client, db, worker,
             make("A"), make("B", lines=other), make("C", rfq="RFQ-Y"))
    assert {v[0] for v in st.values()} == {"processed"}


def test_duplicate_points_to_original_not_to_other_duplicate(client, db, worker):
    st = run(client, db, worker,
             make("A", created="2026-10-12T08:00:00-05:00"),
             make("B", created="2026-10-12T09:00:00-05:00"),
             make("C", created="2026-10-12T10:00:00-05:00"))
    assert st == {"A": ("processed", None), "B": ("duplicate", "A"), "C": ("duplicate", "A")}


def test_process_draft_is_idempotent(client, db, worker, queue, session_factory):
    run(client, db, worker, make("A"))
    with session_factory() as s:
        queue.enqueue(s, "process_draft", {"draft_id": "A"})
        s.commit()
    worker.drain()
    db.expire_all()
    assert [e.action for e in db.query(AuditEvent).filter_by(entity_id="A")] == ["draft.received", "draft.processed"]


def test_admin_queue_page(client, worker):
    client.post("/api/drafts/import-sample")
    worker.drain()
    r = client.get("/admin/queue")
    assert r.status_code == 200
    assert "process_draft" in r.text and "DQ-24110" in r.text
    assert "duplicate: 1" in r.text and "processed: 9" in r.text and "done: 10" in r.text
    assert "2026-10-12 08:11:00 CDT" in r.text  # displayed in Chicago time
