from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.models import Job
from app.queue.backend import JobRecord


class SqliteQueue:
    """Queue backed by the `jobs` table. `now` returns naive UTC and is injectable for tests."""

    def __init__(self, session_factory: sessionmaker, now: Callable[[], datetime] = clock.wall_utcnow):
        self._factory = session_factory
        self._now = now

    def enqueue(
        self,
        session: Session,
        job_type: str,
        payload: Dict[str, Any],
        queue: str = "default",
        available_at: Optional[datetime] = None,
        max_attempts: int = 3,
    ) -> int:
        now = self._now()
        job = Job(
            queue=queue,
            job_type=job_type,
            payload=payload,
            status="queued",
            attempts=0,
            max_attempts=max_attempts,
            available_at=available_at or now,
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        session.flush()
        return job.id

    def claim(self, queue: str, worker_id: str) -> Optional[JobRecord]:
        now = self._now()
        with self._factory() as s:
            candidates = s.scalars(
                select(Job.id)
                .where(Job.queue == queue, Job.status == "queued", Job.available_at <= now)
                .order_by(Job.available_at, Job.id)
                .limit(10)
            ).all()
            for job_id in candidates:
                # Atomic: only one claimer can flip queued -> processing.
                res = s.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.status == "queued")
                    .values(
                        status="processing",
                        attempts=Job.attempts + 1,
                        locked_at=now,
                        locked_by=worker_id,
                        updated_at=now,
                    )
                )
                s.commit()
                if res.rowcount == 1:
                    job = s.get(Job, job_id)
                    return JobRecord(
                        id=job.id,
                        queue=job.queue,
                        job_type=job.job_type,
                        payload=dict(job.payload or {}),
                        attempts=job.attempts,
                        max_attempts=job.max_attempts,
                    )
        return None

    def ack(self, job_id: int) -> None:
        now = self._now()
        with self._factory() as s:
            s.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(status="done", locked_at=None, locked_by=None, updated_at=now)
            )
            s.commit()

    def fail(self, job_id: int, error: str) -> None:
        now = self._now()
        with self._factory() as s:
            job = s.get(Job, job_id)
            if job is None:
                return
            job.last_error = error
            job.locked_at = None
            job.locked_by = None
            job.updated_at = now
            if job.attempts >= job.max_attempts:
                job.status = "dead"
            else:
                job.status = "queued"
                job.available_at = now + timedelta(seconds=2 ** job.attempts)
            s.commit()
