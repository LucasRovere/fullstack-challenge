from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit
from app.db import SessionLocal, get_db
from app.deps import get_current_user_optional
from app.intake import DraftExists, DraftIn, IntakeError, UnknownReference, import_sample, receive_draft
from app.models import Draft, User
from app.queue import QueueBackend, SqliteQueue

router = APIRouter(prefix="/api/drafts", tags=["drafts"])


def get_queue() -> QueueBackend:
    return SqliteQueue(SessionLocal)


class DraftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    rfq_id: str
    customer_id: str
    prepared_by: str
    status: str
    duplicate_of: Optional[str] = None


class ImportOut(BaseModel):
    imported: List[str]
    skipped: List[str]


def _actor(user: Optional[User]) -> str:
    return user.id if user is not None else audit.SYSTEM


@router.post("", response_model=DraftOut, status_code=201)
def create_draft(
    body: DraftIn,
    db: Session = Depends(get_db),
    queue: QueueBackend = Depends(get_queue),
    user: Optional[User] = Depends(get_current_user_optional),
):
    try:
        return receive_draft(db, queue, body, _actor(user))
    except DraftExists as e:
        raise HTTPException(409, str(e))
    except UnknownReference as e:
        raise HTTPException(422, str(e))
    except IntakeError as e:  # pragma: no cover
        raise HTTPException(400, str(e))


@router.post("/import-sample", response_model=ImportOut)
def import_sample_drafts(
    db: Session = Depends(get_db),
    queue: QueueBackend = Depends(get_queue),
    user: Optional[User] = Depends(get_current_user_optional),
):
    imported, skipped = import_sample(db, queue, actor_id=_actor(user))
    return ImportOut(imported=imported, skipped=skipped)


@router.get("", response_model=List[DraftOut])
def list_drafts(db: Session = Depends(get_db)):
    return db.scalars(select(Draft).order_by(Draft.created_at, Draft.id)).all()


@router.get("/{draft_id}", response_model=DraftOut)
def get_draft(draft_id: str, db: Session = Depends(get_db)):
    draft = db.get(Draft, draft_id)
    if draft is None:
        raise HTTPException(404, "draft not found")
    return draft
