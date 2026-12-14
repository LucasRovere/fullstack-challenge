"""Review and approval services (phase 4).

Every service runs in the caller's transaction (callers commit), checks the quote's optimistic-lock `version`
(mismatch -> Conflict), bumps it, and audits before/after of the fields it changed.
Only the assignee of the relevant pending step may act (PermissionDenied); approved/rejected quotes are read-only.
"""
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import audit, clock, flags, pricing
from app.flags import DISCOUNT_CHANGED, MANUAL_PRICE, NO_AVAILABLE_APPROVER
from app.models import ApprovalStep, ContractPrice, Product, Quote, QuoteFlag, QuoteLine, User
from app.routing import QUOTE_STATUS_FOR_SEQUENCE, route_quote
from app.rules import load_rules
from app.stock_client import get_stock_client

FINAL_STATUSES = ("approved", "rejected")
NON_BLOCKING = (MANUAL_PRICE, NO_AVAILABLE_APPROVER, DISCOUNT_CHANGED)
RESOLUTIONS = ("confirmed", "backorder", "substitute", "remove", "accepted")
LINE_RESOLUTIONS = ("substitute", "remove")


class ReviewError(Exception):
    """Base class; `status_code` is the HTTP mapping."""

    status_code = 422


class NotFound(ReviewError):
    status_code = 404


class PermissionDenied(ReviewError):
    status_code = 403


class Conflict(ReviewError):
    status_code = 409


class Invalid(ReviewError):
    status_code = 422


# ---- shared helpers ----
def _load_quote(db: Session, quote_id: int) -> Quote:
    quote = db.get(Quote, quote_id)
    if quote is None:
        raise NotFound("quote %s not found" % quote_id)
    return quote


def _check_writable(quote: Quote) -> None:
    if quote.status in FINAL_STATUSES:
        raise Conflict("quote %s is %s and read-only" % (quote.id, quote.status))


def _lock(db: Session, quote: Quote, version: int) -> None:
    """Atomic compare-and-bump of quote.version."""
    res = db.execute(
        update(Quote).where(Quote.id == quote.id, Quote.version == version).values(version=version + 1)
    )
    if res.rowcount != 1:
        raise Conflict("quote %s was changed by someone else (expected version %s, now %s)" % (quote.id, version, quote.version))
    quote.version = version + 1


def _pending_step(db: Session, quote: Quote, actor: User, sequences) -> ApprovalStep:
    """The actor's pending step at one of `sequences`, else PermissionDenied."""
    step = db.scalars(
        select(ApprovalStep).where(
            ApprovalStep.quote_id == quote.id, ApprovalStep.status == "pending",
            ApprovalStep.sequence.in_(sequences), ApprovalStep.assigned_to == actor.id,
        )
    ).first()
    if step is None:
        raise PermissionDenied("%s is not the assignee of a pending step that allows this action" % actor.id)
    return step


def _lines(db: Session, quote: Quote) -> List[QuoteLine]:
    return list(db.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote.id).order_by(QuoteLine.line_no, QuoteLine.id)))


def _line_snapshot(l: QuoteLine) -> Dict[str, Any]:
    return {
        "part_number": l.part_number, "description": l.description, "quantity": l.quantity,
        "price_source": l.price_source, "unit_price": l.unit_price, "net_unit_price": l.net_unit_price,
        "line_list_total": l.line_list_total, "line_net_total": l.line_net_total, "list_price": l.list_price,
        "contract_price": l.contract_price, "stock_status": l.stock_status, "stock_by_warehouse": l.stock_by_warehouse,
        "stock_as_of": l.stock_as_of, "removed": l.removed,
    }


def _flag_snapshot(f: QuoteFlag) -> Dict[str, Any]:
    return {"status": f.status, "resolution": f.resolution, "resolved_by": f.resolved_by, "note": f.note}


def _quote_snapshot(q: Quote) -> Dict[str, Any]:
    return {
        "status": q.status, "list_total": q.list_total, "net_total": q.net_total,
        "effective_discount_pct": q.effective_discount_pct, "approval_level": q.approval_level,
    }


def _step_snapshot(s: ApprovalStep) -> Dict[str, Any]:
    return {"status": s.status, "decided_by": s.decided_by, "comment": s.comment}


