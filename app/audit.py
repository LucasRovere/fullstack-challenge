"""Audit helpers. Callers commit; events are written in the caller's transaction."""
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

from sqlalchemy.orm import Session

from app import clock
from app.models import AuditEvent

SYSTEM = "system"


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def diff(
    before: Optional[Dict[str, Any]], after: Optional[Dict[str, Any]]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Return (before, after) restricted to the keys whose values changed."""
    before = before or {}
    after = after or {}
    b: Dict[str, Any] = {}
    a: Dict[str, Any] = {}
    for key in set(before) | set(after):
        if before.get(key) != after.get(key):
            if key in before:
                b[key] = before[key]
            if key in after:
                a[key] = after[key]
    return b, a


def record(
    session: Session,
    actor_id: str,
    action: str,
    entity_type: str,
    entity_id: Any,
    before: Optional[Dict[str, Any]] = None,
    after: Optional[Dict[str, Any]] = None,
    quote_id: Optional[int] = None,
    context: Optional[Dict[str, Any]] = None,
) -> AuditEvent:
    ev = AuditEvent(
        occurred_at=clock.utcnow(),
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id),
        quote_id=quote_id,
        before=_jsonable(before) if before is not None else None,
        after=_jsonable(after) if after is not None else None,
        context=_jsonable(context) if context is not None else None,
    )
    session.add(ev)
    return ev
