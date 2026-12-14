"""Pipeline step: turn a processed draft into a priced quote with stock and flags (status `processing`).

Routing (app/routing.py) runs next in DRAFT_PIPELINE and moves the quote out of `processing`.
"""
from typing import Dict, List

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import audit, clock, flags, pricing
from app.models import ContractPrice, Draft, Product, Quote, QuoteLine, ReferenceDataMeta
from app.stock_client import NOT_FOUND, OK, StockClient, StockResult, get_stock_client


def _stock_status(result: StockResult) -> str:
    if result.status == NOT_FOUND:
        return "not_found"
    if result.status == OK:
        return "out_of_stock" if all(v == 0 for v in result.warehouses.values()) else "in_stock"
    return "unavailable"


def create_quote(db: Session, draft: Draft, stock: StockClient) -> Quote:
    items = draft.raw_json["lines"]
    parts = [i["part_number"] for i in items]
    # Stock lookups happen before any write so the DB is not held locked during retries.
    stock_by_part = stock.get_stock(parts)

    products: Dict[str, Product] = {
        p.part_number: p for p in db.scalars(select(Product).where(Product.part_number.in_(parts)))
    }
    contracts: Dict[str, List[pricing.ContractRow]] = {}
    for c in db.scalars(
        select(ContractPrice).where(ContractPrice.customer_id == draft.customer_id, ContractPrice.part_number.in_(parts))
    ):
        contracts.setdefault(c.part_number, []).append(pricing.ContractRow(c.contract_price, c.valid_from, c.valid_to))
    meta = db.scalars(select(ReferenceDataMeta)).first()

    now = clock.utcnow()
    quote = Quote(
        draft_id=draft.id, rfq_id=draft.rfq_id, customer_id=draft.customer_id, prepared_by=draft.prepared_by,
        status="processing", proposed_discount_pct=draft.proposed_discount_pct,
        reference_exported_at=meta.exported_at if meta else None, version=1, created_at=now, updated_at=now,
    )
    db.add(quote)
    db.flush()
    audit.record(
        db, audit.SYSTEM, "quote.created", "quote", quote.id,
        after={"status": "processing", "draft_id": draft.id, "customer_id": quote.customer_id, "lines": len(items)},
        quote_id=quote.id,
    )

    today = clock.today()
    lines: List[QuoteLine] = []
    for n, item in enumerate(items, start=1):
        pn = item["part_number"]
        product = products.get(pn)
        list_price = product.list_price if product is not None else pricing.ZERO  # unknown part: flagged
        choice = pricing.select_price(list_price, contracts.get(pn, []), today)
        amounts = pricing.price_line(item["quantity"], list_price, choice.unit_price, draft.proposed_discount_pct)
        res = stock_by_part[pn]
        as_of = clock.to_naive_utc(res.as_of) if res.as_of else None
        lines.append(QuoteLine(
            quote_id=quote.id, line_no=item.get("line") or n, part_number=pn,
            description=item.get("description") or (product.description if product else None),
            quantity=item["quantity"], unit=item["unit"], extraction_confidence=item.get("extraction_confidence"),
            list_price=list_price, contract_price=choice.contract_price, price_source=choice.price_source,
            unit_price=choice.unit_price, discount_pct=draft.proposed_discount_pct,
            net_unit_price=amounts.net_unit_price, line_list_total=amounts.line_list_total,
            line_net_total=amounts.line_net_total, stock_by_warehouse=res.warehouses, stock_as_of=as_of,
            stock_status=_stock_status(res), removed=False,
        ))
    db.add_all(lines)
    db.flush()

    t = pricing.totals(lines)
    quote.list_total, quote.net_total, quote.effective_discount_pct = t
    audit.record(
        db, audit.SYSTEM, "quote.priced", "quote", quote.id,
        after={
            "list_total": t.list_total, "net_total": t.net_total,
            "effective_discount_pct": t.effective_discount_pct,
        },
        quote_id=quote.id,
        context={"lines": [
            {"line_no": l.line_no, "part_number": l.part_number, "price_source": l.price_source,
             "unit_price": l.unit_price, "line_net_total": l.line_net_total}
            for l in lines
        ]},
    )
    flags.sync_flags(db, quote, lines)
    return quote


def create_quote_step(db: Session, draft: Draft) -> None:
    create_quote(db, draft, get_stock_client())
