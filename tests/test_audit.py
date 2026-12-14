from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.exc import DatabaseError

from app import audit, clock
from app.models import AuditEvent


def test_record_and_diff(db):
    clock.set_clock(lambda: datetime.fromisoformat("2026-10-12T09:30:00-05:00"))
    try:
        b, a = audit.diff({"qty": 1, "same": "x"}, {"qty": 2, "same": "x", "new": Decimal("1.5")})
        assert b == {"qty": 1} and a == {"qty": 2, "new": Decimal("1.5")}
        audit.record(db, "S01", "line.edited", "quote_line", 7, before=b, after=a, quote_id=3, context={"k": 1})
        db.commit()
    finally:
        clock.set_clock(None)
    ev = db.query(AuditEvent).one()
    assert ev.occurred_at == datetime(2026, 10, 12, 14, 30)  # naive UTC
    assert ev.actor_id == "S01" and ev.entity_id == "7" and ev.quote_id == 3
    assert ev.before == {"qty": 1} and ev.after == {"qty": 2, "new": "1.5"}


def test_audit_events_immutable(db):
    audit.record(db, "system", "x", "draft", "D1")
    db.commit()
    with pytest.raises(DatabaseError, match="append-only"):
        db.execute(update(AuditEvent).values(action="tampered"))
    db.rollback()
    with pytest.raises(DatabaseError, match="append-only"):
        db.execute(delete(AuditEvent))
    db.rollback()
    assert db.query(AuditEvent).one().action == "x"


def test_contract_prices_composite_index(db):
    rows = db.execute(text("PRAGMA index_list('contract_prices')")).all()
    assert "ix_contract_prices_customer_part" in {r[1] for r in rows}
