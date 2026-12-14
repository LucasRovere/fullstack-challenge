"""Global audit log: `/audit` page and `GET /api/audit`, newest first, filterable by quote, actor and action."""
from typing import Any, List, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import AuditEvent, User
from app.web import load_nav, templates

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

api_router = APIRouter(prefix="/api/audit", tags=["audit"])
page_router = APIRouter(include_in_schema=False, dependencies=[Depends(load_nav)])


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    occurred_at: Any
    actor_id: str
    action: str
    entity_type: str
    entity_id: str
    quote_id: Optional[int] = None
    before: Optional[dict] = None
    after: Optional[dict] = None
    context: Optional[dict] = None


class AuditPage(BaseModel):
    items: List[AuditEventOut]
    total: int
    page: int
    page_size: int


def _filters(quote_id: Optional[int], actor: Optional[str], action: Optional[str]):
    conds = []
    if quote_id is not None:
        conds.append(AuditEvent.quote_id == quote_id)
    if actor:
        conds.append(AuditEvent.actor_id == actor)
    if action:
        conds.append(AuditEvent.action == action)
    return conds


def query_audit(
    db: Session, quote_id: Optional[int] = None, actor: Optional[str] = None, action: Optional[str] = None,
    page: int = 1, page_size: int = DEFAULT_PAGE_SIZE,
):
    """(events newest first, total matching). `page` is 1-based."""
    conds = _filters(quote_id, actor, action)
    total = db.scalar(select(func.count()).select_from(AuditEvent).where(*conds)) or 0
    items = db.scalars(
        select(AuditEvent).where(*conds)
        .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
        .limit(page_size).offset((page - 1) * page_size)
    ).all()
    return items, total


@api_router.get("", response_model=AuditPage)
def api_audit(
    quote_id: Optional[int] = None, actor: Optional[str] = None, action: Optional[str] = None,
    page: int = Query(1, ge=1), page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
):
    items, total = query_audit(db, quote_id, actor, action, page, page_size)
    return AuditPage(items=items, total=total, page=page, page_size=page_size)


@page_router.get("/audit")
def audit_page(
    request: Request, quote: str = "", actor: str = "", action: str = "", page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
):
    quote = quote.strip()
    error = None
    quote_id = None
    if quote:
        try:
            quote_id = int(quote)
        except ValueError:
            error = "Quote must be a whole number"
    if error:
        items, total = [], 0
    else:
        items, total = query_audit(db, quote_id, actor or None, action or None, page, DEFAULT_PAGE_SIZE)
    pages = max(1, -(-total // DEFAULT_PAGE_SIZE))

    def link(p: int) -> str:
        q = {k: v for k, v in (("quote", quote), ("actor", actor), ("action", action)) if v}
        q["page"] = p
        return "/audit?" + urlencode(q)

    actors = [r[0] for r in db.execute(select(AuditEvent.actor_id).distinct().order_by(AuditEvent.actor_id))]
    actions = [r[0] for r in db.execute(select(AuditEvent.action).distinct().order_by(AuditEvent.action))]
    return templates.TemplateResponse(request, "audit.html", {
        "events": items, "total": total, "page": page, "pages": pages, "quote": quote, "actor": actor,
        "action": action, "actors": actors, "actions": actions, "error": error,
        "names": {u.id: u.name for u in db.scalars(select(User))},
        "prev_url": link(page - 1) if page > 1 else None, "next_url": link(page + 1) if page < pages else None,
    }, status_code=422 if error else 200)
