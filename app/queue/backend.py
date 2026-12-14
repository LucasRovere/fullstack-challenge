from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

try:  # Python 3.8+
    from typing import Protocol
except ImportError:  # pragma: no cover
    from typing_extensions import Protocol


@dataclass
class JobRecord:
    """Detached snapshot of a claimed job."""

    id: int
    queue: str
    job_type: str
    payload: Dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    max_attempts: int = 3


class QueueBackend(Protocol):
    """Swappable queue interface (SQLite today; e.g. SQS/Redis later)."""

    def enqueue(
        self,
        session: Session,
        job_type: str,
        payload: Dict[str, Any],
        queue: str = "default",
        available_at: Optional[datetime] = None,
        max_attempts: int = 3,
    ) -> int:
        """Add a job inside the caller's transaction (caller commits). Returns the job id."""

    def claim(self, queue: str, worker_id: str) -> Optional[JobRecord]:
        """Atomically take the next available job (attempts is incremented), or None."""

    def ack(self, job_id: int) -> None:
        """Mark a claimed job done."""

    def fail(self, job_id: int, error: str) -> None:
        """Record a failure: retry with backoff, or mark dead after max_attempts."""
