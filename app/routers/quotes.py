from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import ApprovalStep, Customer, Quote, QuoteFlag, User
from app.routers.admin import templates

router = APIRouter(include_in_schema=False)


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
    names = {u.id: u.name for u in db.scalars(select(User))}
    return templates.TemplateResponse(request, "quotes.html", {"rows": rows, "steps": steps, "names": names})