def _audit_change(db, actor, action, etype, eid, quote, before, after, context=None) -> None:
    b, a = audit.diff(before, after)
    if b or a:
        audit.record(db, actor.id, action, etype, eid, before=b, after=a, quote_id=quote.id, context=context)


def _reprice_quote(db: Session, quote: Quote, actor: User, lines: List[QuoteLine]) -> None:
    before = _quote_snapshot(quote)
    t = pricing.totals(lines)
    quote.list_total, quote.net_total, quote.effective_discount_pct = t
    quote.updated_at = clock.utcnow()
    _audit_change(db, actor, "quote.repriced", "quote", quote.id, quote, before, _quote_snapshot(quote))


def _reprice_line(line: QuoteLine, quote: Quote) -> None:
    amounts = pricing.price_line(line.quantity, line.list_price, line.unit_price, line.discount_pct)
    line.net_unit_price, line.line_list_total, line.line_net_total = amounts


def _apply_part(db: Session, quote: Quote, line: QuoteLine, part_number: str) -> None:
    """Point the line at another part: new list/contract price (never manual), new description, fresh stock."""
    product = db.get(Product, part_number)
    contracts = [
        pricing.ContractRow(c.contract_price, c.valid_from, c.valid_to)
        for c in db.scalars(select(ContractPrice).where(
            ContractPrice.customer_id == quote.customer_id, ContractPrice.part_number == part_number))
    ]
    list_price = product.list_price if product is not None else pricing.ZERO
    choice = pricing.select_price(list_price, contracts, clock.today())
    stock = _fresh_stock(part_number)
    line.part_number = part_number
    line.description = product.description if product is not None else None
    line.unit = product.unit if product is not None else line.unit
    line.list_price, line.contract_price = list_price, choice.contract_price
    line.price_source, line.unit_price = choice.price_source, choice.unit_price
    line.stock_by_warehouse, line.stock_as_of, line.stock_status = stock


def _fresh_stock(part_number: str):
    from app.quoting import _stock_status  # same classification as intake

    res = get_stock_client().get_stock([part_number])[part_number]
    as_of = clock.to_naive_utc(res.as_of) if res.as_of else None
    return res.warehouses, as_of, _stock_status(res)


def _reset_line_flags(db: Session, quote: Quote, line: QuoteLine, actor: User) -> None:
    """Part changed: human-resolved data flags of the line are stale; mark them cleared so sync_flags re-raises
    the ones that still hold for the new part."""
    for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == quote.id, QuoteFlag.line_id == line.id)):
        if f.code in flags.EVALUATED_CODES and f.status == "resolved" and f.resolution != flags.CLEARED:
            before = _flag_snapshot(f)
            f.status, f.resolution, f.resolved_by, f.resolved_at = "resolved", flags.CLEARED, actor.id, clock.utcnow()
            _audit_change(db, actor, "flag.cleared", "quote_flag", f.id, quote, before, _flag_snapshot(f),
                          {"code": f.code, "reason": "part changed"})


def _sync(db: Session, quote: Quote, lines: List[QuoteLine]) -> None:
    flags.sync_flags(db, quote, lines)


