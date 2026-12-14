"""Worker: pulls jobs from the queue and dispatches them to handlers registered by job_type."""
import logging
import threading
from typing import Callable, Dict, Optional

from sqlalchemy.orm import Session, sessionmaker

from app import audit
from app.config import get_settings
from app.queue import JobRecord, QueueBackend, SqliteQueue

log = logging.getLogger(__name__)

Handler = Callable[[Session, JobRecord], None]


class HandlerRegistry:
    def __init__(self) -> None:
        self._handlers: Dict[str, Handler] = {}
        self._dead: Dict[str, Handler] = {}

    def register_dead(self, job_type: str) -> Callable[[Handler], Handler]:
        """Register a hook that runs (own transaction) when a job of this type exhausts its attempts."""

        def deco(fn: Handler) -> Handler:
            self._dead[job_type] = fn
            return fn

        return deco

    def get_dead(self, job_type: str) -> Optional[Handler]:
        return self._dead.get(job_type)

    def register(self, job_type: str) -> Callable[[Handler], Handler]:
        def deco(fn: Handler) -> Handler:
            self._handlers[job_type] = fn
            return fn

        return deco

    def get(self, job_type: str) -> Optional[Handler]:
        return self._handlers.get(job_type)


registry = HandlerRegistry()


class Worker:
    def __init__(
        self,
        session_factory: sessionmaker,
        queue: QueueBackend,
        handlers: Optional[HandlerRegistry] = None,
        queue_name: str = "default",
        worker_id: str = "worker-1",
        poll_seconds: float = 1.0,
    ) -> None:
        self._factory = session_factory
        self._queue = queue
        self._handlers = handlers if handlers is not None else registry
        self._queue_name = queue_name
        self._worker_id = worker_id
        self._poll = poll_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def run_once(self) -> bool:
        """Process at most one job. Returns False when nothing was available."""
        job = self._queue.claim(self._queue_name, self._worker_id)
        if job is None:
            return False
        try:
            handler = self._handlers.get(job.job_type)
            if handler is None:
                raise LookupError("no handler for job_type %r" % job.job_type)
            with self._factory() as session:
                try:
                    handler(session, job)
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
        except Exception as exc:  # noqa: BLE001 - any handler error becomes a retry
            log.exception("job %s (%s) failed", job.id, job.job_type)
            error = "%s: %s" % (type(exc).__name__, exc)
            self._queue.fail(job.id, error)
            self._audit_failure(job, error)
        else:
            self._queue.ack(job.id)
        return True

    def _audit_failure(self, job: JobRecord, error: str) -> None:
        """Audit a failed attempt (`job.failed`, will retry) or the final one (`job.dead`) and run the dead hook."""
        dead = job.attempts >= job.max_attempts
        try:
            with self._factory() as session:
                audit.record(
                    session, audit.SYSTEM, "job.dead" if dead else "job.failed", "job", job.id,
                    after={
                        "status": "dead" if dead else "queued", "attempts": job.attempts,
                        "max_attempts": job.max_attempts, "last_error": error,
                    },
                    context={"job_type": job.job_type, "queue": job.queue, "payload": job.payload},
                )
                hook = self._handlers.get_dead(job.job_type) if dead else None
                if hook is not None:
                    hook(session, job)
                session.commit()
        except Exception:  # noqa: BLE001 - never let bookkeeping kill the worker
            log.exception("could not audit failure of job %s", job.id)

    def drain(self, max_jobs: int = 1000) -> int:
        """Run until no job is currently available. Returns the number processed."""
        n = 0
        while n < max_jobs and self.run_once():
            n += 1
        return n

    # background thread (lifespan)
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="queue-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                busy = self.run_once()
            except Exception:  # noqa: BLE001 - keep the thread alive
                log.exception("worker loop error")
                busy = False
            if not busy:
                self._stop.wait(self._poll)


def build_worker(session_factory: Optional[sessionmaker] = None) -> Worker:
    """Worker wired to the app's SQLite DB and the global handler registry."""
    import app.handlers  # noqa: F401  (registers handlers)
    from app.db import SessionLocal

    factory = session_factory or SessionLocal
    return Worker(factory, SqliteQueue(factory), poll_seconds=get_settings().worker_poll_seconds)
