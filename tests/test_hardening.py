"""Hardening checks: worker failure path, Decimal-only money, no writes under data/, rule boundaries."""
import ast
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app.config import ROOT
from app.models import AuditEvent, Draft, Job, Quote
from app.queue import SqliteQueue
from app.stock_client import StockClient, set_stock_client
from app.worker import HandlerRegistry, Worker

APP = ROOT / "app"


class ExplodingStock(StockClient):
    def get_stock(self, part_numbers):
        raise RuntimeError("stock client exploded")


def test_handler_failure_is_audited_retried_then_dead_and_visible(client, db, worker, fake_now):
    set_stock_client(ExplodingStock())
    client.post("/api/drafts", json={
        "draft_id": "D-BAD", "rfq_id": "R", "customer_id": "C1001", "created_at": "2026-10-12T08:00:00-05:00",
        "prepared_by": "S01", "proposed_discount_pct": 0,
        "lines": [{"part_number": "RL104165", "quantity": 1, "unit": "EA", "extraction_confidence": 0.99}],
    })
    for wait in (2, 4):  # attempt 1 fails, 2 fails (backoff 2s, 4s on the injected clock), 3 -> dead
        assert worker.run_once() is True
        assert worker.run_once() is False  # backing off
        fake_now.advance(seconds=wait)
    assert worker.run_once() is True
    db.expire_all()
    job = db.scalars(select(Job)).one()
    assert (job.status, job.attempts) == ("dead", 3) and "stock client exploded" in job.last_error
    evs = list(db.scalars(select(AuditEvent).where(AuditEvent.entity_type == "job").order_by(AuditEvent.id)))
    assert [(e.action, e.actor_id, e.after["status"], e.after["attempts"]) for e in evs] == [
        ("job.failed", "system", "queued", 1), ("job.failed", "system", "queued", 2), ("job.dead", "system", "dead", 3)]
    assert "stock client exploded" in evs[-1].after["last_error"] and evs[-1].context["payload"] == {"draft_id": "D-BAD"}
    draft = db.get(Draft, "D-BAD")
    assert draft.status == "failed"  # dead hook; no quote, no approval request
    assert db.query(Quote).count() == 0
    assert [e.action for e in db.scalars(select(AuditEvent).where(AuditEvent.action == "draft.failed"))] == ["draft.failed"]
    html = client.get("/admin/queue").text
    assert "dead" in html and "stock client exploded" in html and "job.dead" in html and "failed: 1" in html


def test_dead_hook_only_runs_when_attempts_exhausted(session_factory, queue, fake_now):
    reg = HandlerRegistry()
    seen = []
    reg.register("t")(lambda db, j: (_ for _ in ()).throw(ValueError("x")))
    reg.register_dead("t")(lambda db, j: seen.append(j.attempts))
    w = Worker(session_factory, queue, handlers=reg)
    with session_factory() as s:
        queue.enqueue(s, "t", {}, max_attempts=2)
        s.commit()
    w.run_once()
    assert seen == []
    fake_now.advance(seconds=2)
    w.run_once()
    assert seen == [2]


# Floats are allowed only for timing/threshold values and the extraction confidence (a probability).
FLOAT_OK = {"config.py", "flags.py", "stock_client.py", "worker.py"}


def test_money_modules_have_no_float_literals_or_casts():
    offenders = []
    for path in APP.rglob("*.py"):
        if path.name in FLOAT_OK:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Constant) and isinstance(node.value, float)) or (
                isinstance(node, ast.Call) and getattr(node.func, "id", None) == "float"
            ):
                offenders.append("%s:%d" % (path.relative_to(ROOT), node.lineno))
    assert offenders == []
    flags_src = (APP / "flags.py").read_text()
    assert "float(" not in flags_src  # only the 0.85 confidence threshold literal lives there


def test_no_code_path_writes_under_data():
    write_calls = re.compile(r"\.write_text\(|\.write_bytes\(|open\([^)]*['\"][wax]b?\+?['\"]|shutil\.|os\.(remove|unlink|rename)|\.unlink\(")
    hits = []
    for path in APP.rglob("*.py"):
        for n, line in enumerate(path.read_text().splitlines(), start=1):
            if write_calls.search(line):
                hits.append("%s:%d %s" % (path.name, n, line.strip()))
    # the only file operation in app/ is the demo removing its own --force'd database
    assert [h for h in hits if not h.startswith("demo.py")] == []
    assert all("unlink" in h for h in hits)


@pytest.mark.parametrize("conf,flagged", [(0.85, False), (0.849, True), (0.84, True), (0.86, False)])
def test_rule8_confidence_boundary(client, db, worker, conf, flagged):
    client.post("/api/drafts", json={
        "draft_id": "D-C", "rfq_id": "R", "customer_id": "C1001", "created_at": "2026-10-12T08:00:00-05:00",
        "prepared_by": "S01", "proposed_discount_pct": 0,
        "lines": [{"part_number": "RL104165", "quantity": 1, "unit": "EA", "extraction_confidence": conf}],
    })
    worker.drain()
    q = db.scalars(select(Quote)).one()
    assert (q.status == "pending_review") is flagged


def test_rule9_partially_zero_stock_is_not_flagged(loaded_sample=None):
    from app.quoting import _stock_status
    from app.stock_client import OK, StockResult

    assert _stock_status(StockResult("P", OK, {"DAL": 0, "PHX": 3, "ATL": 0})) == "in_stock"
    assert _stock_status(StockResult("P", OK, {"DAL": 0, "PHX": 0, "ATL": 0})) == "out_of_stock"