# ---- services ----
def resolve_flag(
    db: Session, flag: QuoteFlag, resolution: str, note: Optional[str], actor: User, version: int,
    part_number: Optional[str] = None,
) -> QuoteFlag:
    quote = _load_quote(db, flag.quote_id)
    _check_writable(quote)
    _pending_step(db, quote, actor, (0, 2))
    note = (note or "").strip() or None
    part_number = (part_number or "").strip() or None
    if flag.status != "open":
        raise Conflict("flag %s is already resolved" % flag.id)
    if resolution not in RESOLUTIONS:
        raise Invalid("resolution must be one of: %s" % ", ".join(RESOLUTIONS))
    if resolution == "confirmed" and not note:
        raise Invalid("resolution 'confirmed' requires a note")
    line = db.get(QuoteLine, flag.line_id) if flag.line_id is not None else None
    if resolution in LINE_RESOLUTIONS and line is None:
        raise Invalid("resolution '%s' needs a line-level flag" % resolution)
    if resolution == "substitute" and not part_number:
        raise Invalid("resolution 'substitute' requires a new part number")
    if resolution == "substitute" and part_number == line.part_number:
        raise Invalid("substitute part number is the same as the current one")
    _lock(db, quote, version)

    before = _flag_snapshot(flag)
    flag.status, flag.resolution, flag.resolved_by, flag.resolved_at, flag.note = (
        "resolved", resolution, actor.id, clock.utcnow(), note,
    )
    _audit_change(db, actor, "flag.resolved", "quote_flag", flag.id, quote, before, _flag_snapshot(flag),
                  {"code": flag.code, "line_id": flag.line_id, **({"part_number": part_number} if part_number else {})})

    if resolution in LINE_RESOLUTIONS:
        lb = _line_snapshot(line)
        if resolution == "remove":
            line.removed = True
        else:
            _apply_part(db, quote, line, part_number)
            _reprice_line(line, quote)
            _reset_line_flags(db, quote, line, actor)
        _audit_change(db, actor, "line.edited", "quote_line", line.id, quote, lb, _line_snapshot(line),
                      {"via": "flag.%s" % resolution, "line_no": line.line_no})
        lines = _lines(db, quote)
        _reprice_quote(db, quote, actor, lines)
        _sync(db, quote, lines)
        if resolution == "substitute" and (flag.code, flag.line_id) in flags.evaluate(db, quote, lines):
            # the replacement part has the same problem: reopen rather than silently accept it
            rb = _flag_snapshot(flag)
            flag.status, flag.resolution, flag.resolved_by, flag.resolved_at = "open", None, None, None
            _audit_change(db, actor, "flag.reopened", "quote_flag", flag.id, quote, rb, _flag_snapshot(flag),
                          {"code": flag.code, "reason": "substitute part has the same condition"})
    db.flush()
    return flag


def edit_line(
    db: Session, line: QuoteLine, actor: User, version: int, quantity: Optional[int] = None,
    part_number: Optional[str] = None, unit_price: Optional[Decimal] = None, remove: bool = False,
) -> QuoteLine:
    quote = _load_quote(db, line.quote_id)
    _check_writable(quote)
    rules = load_rules()
    if actor.role != rules.specialist_role:
        raise PermissionDenied("only a quote specialist can edit lines")
    step = _pending_step(db, quote, actor, (0, 2))
    part_number = (part_number or "").strip() or None
    if line.removed:
        raise Invalid("line %s is removed" % line.line_no)
    if quantity is None and part_number is None and unit_price is None and not remove:
        raise Invalid("nothing to change")
    if quantity is not None and quantity <= 0:
        raise Invalid("quantity must be positive")
    if unit_price is not None and unit_price < 0:
        raise Invalid("unit_price must not be negative")
    _lock(db, quote, version)

    lb = _line_snapshot(line)
    if remove:
        line.removed = True
    else:
        if part_number is not None and part_number != line.part_number:
            _apply_part(db, quote, line, part_number)
            _reset_line_flags(db, quote, line, actor)
        if quantity is not None:
            line.quantity = quantity
        manual = unit_price is not None
        if manual:
            line.unit_price = unit_price.quantize(pricing.UNIT_PRICE_Q)
            line.price_source = "manual"
        _reprice_line(line, quote)
    _audit_change(db, actor, "line.edited", "quote_line", line.id, quote, lb, _line_snapshot(line),
                  {"line_no": line.line_no, "step_sequence": step.sequence})

    if not remove and unit_price is not None:
        _raise_manual_price(db, quote, line, lb["unit_price"], actor)
    lines = _lines(db, quote)
    _reprice_quote(db, quote, actor, lines)
    _sync(db, quote, lines)
    if step.sequence == 2:
        # edits after the review invalidate the downstream approvals: supersede and route again
        route_quote(db, quote, actor.id)
    db.flush()
    return line


