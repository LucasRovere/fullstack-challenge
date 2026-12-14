"""Line/quote flag evaluation. Re-evaluation is idempotent: see sync_flags."""
from datetime import timedelta
from typing import Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, clock, pricing
from app.models import ContractPrice, Product, Quote, QuoteFlag, QuoteLine, ReferenceDataMeta

LOW_CONFIDENCE = "low_confidence"
OUT_OF_STOCK = "out_of_stock"
PART_NOT_FOUND = "part_not_found"
STALE_STOCK = "stale_stock"
STALE_EXPORT = "stale_export"
STOCK_UNAVAILABLE = "stock_unavailable"
DISCONTINUED = "discontinued"
EXPIRED_CONTRACT = "expired_contract"
MANUAL_PRICE = "manual_price"  # raised by line edits (phase 4)
NO_AVAILABLE_APPROVER = "no_available_approver"  # raised by routing (phase 3)
DISCOUNT_CHANGED = "discount_changed"  # raised when a specialist edits the quote discount (like manual_price)

# Codes this module evaluates from data. manual_price / discount_changed / no_available_approver are managed elsewhere
# and never touched by sync_flags.
EVALUATED_CODES = frozenset(
    [LOW_CONFIDENCE, OUT_OF_STOCK, PART_NOT_FOUND, STALE_STOCK, STALE_EXPORT, STOCK_UNAVAILABLE, DISCONTINUED, EXPIRED_CONTRACT]
)

CONFIDENCE_THRESHOLD = 0.85
STOCK_MAX_AGE = timedelta(hours=24)
EXPORT_MAX_AGE = timedelta(hours=36)

CLEARED = "condition_cleared"  # auto-resolution when a flag's condition no longer holds

FlagKey = Tuple[str, Optional[int]]  # (code, line_id)


def _hours(td: timedelta) -> float:
    return round(td.total_seconds() / 3600, 2)


def evaluate(db: Session, quote: Quote, lines: List[QuoteLine]) -> Dict[FlagKey, dict]:
    """Which flags currently apply to the quote, as {(code, line_id): detail}. Lines must have ids."""
    now = clock.utcnow()
    today = clock.today()
    result: Dict[FlagKey, dict] = {}

    meta = db.scalars(select(ReferenceDataMeta)).first()
    if meta is not None and now - meta.exported_at > EXPORT_MAX_AGE:
        result[(STALE_EXPORT, None)] = {
            "exported_at": meta.exported_at_raw,
            "age_hours": _hours(now - meta.exported_at),
            "max_hours": 36,
        }

    active = [l for l in lines if not l.removed]
    products = {
        p.part_number: p
        for p in db.scalars(select(Product).where(Product.part_number.in_([l.part_number for l in active])))
    }
    contracts: Dict[str, List[pricing.ContractRow]] = {}
    for c in db.scalars(
        select(ContractPrice).where(
            ContractPrice.customer_id == quote.customer_id,
            ContractPrice.part_number.in_([l.part_number for l in active]),
        )
    ):
        contracts.setdefault(c.part_number, []).append(pricing.ContractRow(c.contract_price, c.valid_from, c.valid_to))

    for l in active:
        k = lambda code: (code, l.id)  # noqa: E731
        if l.extraction_confidence is not None and l.extraction_confidence < CONFIDENCE_THRESHOLD:
            result[k(LOW_CONFIDENCE)] = {"confidence": l.extraction_confidence, "threshold": CONFIDENCE_THRESHOLD}

        product = products.get(l.part_number)
        if l.stock_status == "not_found":
            result[k(PART_NOT_FOUND)] = {"reason": "stock_api_404"}
        elif product is None:
            result[k(PART_NOT_FOUND)] = {"reason": "not_in_products"}
        if l.stock_status == "out_of_stock":
            result[k(OUT_OF_STOCK)] = {"warehouses": l.stock_by_warehouse}
        if l.stock_status == "unavailable":
            result[k(STOCK_UNAVAILABLE)] = {"attempts": 3}
        if l.stock_as_of is not None and now - l.stock_as_of > STOCK_MAX_AGE:
            result[k(STALE_STOCK)] = {
                "as_of": l.stock_as_of.isoformat() + "Z",
                "age_hours": _hours(now - l.stock_as_of),
                "max_hours": 24,
            }
        if product is not None and product.status == "discontinued":
            result[k(DISCONTINUED)] = {"replaced_by": product.replaced_by}
        if l.price_source != "manual" and product is not None:
            choice = pricing.select_price(product.list_price, contracts.get(l.part_number, []), today)
            if choice.expired is not None:
                result[k(EXPIRED_CONTRACT)] = {
                    "contract_price": str(choice.expired.price),
                    "valid_to": choice.expired.valid_to.isoformat(),
                }
    return result


def sync_flags(db: Session, quote: Quote, lines: Optional[List[QuoteLine]] = None) -> List[QuoteFlag]:
    """Reconcile stored flags with the current conditions. Returns flags newly raised/reopened.

    - condition holds, flag exists (open or resolved): left as is (resolved stays resolved);
      an auto-cleared flag whose condition returns is reopened.
    - condition holds, no flag: new open flag (audit flag.raised).
    - condition gone, open flag: auto-resolved as `condition_cleared` (audit flag.cleared).
    Resolved flags are never deleted. Only EVALUATED_CODES are considered.
    """
    if lines is None:
        lines = list(db.scalars(select(QuoteLine).where(QuoteLine.quote_id == quote.id).order_by(QuoteLine.line_no)))
    wanted = evaluate(db, quote, lines)
    existing = {
        (f.code, f.line_id): f
        for f in db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == quote.id))
        if f.code in EVALUATED_CODES
    }
    raised: List[QuoteFlag] = []
    for key, detail in wanted.items():
        flag = existing.get(key)
        if flag is None:
            flag = QuoteFlag(quote_id=quote.id, line_id=key[1], code=key[0], detail=detail, status="open")
            db.add(flag)
            db.flush()
        elif flag.status == "resolved" and flag.resolution == CLEARED:
            flag.status, flag.resolution, flag.resolved_by, flag.resolved_at = "open", None, None, None
            flag.detail = detail
        else:
            continue
        raised.append(flag)
        audit.record(
            db, audit.SYSTEM, "flag.raised", "quote_flag", flag.id,
            after={"code": flag.code, "line_id": flag.line_id, "status": "open", "detail": detail},
            quote_id=quote.id,
        )
    for key, flag in existing.items():
        if key not in wanted and flag.status == "open":
            flag.status, flag.resolution, flag.resolved_by, flag.resolved_at = (
                "resolved", CLEARED, audit.SYSTEM, clock.utcnow(),
            )
            audit.record(
                db, audit.SYSTEM, "flag.cleared", "quote_flag", flag.id,
                before={"status": "open"}, after={"status": "resolved", "resolution": CLEARED},
                quote_id=quote.id, context={"code": flag.code, "line_id": flag.line_id},
            )
    db.flush()
    return raised
