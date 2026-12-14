"""Shared Jinja2 setup for server-rendered pages (filters, nav context)."""
import json
from pathlib import Path
from typing import Optional

from fastapi import Depends, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import clock
from app.db import get_db
from app.deps import get_current_user_optional
from app.models import ApprovalStep, User


def _nav_context(request: Request) -> dict:
    return {
        "nav_user": getattr(request.state, "nav_user", None),
        "inbox_count": getattr(request.state, "inbox_count", None),
    }


templates = Jinja2Templates(
    directory=str(Path(__file__).resolve().parent / "templates"), context_processors=[_nav_context]
)
templates.env.filters["chicago"] = lambda dt: (
    clock.to_chicago(dt).strftime("%Y-%m-%d %H:%M:%S %Z") if dt else ""
)
templates.env.filters["money"] = lambda v: "${:,.2f}".format(v) if v is not None else ""
templates.env.filters["pct"] = lambda v: "{:.2f}%".format(v) if v is not None else ""


def _show(v) -> str:
    return "-" if v is None else (v if isinstance(v, str) else json.dumps(v, sort_keys=True))


def _changes(event) -> list:
    """Readable (field, before, after) triples for an audit event; a missing side renders as '-'."""
    before, after = event.before or {}, event.after or {}
    return [(k, _show(before.get(k)), _show(after.get(k))) for k in sorted(set(before) | set(after))]


templates.env.filters["changes"] = _changes


def pending_count(db: Session, user_id: str) -> int:
    return db.scalar(
        select(func.count()).select_from(ApprovalStep).where(
            ApprovalStep.assigned_to == user_id, ApprovalStep.status == "pending"
        )
    ) or 0


def load_nav(
    request: Request, user: Optional[User] = Depends(get_current_user_optional), db: Session = Depends(get_db)
) -> None:
    """Router dependency for pages: exposes the current user and their inbox count to base.html."""
    request.state.nav_user = user
    request.state.inbox_count = pending_count(db, user.id) if user is not None else None