def _raise_manual_price(db: Session, quote: Quote, line: QuoteLine, previous: Decimal, actor: User) -> None:
    detail = {"previous_unit_price": str(previous), "unit_price": str(line.unit_price), "set_by": actor.id}
    flag = db.scalars(select(QuoteFlag).where(
        QuoteFlag.quote_id == quote.id, QuoteFlag.line_id == line.id, QuoteFlag.code == MANUAL_PRICE)).first()
    if flag is None:
        flag = QuoteFlag(quote_id=quote.id, line_id=line.id, code=MANUAL_PRICE, detail=detail, status="open")
        db.add(flag)
        db.flush()
        audit.record(db, actor.id, "flag.raised", "quote_flag", flag.id, quote_id=quote.id,
                     after={"code": MANUAL_PRICE, "line_id": line.id, "status": "open", "detail": detail})
    else:
        before = _flag_snapshot(flag)
        flag.detail = detail
        flag.status, flag.resolution, flag.resolved_by, flag.resolved_at, flag.note = "open", None, None, None, None
        _audit_change(db, actor, "flag.reopened", "quote_flag", flag.id, quote, before, _flag_snapshot(flag),
                      {"code": MANUAL_PRICE, "detail": detail})


def edit_discount(db: Session, quote: Quote, new_pct: Decimal, actor: User, version: int) -> Quote:
    """Change the quote-level discount (specialist assigned to step 0 or 2 only). Re-prices every line and the totals.

    Rule 2: a discount a person changed must be approved by someone else, so the quote carries a `discount_changed`
    flag that forces step 1 to at least regional_manager. Edited at step 2 it re-routes (old steps superseded).
    """
    _check_writable(quote)
    if actor.role != load_rules().specialist_role:
        raise PermissionDenied("only a quote specialist can change the discount")
    step = _pending_step(db, quote, actor, (0, 2))
    if new_pct is None or new_pct < 0 or new_pct > 100:
        raise Invalid("proposed_discount_pct must be between 0 and 100")
    new_pct = new_pct.quantize(pricing.PCT_Q)
    if new_pct == quote.proposed_discount_pct:
        raise Invalid("discount is already %s%%" % new_pct)
    _lock(db, quote, version)

    before = {"proposed_discount_pct": quote.proposed_discount_pct, **_quote_snapshot(quote)}
    previous = quote.proposed_discount_pct
    quote.proposed_discount_pct = new_pct
    lines = _lines(db, quote)
    for line in lines:
        line.discount_pct = new_pct
        _reprice_line(line, quote)
    t = pricing.totals(lines)
    quote.list_total, quote.net_total, quote.effective_discount_pct = t
    quote.updated_at = clock.utcnow()
    _audit_change(db, actor, "quote.discount_changed", "quote", quote.id, quote, before,
                  {"proposed_discount_pct": new_pct, **_quote_snapshot(quote)},
                  {"step_sequence": step.sequence, "lines": len(lines)})
    _raise_discount_changed(db, quote, previous, actor)
    _sync(db, quote, lines)
    if step.sequence == 2:
        route_quote(db, quote, actor.id)
    db.flush()
    return quote


def _raise_discount_changed(db: Session, quote: Quote, previous: Decimal, actor: User) -> None:
    detail = {"previous_discount_pct": str(previous), "discount_pct": str(quote.proposed_discount_pct), "set_by": actor.id}
    flag = db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == quote.id, QuoteFlag.code == DISCOUNT_CHANGED)).first()
    if flag is None:
        flag = QuoteFlag(quote_id=quote.id, line_id=None, code=DISCOUNT_CHANGED, detail=detail, status="open")
        db.add(flag)
        db.flush()
        audit.record(db, actor.id, "flag.raised", "quote_flag", flag.id, quote_id=quote.id,
                     after={"code": DISCOUNT_CHANGED, "line_id": None, "status": "open", "detail": detail})
    else:
        before = _flag_snapshot(flag)
        flag.detail = detail
        flag.status, flag.resolution, flag.resolved_by, flag.resolved_at, flag.note = "open", None, None, None, None
        _audit_change(db, actor, "flag.reopened", "quote_flag", flag.id, quote, before, _flag_snapshot(flag),
                      {"code": DISCOUNT_CHANGED, "detail": detail})


def _decide(step: ApprovalStep, status: str, actor: User, comment: Optional[str]) -> None:
    step.status, step.decided_by, step.decided_at, step.comment = status, actor.id, clock.utcnow(), comment


def _set_quote_status(db: Session, quote: Quote, status: str, actor: User) -> None:
    before = {"status": quote.status}
    quote.status = status
    quote.updated_at = clock.utcnow()
    _audit_change(db, actor, "quote.status_changed", "quote", quote.id, quote, before, {"status": status})


