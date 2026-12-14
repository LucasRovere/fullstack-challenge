"""Draft intake: validate, store as `received`, enqueue `process_draft`, audit."""
import hashlib
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import audit, clock
from app.config import ROOT
from app.models import Customer, Draft, User
from app.queue import QueueBackend

SAMPLE_PATH = ROOT / "data" / "draft_quotes.json"
PROCESS_DRAFT = "process_draft"


class DraftLineIn(BaseModel):
    line: Optional[int] = None
    part_number: str
    description: Optional[str] = None
    quantity: int = Field(gt=0)
    unit: str
    extraction_confidence: Optional[float] = None


class DraftIn(BaseModel):
    draft_id: str
    rfq_id: str
    customer_id: str
    created_at: datetime
    prepared_by: str
    proposed_discount_pct: Decimal = Field(ge=0, le=100)
    lines: List[DraftLineIn] = Field(min_length=1)


class IntakeError(Exception):
    pass


class DraftExists(IntakeError):
    pass


class UnknownReference(IntakeError):
    pass


def lines_hash(lines: Iterable[DraftLineIn]) -> str:
    """sha256 of lines normalised to sorted (part_number, quantity, unit)."""
    norm = sorted((l.part_number.strip().upper(), l.quantity, l.unit.strip().upper()) for l in lines)
    return hashlib.sha256(json.dumps(norm, separators=(",", ":")).encode()).hexdigest()


def receive_draft(
    db: Session, queue: QueueBackend, data: DraftIn, actor_id: str = audit.SYSTEM
) -> Draft:
    """Store the draft and enqueue processing in one transaction. Raises IntakeError subclasses."""
    if db.get(Draft, data.draft_id) is not None:
        raise DraftExists("draft %s already received" % data.draft_id)
    if db.get(Customer, data.customer_id) is None:
        raise UnknownReference("unknown customer_id %s" % data.customer_id)
    if db.get(User, data.prepared_by) is None:
        raise UnknownReference("unknown prepared_by %s" % data.prepared_by)

    draft = Draft(
        id=data.draft_id,
        rfq_id=data.rfq_id,
        customer_id=data.customer_id,
        prepared_by=data.prepared_by,
        proposed_discount_pct=data.proposed_discount_pct,
        created_at=clock.to_naive_utc(data.created_at),
        received_at=clock.utcnow(),
        lines_hash=lines_hash(data.lines),
        raw_json=data.model_dump(mode="json"),
        status="received",
    )
    db.add(draft)
    queue.enqueue(db, PROCESS_DRAFT, {"draft_id": draft.id})
    audit.record(
        db,
        actor_id,
        "draft.received",
        "draft",
        draft.id,
        after={"status": "received"},
        context={"rfq_id": draft.rfq_id, "customer_id": draft.customer_id, "lines": len(data.lines)},
    )
    db.commit()
    return draft


def import_sample(
    db: Session, queue: QueueBackend, path: Path = SAMPLE_PATH, actor_id: str = audit.SYSTEM
) -> Tuple[List[str], List[str]]:
    """Import every draft in the sample file. Returns (imported ids, skipped ids already present)."""
    raw: Dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    imported: List[str] = []
    skipped: List[str] = []
    for item in raw["drafts"]:
        try:
            receive_draft(db, queue, DraftIn.model_validate(item), actor_id)
            imported.append(item["draft_id"])
        except DraftExists:
            skipped.append(item["draft_id"])
    return imported, skipped
