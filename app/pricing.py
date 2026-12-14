"""Pure pricing functions (no DB, no clock). Money is Decimal; line totals round to cents HALF_UP."""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, NamedTuple, Optional

CENT = Decimal("0.01")
UNIT_PRICE_Q = Decimal("0.0001")
PCT_Q = Decimal("0.0001")
HUNDRED = Decimal(100)
ZERO = Decimal(0)


def to_cents(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


class ContractRow(NamedTuple):
    price: Decimal
    valid_from: date
    valid_to: date


@dataclass(frozen=True)
class PriceChoice:
    unit_price: Decimal
    price_source: str  # "contract" | "list"
    contract_price: Optional[Decimal]  # the valid contract price used, else None
    expired: Optional[ContractRow]  # most recent expired contract when no valid one exists (flag expired_contract)


def select_price(list_price: Decimal, contracts: Iterable[ContractRow], today: date) -> PriceChoice:
    """Valid contract (valid_from <= today <= valid_to) wins; otherwise list price.

    Future-dated contracts are ignored. If rows exist but only expired ones (valid_to < today),
    the latest-expiring one is returned in `expired` so the caller can flag it.
    """
    rows = list(contracts)
    valid = [c for c in rows if c.valid_from <= today <= c.valid_to]
    if valid:
        best = max(valid, key=lambda c: c.valid_from)
        return PriceChoice(best.price, "contract", best.price, None)
    expired = [c for c in rows if c.valid_to < today]
    return PriceChoice(
        list_price, "list", None, max(expired, key=lambda c: c.valid_to) if expired else None
    )


class LineAmounts(NamedTuple):
    net_unit_price: Decimal  # 4 dp, for display; totals use the unrounded value
    line_list_total: Decimal
    line_net_total: Decimal


def price_line(quantity: int, list_price: Decimal, unit_price: Decimal, discount_pct: Decimal) -> LineAmounts:
    net_unit = unit_price * (1 - discount_pct / HUNDRED)
    return LineAmounts(
        net_unit.quantize(UNIT_PRICE_Q, rounding=ROUND_HALF_UP),
        to_cents(quantity * list_price),
        to_cents(quantity * net_unit),
    )


class Totals(NamedTuple):
    list_total: Decimal
    net_total: Decimal
    effective_discount_pct: Decimal


def effective_discount_pct(list_total: Decimal, net_total: Decimal) -> Decimal:
    """(1 - net/list) * 100, 4 dp. 0 when list total is 0."""
    if list_total == 0:
        return ZERO.quantize(PCT_Q)
    return ((1 - net_total / list_total) * HUNDRED).quantize(PCT_Q, rounding=ROUND_HALF_UP)


def totals(lines: Iterable) -> Totals:
    """Sum non-removed lines (objects with line_list_total, line_net_total, removed)."""
    active = [l for l in lines if not l.removed]
    lt = sum((l.line_list_total for l in active), ZERO)
    nt = sum((l.line_net_total for l in active), ZERO)
    return Totals(lt, nt, effective_discount_pct(lt, nt))
