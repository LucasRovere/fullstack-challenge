from datetime import datetime, timedelta

from app.models import Job
from app.queue import SqliteQueue
from app.worker import HandlerRegistry, Worker


def enqueue(session_factory, q, job_type="t", payload=None, **kw):
    with session_factory() as s:
        jid = q.enqueue(s, job_type, payload or {}, **kw)
        s.commit()
    return jid


def job(session_factory, jid):
    with session_factory() as s:
        return s.get(Job, jid)


def test_enqueue_claim_ack(session_factory, queue):
    jid = enqueue(session_factory, queue, payload={"x": 1})
    rec = queue.claim("default", "w1")
    assert rec.id == jid and rec.payload == {"x": 1} and rec.attempts == 1
    j = job(session_factory, jid)
    assert j.status == "processing" and j.locked_by == "w1"
    assert queue.claim("default", "w2") is None  # already taken
    queue.ack(jid)
    assert job(session_factory, jid).status == "done"


def test_claim_is_atomic_and_fifo(session_factory, queue):
    a = enqueue(session_factory, queue)
    b = enqueue(session_factory, queue)
    assert queue.claim("default", "w1").id == a
    assert queue.claim("default", "w2").id == b
    assert queue.claim("default", "w3") is None


def test_claim_respects_queue_and_available_at(session_factory, queue, fake_now):
    enqueue(session_factory, queue, queue="other")
    later = enqueue(session_factory, queue, available_at=fake_now() + timedelta(minutes=5))
    assert queue.claim("default", "w") is None
    fake_now.advance(minutes=5)
    assert queue.claim("default", "w").id == later


def test_fail_backoff_then_dead(session_factory, queue, fake_now):
    jid = enqueue(session_factory, queue)
    for attempt in (1, 2):
        start = fake_now()
        assert queue.claim("default", "w").attempts == attempt
        queue.fail(jid, "boom")
        j = job(session_factory, jid)
        assert j.status == "queued" and j.last_error == "boom"
        assert j.available_at == start + timedelta(seconds=2 ** attempt)
        assert queue.claim("default", "w") is None  # backoff not elapsed
        fake_now.advance(seconds=2 ** attempt)
    assert queue.claim("default", "w").attempts == 3
    queue.fail(jid, "boom")
    j = job(session_factory, jid)
    assert j.status == "dead"
    fake_now.advance(days=1)
    assert queue.claim("default", "w") is None


def test_worker_run_once_and_drain(session_factory, queue):
    reg = HandlerRegistry()
    seen = []
    reg.register("t")(lambda db, j: seen.append(j.payload["n"]))
    w = Worker(session_factory, queue, handlers=reg)
    for n in range(3):
        enqueue(session_factory, queue, payload={"n": n})
    assert w.run_once() is True
    assert w.drain() == 2
    assert w.run_once() is False
    assert seen == [0, 1, 2]


def test_worker_failure_retries_and_rolls_back(session_factory, queue, fake_now):
    reg = HandlerRegistry()
    calls = []

    @reg.register("flaky")
    def flaky(db, j):
        calls.append(j.attempts)
        if j.attempts < 2:
            raise RuntimeError("nope")

    w = Worker(session_factory, queue, handlers=reg)
    jid = enqueue(session_factory, queue, "flaky")
    assert w.run_once() is True
    assert job(session_factory, jid).status == "queued"
    assert w.run_once() is False  # backing off, no sleeping
    fake_now.advance(seconds=2)
    assert w.run_once() is True
    assert job(session_factory, jid).status == "done" and calls == [1, 2]


def test_unknown_job_type_goes_dead(session_factory, queue, fake_now):
    w = Worker(session_factory, queue, handlers=HandlerRegistry())
    jid = enqueue(session_factory, queue, "mystery", max_attempts=1)
    w.run_once()
    j = job(session_factory, jid)
    assert j.status == "dead" and "no handler" in j.last_error
