"""Job handlers, registered by job_type on the worker registry."""
from datetime import timedelta
from typing import Callable, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.models import Draft
from app.quoting import create_quote_step
from app.routing import route_quote_step
from app.queue import JobRecord
from app.worker import registry

DUPLICATE_WINDOW = timedelta(hours=24)

# A pipeline step runs for every non-duplicate draft, in order, inside the job's transaction.
# create_quote_step (quote + lines + pricing + flags), then route_quote_step (approval steps + quote status).
DraftStep = Callable[[Session, Draft], None]
DRAFT_PIPELINE: List[DraftStep] = [create_quote_step, route_quote_step]


def find_original(db: Session, draft: Draft) -> Optional[Draft]:
    """Earliest other draft with the same rfq_id and lines_hash created within 24h before this one.

    Ties on created_at are broken by id so two identical drafts never flag each other.
    Drafts already marked duplicate are not originals.
    """
    candidates = db.scalars(
        select(Draft)
        .where(
            Draft.rfq_id == draft.rfq_id,
            Draft.lines_hash == draft.lines_hash,
            Draft.id != draft.id,
            Draft.status != "duplicate",
            Draft.created_at >= draft.created_at - DUPLICATE_WINDOW,
            Draft.created_at <= draft.created_at,
        )
        .order_by(Draft.created_at, Draft.id)
    ).all()
    for c in candidates:
        if c.created_at < draft.created_at or c.id < draft.id:
            return c
    return None


def _set_status(db: Session, draft: Draft, status: str, action: str, **extra) -> None:
    before = {"status": draft.status, "duplicate_of": draft.duplicate_of}
    draft.status = status
    if "duplicate_of" in extra:
        draft.duplicate_of = extra["duplicate_of"]
    after = {"status": draft.status, "duplicate_of": draft.duplicate_of}
    b, a = audit.diff(before, after)
    audit.record(
        db, audit.SYSTEM, action, "draft", draft.id, before=b, after=a,
        context={"rfq_id": draft.rfq_id},
    )


@registry.register("process_draft")
def process_draft(db: Session, job: JobRecord) -> None:
    draft = db.get(Draft, job.payload["draft_id"])
    if draft is None:
        raise LookupError("draft %s not found" % job.payload["draft_id"])
    if draft.status != "received":
        return  # already handled (retry after a crash): idempotent

    original = find_original(db, draft)
    if original is not None:
        _set_status(db, draft, "duplicate", "draft.duplicate", duplicate_of=original.id)
        return

    for step in DRAFT_PIPELINE:
        step(db, draft)
    _set_status(db, draft, "processed", "draft.processed")


@registry.register_dead("process_draft")
def process_draft_dead(db: Session, job: JobRecord) -> None:
    """All attempts used: the draft is marked `failed` so it is visible on /admin/queue (no quote is created)."""
    draft = db.get(Draft, job.payload["draft_id"])
    if draft is not None and draft.status == "received":
        _set_status(db, draft, "failed", "draft.failed")