def _own_step(step: ApprovalStep, actor: User) -> None:
    if step.assigned_to != actor.id:
        raise PermissionDenied("step %s is assigned to %s, not %s" % (step.id, step.assigned_to, actor.id))


def approve_step(db: Session, step: ApprovalStep, actor: User, version: int, comment: Optional[str] = None) -> ApprovalStep:
    quote = _load_quote(db, step.quote_id)
    _check_writable(quote)
    _own_step(step, actor)
    if step.status != "pending":
        raise Conflict("step %s is %s, not pending" % (step.id, step.status))
    if step.sequence == 0:
        raise Invalid("step 0 is completed with complete-review")
    _lock(db, quote, version)
    _approve(db, quote, step, actor, (comment or "").strip() or None)
    _advance(db, quote, step, actor)
    return step


def _approve(db: Session, quote: Quote, step: ApprovalStep, actor: User, comment: Optional[str]) -> None:
    before = _step_snapshot(step)
    _decide(step, "approved", actor, comment)
    _audit_change(db, actor, "step.approved", "approval_step", step.id, quote, before, _step_snapshot(step),
                  {"sequence": step.sequence, "step_type": step.step_type})
    db.flush()  # sessions run with autoflush off; later queries must see the decision


def _advance(db: Session, quote: Quote, step: ApprovalStep, actor: User) -> None:
    nxt = db.scalars(
        select(ApprovalStep).where(ApprovalStep.quote_id == quote.id, ApprovalStep.status == "waiting",
                                   ApprovalStep.sequence > step.sequence).order_by(ApprovalStep.sequence)
    ).first()
    if nxt is None:
        _set_quote_status(db, quote, "approved", actor)
    else:
        nxt.status = "pending"
        _audit_change(db, actor, "step.activated", "approval_step", nxt.id, quote, {"status": "waiting"},
                      {"status": "pending"}, {"sequence": nxt.sequence, "step_type": nxt.step_type})
        _set_quote_status(db, quote, QUOTE_STATUS_FOR_SEQUENCE[nxt.sequence], actor)
    db.flush()


def reject_step(db: Session, step: ApprovalStep, actor: User, version: int, comment: Optional[str]) -> ApprovalStep:
    quote = _load_quote(db, step.quote_id)
    _check_writable(quote)
    _own_step(step, actor)
    if step.status != "pending":
        raise Conflict("step %s is %s, not pending" % (step.id, step.status))
    comment = (comment or "").strip()
    if not comment:
        raise Invalid("rejecting requires a comment")
    _lock(db, quote, version)
    before = _step_snapshot(step)
    _decide(step, "rejected", actor, comment)
    _audit_change(db, actor, "step.rejected", "approval_step", step.id, quote, before, _step_snapshot(step),
                  {"sequence": step.sequence, "step_type": step.step_type})
    for other in db.scalars(select(ApprovalStep).where(
            ApprovalStep.quote_id == quote.id, ApprovalStep.status.in_(("waiting", "pending")), ApprovalStep.id != step.id)):
        ob = other.status
        other.status = "superseded"
        _audit_change(db, actor, "step.superseded", "approval_step", other.id, quote, {"status": ob},
                      {"status": "superseded"}, {"sequence": other.sequence, "step_type": other.step_type})
    _set_quote_status(db, quote, "rejected", actor)
    db.flush()
    return step


def complete_review(db: Session, step: ApprovalStep, actor: User, version: int, comment: Optional[str] = None) -> ApprovalStep:
    quote = _load_quote(db, step.quote_id)
    _check_writable(quote)
    _own_step(step, actor)
    if step.status != "pending":
        raise Conflict("step %s is %s, not pending" % (step.id, step.status))
    if step.sequence != 0:
        raise Invalid("complete-review applies to the specialist review step only")
    blocking = list(db.scalars(select(QuoteFlag).where(
        QuoteFlag.quote_id == quote.id, QuoteFlag.status == "open", QuoteFlag.code.notin_(NON_BLOCKING))))
    if blocking:
        raise Conflict("open flags must be resolved first: %s" % ", ".join(sorted({f.code for f in blocking})))
    _lock(db, quote, version)
    _approve(db, quote, step, actor, (comment or "").strip() or None)
    route_quote(db, quote, actor.id)
    db.flush()
    return step
