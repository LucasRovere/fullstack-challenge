"""Approval routing: approval level, approver resolution (role/region, OOO backup chain), step creation.

`route_quote` is re-runnable: it supersedes every non-final step and creates fresh ones from the current state.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, clock
from app.flags import DISCOUNT_CHANGED, MANUAL_PRICE, NO_AVAILABLE_APPROVER
from app.models import ApprovalStep, Customer, Quote, QuoteFlag, QuoteLine, User
from app.rules import Rules, load_rules

SPECIALIST = "specialist"
REGIONAL_MANAGER = "regional_manager"
VP_SALES = "vp_sales"

NON_FINAL = ("waiting", "pending")
QUOTE_STATUS_FOR_SEQUENCE = {0: "pending_review", 1: "pending_approval", 2: "pending_signoff"}
CLEARED = "condition_cleared"
NON_BLOCKING_CODES = (NO_AVAILABLE_APPROVER, MANUAL_PRICE, DISCOUNT_CHANGED)


def _money(v: Decimal) -> str:
    return "{:,.2f}".format(v)


def _pct(v: Decimal) -> str:
    return "{:.2f}".format(v)


def _num(v: Decimal) -> str:
    return "{:,}".format(v.normalize() if v == v.to_integral() else v)


MANUAL_PRICE_REASON = "manual price needs approval by a different person"
DISCOUNT_CHANGED_REASON = "discount changed by a specialist needs approval by a different person"


def approval_level(
    rules: Rules, eff_discount: Decimal, net_total: Decimal, manual_price: bool = False,
    discount_changed: bool = False,
) -> Tuple[str, str]:
    """(level, reason). Strict '>' on discount; '>=' on net total: exactly 15 -> specialist, exactly 25 -> manager.

    A manual price or an edited discount (rule 2: a price change a person must approve) lifts a specialist-only quote to at least
    regional manager, so the specialist who set the price is never the only approver.
    """
    if eff_discount > rules.vp_discount_over_pct:
        return VP_SALES, "discount %s%% > %s%%" % (_pct(eff_discount), _num(rules.vp_discount_over_pct))
    reasons = []
    if eff_discount > rules.manager_discount_over_pct:
        reasons.append("discount %s%% > %s%%" % (_pct(eff_discount), _num(rules.manager_discount_over_pct)))
    if net_total >= rules.manager_net_total_at_least:
        reasons.append("net total %s >= %s" % (_money(net_total), _money(rules.manager_net_total_at_least)))
    if manual_price:
        reasons.append(MANUAL_PRICE_REASON)
    if discount_changed:
        reasons.append(DISCOUNT_CHANGED_REASON)
    if reasons:
        return REGIONAL_MANAGER, "; ".join(reasons)
    return SPECIALIST, "discount %s%% <= %s%% and net total %s < %s" % (
        _pct(eff_discount), _num(rules.manager_discount_over_pct),
        _money(net_total), _money(rules.manager_net_total_at_least),
    )


def is_out_of_office(user: User, today) -> bool:
    return (
        user.out_of_office_from is not None
        and user.out_of_office_to is not None
        and user.out_of_office_from <= today <= user.out_of_office_to
    )


@dataclass
class Resolution:
    original: Optional[str]
    assigned: Optional[str]  # None only when there is no user for the role at all
    chain: List[str]  # users visited, original first
    available: bool
    note: str  # "U02 OOO -> U04", or "" when the original is in


def resolve_available(db: Session, original: User, today) -> Resolution:
    """Follow backup_approver_id from `original` until someone is in. Stops on a cycle or missing backup."""
    chain = [original.id]
    user = original
    while is_out_of_office(user, today):
        nxt = user.backup_approver_id
        if nxt is None or nxt in chain:
            note = " OOO -> ".join(chain) + " OOO"
            note += " (no backup)" if nxt is None else " (backup cycle at %s)" % nxt
            return Resolution(original.id, original.id, chain, False, note)
        chain.append(nxt)
        user = db.get(User, nxt)
        if user is None:
            return Resolution(original.id, original.id, chain, False, " OOO -> ".join(chain[:-1]) + " OOO (unknown backup)")
    note = " OOO -> ".join(chain) if len(chain) > 1 else ""
    return Resolution(original.id, user.id, chain, True, note)


def find_role_user(db: Session, role: str, region: Optional[str] = None) -> Optional[User]:
    q = select(User).where(User.role == role)
    if region is not None:
        q = q.where(User.region == region)
    return db.scalars(q.order_by(User.id)).first()


def _open_flags(db: Session, quote: Quote) -> List[QuoteFlag]:
    """Open flags that need specialist review. no_available_approver (routing-raised) and manual_price/discount_changed (need a
    manager, not a review) do not block step 0."""
    return list(db.scalars(
        select(QuoteFlag)
        .where(
            QuoteFlag.quote_id == quote.id, QuoteFlag.status == "open",
            QuoteFlag.code.notin_(NON_BLOCKING_CODES),
        )
        .order_by(QuoteFlag.id)
    ))


def has_manual_price(db: Session, quote: Quote) -> bool:
    return db.scalars(
        select(QuoteLine.id).where(QuoteLine.quote_id == quote.id, QuoteLine.price_source == "manual", QuoteLine.removed.is_(False))
    ).first() is not None


def has_discount_changed(db: Session, quote: Quote) -> bool:
    """A specialist edited the quote discount (sticky: the marker flag is never deleted)."""
    return db.scalars(
        select(QuoteFlag.id).where(QuoteFlag.quote_id == quote.id, QuoteFlag.code == DISCOUNT_CHANGED)
    ).first() is not None


def _step_snapshot(s: ApprovalStep) -> dict:
    return {
        "sequence": s.sequence, "step_type": s.step_type, "status": s.status, "assigned_to": s.assigned_to,
        "original_assignee": s.original_assignee, "routing_reason": s.routing_reason,
    }


def route_quote(db: Session, quote: Quote, actor_id: str = audit.SYSTEM, rules: Optional[Rules] = None) -> List[ApprovalStep]:
    """(Re)route a quote. Returns the newly created steps, in sequence order."""
    rules = rules or load_rules()
    today = clock.today()
    now = clock.utcnow()
    before = {"status": quote.status, "approval_level": quote.approval_level, "rules_version": quote.rules_version}

    # 1. supersede non-final steps
    for old in db.scalars(select(ApprovalStep).where(ApprovalStep.quote_id == quote.id, ApprovalStep.status.in_(NON_FINAL))):
        prev = old.status
        old.status = "superseded"
        audit.record(
            db, actor_id, "step.superseded", "approval_step", old.id,
            before={"status": prev}, after={"status": "superseded"}, quote_id=quote.id,
            context={"sequence": old.sequence, "step_type": old.step_type},
        )

    # 2. routing-raised flag is recomputed from scratch
    for f in db.scalars(select(QuoteFlag).where(
        QuoteFlag.quote_id == quote.id, QuoteFlag.code == NO_AVAILABLE_APPROVER, QuoteFlag.status == "open"
    )):
        f.status, f.resolution, f.resolved_by, f.resolved_at = "resolved", CLEARED, actor_id, now
        audit.record(
            db, actor_id, "flag.cleared", "quote_flag", f.id, before={"status": "open"},
            after={"status": "resolved", "resolution": CLEARED}, quote_id=quote.id, context={"code": f.code},
        )

    # 3. level (stored even while flagged: it is what step 1 will use once flags are resolved)
    customer = db.get(Customer, quote.customer_id)
    level, level_reason = approval_level(rules, quote.effective_discount_pct, quote.net_total, has_manual_price(db, quote),
        has_discount_changed(db, quote))
    quote.approval_level = level
    quote.rules_version = rules.version

    # 4. plan steps: (sequence, type, role, original user, reason)
    plan = []
    open_flags = _open_flags(db, quote)
    preparer = db.get(User, quote.prepared_by)
    if open_flags:
        codes = sorted({f.code for f in open_flags})
        plan.append((0, "specialist_review", rules.specialist_role, preparer, "open flags: %s" % ", ".join(codes)))
    else:
        if level == VP_SALES:
            plan.append((1, "manager_approval", rules.vp_role, find_role_user(db, rules.vp_role), level_reason))
        elif level == REGIONAL_MANAGER:
            plan.append((
                1, "manager_approval", rules.manager_role,
                find_role_user(db, rules.manager_role, customer.region), level_reason,
            ))
        plan.append((2, "specialist_signoff", rules.specialist_role, preparer, "final sign-off by preparing specialist"))

    # 5. create
    steps: List[ApprovalStep] = []
    unassignable = []
    for i, (seq, step_type, role, user, reason) in enumerate(plan):
        if user is None:
            res = Resolution(None, None, [], False, "no %s user found" % role)
        else:
            res = resolve_available(db, user, today)
        full_reason = reason + ("; " + res.note if res.note else "")
        if not res.available:
            unassignable.append({"sequence": seq, "step_type": step_type, "original": res.original, "chain": res.chain})
        step = ApprovalStep(
            quote_id=quote.id, sequence=seq, step_type=step_type, required_role=role,
            assigned_to=res.assigned, original_assignee=res.original, routing_reason=full_reason,
            status="pending" if i == 0 else "waiting", created_at=now,
        )
        db.add(step)
        db.flush()
        steps.append(step)
        audit.record(
            db, actor_id, "step.created", "approval_step", step.id,
            before=None, after=_step_snapshot(step), quote_id=quote.id,
        )

    if unassignable:
        flag = QuoteFlag(quote_id=quote.id, line_id=None, code=NO_AVAILABLE_APPROVER, detail={"steps": unassignable}, status="open")
        db.add(flag)
        db.flush()
        audit.record(
            db, actor_id, "flag.raised", "quote_flag", flag.id,
            after={"code": flag.code, "line_id": None, "status": "open", "detail": flag.detail}, quote_id=quote.id,
        )

    quote.status = QUOTE_STATUS_FOR_SEQUENCE[steps[0].sequence]
    quote.updated_at = now
    after = {"status": quote.status, "approval_level": quote.approval_level, "rules_version": quote.rules_version}
    b, a = audit.diff(before, after)
    audit.record(
        db, actor_id, "quote.routed", "quote", quote.id, before=b, after=a, quote_id=quote.id,
        context={
            "level_reason": level_reason, "rules_version": rules.version,
            "steps": [_step_snapshot(s) for s in steps],
        },
    )
    db.flush()
    return steps


def route_quote_step(db: Session, draft) -> None:
    """Pipeline step: route the quote created from `draft`."""
    quote = db.scalars(select(Quote).where(Quote.draft_id == draft.id)).one()
    route_quote(db, quote, audit.SYSTEM)
