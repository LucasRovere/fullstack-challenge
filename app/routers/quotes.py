from decimal import Decimal, InvalidOperation
from typing import Callable, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import review
from app.db import get_db
from app.deps import get_current_user_optional
from app.models import ApprovalStep, AuditEvent, Customer, Quote, QuoteFlag, QuoteLine, User
from app.rules import load_rules
from app.web import load_nav, templates

router = APIRouter(include_in_schema=False, dependencies=[Depends(load_nav)])


def _names(db: Session) -> dict:
    return {u.id: u.name for u in db.scalars(select(User))}


@router.get("/quotes")
def quotes_list(request: Request, db: Session = Depends(get_db)):
    open_flags = (
        select(QuoteFlag.quote_id, func.count().label("n"))
        .where(QuoteFlag.status == "open")
        .group_by(QuoteFlag.quote_id)
        .subquery()
    )
    rows = db.execute(
        select(Quote, Customer.name, func.coalesce(open_flags.c.n, 0))
        .join(Customer, Customer.id == Quote.customer_id)
        .outerjoin(open_flags, open_flags.c.quote_id == Quote.id)
        .order_by(Quote.id)
    ).all()
    steps = {}
    for st in db.scalars(select(ApprovalStep).where(ApprovalStep.status != "superseded").order_by(ApprovalStep.sequence)):
        steps.setdefault(st.quote_id, []).append(st)
    return templates.TemplateResponse(request, "quotes.html", {"rows": rows, "steps": steps, "names": _names(db)})


@router.get("/inbox")
def inbox(request: Request, user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db)):
    if user is None:
        return RedirectResponse("/", status_code=303)
    open_flags = (
        select(QuoteFlag.quote_id, func.count().label("n"))
        .where(QuoteFlag.status == "open")
        .group_by(QuoteFlag.quote_id)
        .subquery()
    )
    rows = db.execute(
        select(ApprovalStep, Quote, Customer.name, func.coalesce(open_flags.c.n, 0))
        .join(Quote, Quote.id == ApprovalStep.quote_id)
        .join(Customer, Customer.id == Quote.customer_id)
        .outerjoin(open_flags, open_flags.c.quote_id == Quote.id)
        .where(ApprovalStep.assigned_to == user.id, ApprovalStep.status == "pending")
        .order_by(Quote.id)
    ).all()
    return templates.TemplateResponse(request, "inbox.html", {"user": user, "rows": rows})


def _render_detail(request: Request, db: Session, user: Optional[User], quote_id: int,
                   error: Optional[str] = None, status_code: int = 200):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(404, "quote not found")
    customer = db.get(Customer, quote.customer_id)
    lines = db.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote_id).order_by(QuoteLine.line_no, QuoteLine.id)).all()
    flags = db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == quote_id).order_by(QuoteFlag.id)).all()
    steps = db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == quote_id).order_by(ApprovalStep.id)).all()
    events = db.scalars(select(AuditEvent).where(AuditEvent.quote_id == quote_id).order_by(AuditEvent.id)).all()
    mine = [s for s in steps if user is not None and s.status == "pending" and s.assigned_to == user.id]
    writable = quote.status not in review.FINAL_STATUSES
    can_resolve = writable and any(s.sequence in (0, 2) for s in mine)
    can_edit = can_resolve and user.role == load_rules().specialist_role
    return templates.TemplateResponse(request, "quote_detail.html", {
        "quote": quote, "customer": customer, "lines": lines, "flags": flags, "steps": steps, "events": events,
        "names": _names(db), "line_by_id": {l.id: l for l in lines}, "mine": {s.id for s in mine},
        "can_resolve": can_resolve, "can_edit": can_edit, "resolutions": review.RESOLUTIONS,
        "error": error, "user": user,
    }, status_code=status_code)


@router.get("/quotes/{quote_id}")
def quote_detail(quote_id: int, request: Request, user: Optional[User] = Depends(get_current_user_optional),
                 db: Session = Depends(get_db)):
    return _render_detail(request, db, user, quote_id)


def _act(request: Request, db: Session, user: Optional[User], quote_id: int, fn: Callable[[User], object]):
    """Run a service for a form POST: 303 back to the page on success, the page with a message on error."""
    if user is None:
        return RedirectResponse("/", status_code=303)
    try:
        fn(user)
        db.commit()
    except review.ReviewError as e:
        db.rollback()
        return _render_detail(request, db, user, quote_id, error=str(e), status_code=e.status_code)
    except Exception:
        db.rollback()
        raise
    return RedirectResponse("/quotes/%d" % quote_id, status_code=303)


def _child(db: Session, model, quote_id: int, child_id: int):
    obj = db.get(model, child_id)
    if obj is None or obj.quote_id != quote_id:
        raise HTTPException(404, "not found")
    return obj


def _int(raw: Optional[str], what: str) -> Optional[int]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise review.Invalid("%s must be a whole number" % what)


def _dec(raw: Optional[str], what: str) -> Optional[Decimal]:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise review.Invalid("%s must be a number" % what)


@router.post("/quotes/{quote_id}/flags/{flag_id}/resolve")
def resolve_flag_form(
    quote_id: int, flag_id: int, request: Request, version: int = Form(...), resolution: str = Form(...),
    note: str = Form(""), part_number: str = Form(""),
    user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db),
):
    flag = _child(db, QuoteFlag, quote_id, flag_id)
    return _act(request, db, user, quote_id,
                lambda u: review.resolve_flag(db, flag, resolution, note, u, version, part_number))


@router.post("/quotes/{quote_id}/discount")
def edit_discount_form(
    quote_id: int, request: Request, version: int = Form(...), proposed_discount_pct: str = Form(""),
    user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db),
):
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise HTTPException(404, "quote not found")
    return _act(request, db, user, quote_id, lambda u: review.edit_discount(
        db, quote, _dec(proposed_discount_pct, "discount") if proposed_discount_pct.strip() else None, u, version))


@router.post("/quotes/{quote_id}/lines/{line_id}/edit")
def edit_line_form(
    quote_id: int, line_id: int, request: Request, version: int = Form(...), quantity: str = Form(""),
    part_number: str = Form(""), unit_price: str = Form(""), remove: str = Form(""),
    user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db),
):
    line = _child(db, QuoteLine, quote_id, line_id)
    return _act(request, db, user, quote_id, lambda u: review.edit_line(
        db, line, u, version, quantity=_int(quantity, "quantity"), part_number=part_number,
        unit_price=_dec(unit_price, "unit price"), remove=bool(remove)))


@router.post("/quotes/{quote_id}/steps/{step_id}/approve")
def approve_form(
    quote_id: int, step_id: int, request: Request, version: int = Form(...), comment: str = Form(""),
    user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db),
):
    step = _child(db, ApprovalStep, quote_id, step_id)
    return _act(request, db, user, quote_id, lambda u: review.approve_step(db, step, u, version, comment))


@router.post("/quotes/{quote_id}/steps/{step_id}/reject")
def reject_form(
    quote_id: int, step_id: int, request: Request, version: int = Form(...), comment: str = Form(""),
    user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db),
):
    step = _child(db, ApprovalStep, quote_id, step_id)
    return _act(request, db, user, quote_id, lambda u: review.reject_step(db, step, u, version, comment))


@router.post("/quotes/{quote_id}/steps/{step_id}/complete-review")
def complete_review_form(
    quote_id: int, step_id: int, request: Request, version: int = Form(...), comment: str = Form(""),
    user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db),
):
    step = _child(db, ApprovalStep, quote_id, step_id)
    return _act(request, db, user, quote_id, lambda u: review.complete_review(db, step, u, version, comment))
