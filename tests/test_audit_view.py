import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from app import demo
from app.models import AuditEvent, Quote


@pytest.fixture()
def loaded(client, worker):
    client.post("/api/drafts/import-sample")
    worker.drain()
    return client


def test_api_audit_filters_pagination_and_order(loaded, db):
    q = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24101")).one().id
    all_ = loaded.get("/api/audit?page_size=200").json()
    assert all_["total"] == db.query(AuditEvent).count() and all_["page"] == 1
    ids = [e["id"] for e in all_["items"]]
    assert ids == sorted(ids, reverse=True)  # newest first
    r = loaded.get("/api/audit?quote_id=%d" % q).json()
    assert r["total"] and {e["quote_id"] for e in r["items"]} == {q}
    r = loaded.get("/api/audit?action=draft.duplicate").json()
    assert [e["entity_id"] for e in r["items"]] == ["DQ-24110"]
    assert loaded.get("/api/audit?actor=S01").json()["total"] == 0  # nobody acted yet: all system
    loaded.cookies.set("user_id", "S01")
    s = loaded.get("/api/quotes/%d" % q).json()
    step = [x for x in s["steps"] if x["status"] == "pending"][0]
    loaded.post("/api/quotes/%d/steps/%d/approve" % (q, step["id"]), json={"version": s["version"]})
    r = loaded.get("/api/audit?actor=S01&quote_id=%d&action=step.approved" % q).json()
    assert r["total"] == 1 and r["items"][0]["after"]["status"] == "approved"
    p1 = loaded.get("/api/audit?page_size=5&page=1").json()
    p2 = loaded.get("/api/audit?page_size=5&page=2").json()
    assert len(p1["items"]) == 5 and not {e["id"] for e in p1["items"]} & {e["id"] for e in p2["items"]}
    assert max(e["id"] for e in p2["items"]) < min(e["id"] for e in p1["items"])
    assert loaded.get("/api/audit?page_size=0").status_code == 422


def test_audit_page_renders_chicago_times_and_before_after(loaded, db):
    q = db.scalars(select(Quote).where(Quote.draft_id == "DQ-24101")).one().id
    loaded.cookies.set("user_id", "S01")
    s = loaded.get("/api/quotes/%d" % q).json()
    step = [x for x in s["steps"] if x["status"] == "pending"][0]
    loaded.post("/api/quotes/%d/steps/%d/approve" % (q, step["id"]), json={"version": s["version"]})
    html = loaded.get("/audit").text
    assert 'href="/audit"' in html  # nav link
    assert "2026-10-12 09:30:00 CDT" in html  # business clock 14:30 UTC shown in America/Chicago
    first_row = html.split("<tr>")[2]  # header row is [1]; newest event first
    assert "quote.status_changed" in first_row and "pending_signoff" in first_row and "&rarr; approved" in first_row
    f = loaded.get("/audit?quote=%d&actor=S01&action=step.approved" % q).text
    assert "1 event," in f and "<td>step.approved</td>" in f and "<td>quote.created</td>" not in f
    assert "No events match" in loaded.get("/audit?actor=nobody").text
    assert loaded.get("/audit?quote=abc").status_code == 422


def test_audit_page_paginates(loaded):
    html = loaded.get("/audit").text
    assert "Page 1 of" in html and "Older" in html and "Newer" not in html
    html2 = loaded.get("/audit?page=2").text
    assert "Newer" in html2 and "page=1" in html2


def test_demo_runs_on_its_own_db_and_summarises_sample():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "demo.db"
        rows = demo.run_demo(path, fake_stock=True)
        assert path.exists()
    by = {r["draft"]: r for r in rows}
    assert len(rows) == 10
    assert (by["DQ-24106"]["net"], by["DQ-24106"]["assignee"]) == ("47,652.00", "U04 (manager_approval)")
    assert by["DQ-24110"]["status"] == "duplicate" and "DQ-24102" in by["DQ-24110"]["flags"]
    assert by["DQ-24109"]["flags"] == "low_confidence@L3, stale_stock@L6"
    assert "DQ-24101" in demo.format_table(rows)


def test_demo_refuses_to_overwrite_existing_db(capsys):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "x.db"
        path.write_text("keep me")
        with pytest.raises(SystemExit):
            demo.main(["--db", str(path), "--fake-stock"])
        assert path.read_text() == "keep me"
        assert demo.main(["--db", str(path), "--fake-stock", "--force"]) == 0
    assert "DQ-24101" in capsys.readouterr().out
