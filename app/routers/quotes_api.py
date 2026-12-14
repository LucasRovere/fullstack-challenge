"""JSON API for review and approval under /api/quotes. Mutating bodies carry the quote `version` (optimistic lock)."""
from decimal import Decimal
from typing import Any, Callable, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import review
from app.db import get_db
from app.deps import get_current_user
from app.models import ApprovalStep, AuditEvent, Quote, QuoteFlag, QuoteLine, User

router = APIRouter(prefix="/api/quotes", tags=["quotes"])


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class LineOut(_Out):
    id: int
    line_no: int
    part_number: str
    description: Optional[str] = None
    quantity: int
    unit: str
    extraction_confidence: Optional[float] = None
    list_price: Decimal
    contract_price: Optional[Decimal] = None
    price_source: str
    unit_price: Decimal
    discount_pct: Decimal
    net_unit_price: Decimal
    line_list_total: Decimal
    line_net_total: Decimal
    stock_by_warehouse: Optional[dict] = None
    stock_as_of: Optional[Any] = None
    stock_status: str
    removed: bool


class FlagOut(_Out):
    id: int
    line_id: Optional[int] = None
    code: str
    detail: Optional[dict] = None
    status: str
    resolution: Optional[str] = None
    resolved_by: Optional[str] = None
    resolved_at: Optional[Any] = None
    note: Optional[str] = None


class StepOut(_Out):
    id: int
    sequence: int
    step_type: str
    required_role: str
    assigned_to: Optional[str] = None
    original_assignee: Optional[str] = None
    routing_reason: Optional[str] = None
    status: str
    decided_by: Optional[str] = None
    decided_at: Optional[Any] = None
    comment: Optional[str] = None


class QuoteSummary(_Out):
    id: int
    draft_id: str
    rfq_id: str
    customer_id: str
    prepared_by: str
    status: str
    list_total: Decimal
    net_total: Decimal
    effective_discount_pct: Decimal
    approval_level: Optional[str] = None
    rules_version: Optional[str] = None
    version: int


class QuoteDetail(QuoteSummary):
    proposed_discount_pct: Decimal
    lines: List[LineOut]
    flags: List[FlagOut]
    steps: List[StepOut]


class AuditOut(_Out):
    id: int
    occurred_at: Any
    actor_id: str
    action: str
    entity_type: str
    entity_id: str
    before: Optional[dict] = None
    after: Optional[dict] = None
    context: Optional[dict] = None


class ResolveIn(BaseModel):
    version: int
    resolution: str
    note: Optional[str] = None
    part_number: Optional[str] = None


class LineEditIn(BaseModel):
    version: int
    quantity: Optional[int] = None
    part_number: Optional[str] = None
    unit_price: Optional[Decimal] = None
    remove: bool = False


class DiscountIn(BaseModel):
    version: int
    proposed_discount_pct: Decimal


class DecisionIn(BaseModel):
    version: int
    comment: Optional[str] = None


def detail(db: Session, quote: Quote) -> QuoteDetail:
    def rows(model, *order):
        return db.scalars(select(model).where(model.quote_id == quote.id).order_by(*order)).all()

    return QuoteDetail.model_validate({
        **{k: getattr(quote, k) for k in QuoteDetail.model_fields if hasattr(quote, k) and k not in ("lines", "flags", "steps")},
        "lines": rows(QuoteLine, QuoteLine.line_no, QuoteLine.id),
        "flags": rows(QuoteFlag, QuoteFlag.id),
        "steps": rows(ApprovalStep, ApprovalStep.id),
    }, from_attributes=True)


def get_quote_or_404(db: Session, quote_id: int) -> Quote:
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(404, "quote not found")
    return quote


def run(db: Session, quote: Quote, fn: Callable[[], Any]) -> QuoteDetail:
    """Run a review service in one transaction: commit on success, roll back and map errors on failure."""
    try:
        fn()
        db.commit()
    except review.ReviewError as e:
        db.rollback()
        raise HTTPException(e.status_code, str(e))
    except Exception:
        db.rollback()
        raise
    db.refresh(quote)
    return detail(db, quote)


def _child(db: Session, model, quote_id: int, child_id: int):
    obj = db.get(model, child_id)
    if obj is None or obj.quote_id != quote_id:
        raise HTTPException(404, "%s not found on quote %s" % (model.__tablename__, quote_id))
    return obj


@router.get("", response_model=List[QuoteSummary])
def list_quotes(db: Session = Depends(get_db)):
    return db.scalars(select(Quote).order_by(Quote.id)).all()


@router.get("/{quote_id}", response_model=QuoteDetail)
def get_quote(quote_id: int, db: Session = Depends(get_db)):
    return detail(db, get_quote_or_404(db, quote_id))


@router.get("/{quote_id}/audit", response_model=List[AuditOut])
def get_audit(quote_id: int, db: Session = Depends(get_db)):
    get_quote_or_404(db, quote_id)
    return db.scalars(select(AuditEvent).where(AuditEvent.quote_id == quote_id).order_by(AuditEvent.id)).all()


@router.post("/{quote_id}/flags/{flag_id}/resolve", response_model=QuoteDetail)
def resolve_flag(quote_id: int, flag_id: int, body: ResolveIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    quote = get_quote_or_404(db, quote_id)
    flag = _child(db, QuoteFlag, quote_id, flag_id)
    return run(db, quote, lambda: review.resolve_flag(db, flag, body.resolution, body.note, user, body.version, body.part_number))


@router.patch("/{quote_id}/lines/{line_id}", response_model=QuoteDetail)
def patch_line(quote_id: int, line_id: int, body: LineEditIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    quote = get_quote_or_404(db, quote_id)
    line = _child(db, QuoteLine, quote_id, line_id)
    return run(db, quote, lambda: review.edit_line(
        db, line, user, body.version, quantity=body.quantity, part_number=body.part_number,
        unit_price=body.unit_price, remove=body.remove))


@router.patch("/{quote_id}", response_model=QuoteDetail)
def patch_quote(quote_id: int, body: DiscountIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    quote = get_quote_or_404(db, quote_id)
    return run(db, quote, lambda: review.edit_discount(db, quote, body.proposed_discount_pct, user, body.version))


@router.post("/{quote_id}/steps/{step_id}/approve", response_model=QuoteDetail)
def approve(quote_id: int, step_id: int, body: DecisionIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    quote = get_quote_or_404(db, quote_id)
    step = _child(db, ApprovalStep, quote_id, step_id)
    return run(db, quote, lambda: review.approve_step(db, step, user, body.version, body.comment))


@router.post("/{quote_id}/steps/{step_id}/reject", response_model=QuoteDetail)
def reject(quote_id: int, step_id: int, body: DecisionIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    quote = get_quote_or_404(db, quote_id)
    step = _child(db, ApprovalStep, quote_id, step_id)
    return run(db, quote, lambda: review.reject_step(db, step, user, body.version, body.comment))


@router.post("/{quote_id}/steps/{step_id}/complete-review", response_model=QuoteDetail)
def complete_review(quote_id: int, step_id: int, body: DecisionIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    quote = get_quote_or_404(db, quote_id)
    step = _child(db, ApprovalStep, quote_id, step_id)
    return run(db, quote, lambda: review.complete_review(db, step, user, body.version, body.comment))
