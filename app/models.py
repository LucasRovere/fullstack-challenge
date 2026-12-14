from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DDL, JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, event
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class User(Base):
    """Approver / quote specialist (from approvers.csv)."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    role: Mapped[str] = mapped_column(String)
    region: Mapped[str] = mapped_column(String)
    backup_approver_id: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id"), nullable=True)
    out_of_office_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    out_of_office_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    region: Mapped[str] = mapped_column(String)
    pricing_tier: Mapped[str] = mapped_column(String)


class Product(Base):
    __tablename__ = "products"

    part_number: Mapped[str] = mapped_column(String, primary_key=True)
    description: Mapped[str] = mapped_column(String)
    category: Mapped[str] = mapped_column(String)
    unit: Mapped[str] = mapped_column(String)
    list_price: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    status: Mapped[str] = mapped_column(String)
    replaced_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    primary_warehouse: Mapped[str] = mapped_column(String)


class ContractPrice(Base):
    __tablename__ = "contract_prices"
    __table_args__ = (Index("ix_contract_prices_customer_part", "customer_id", "part_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    part_number: Mapped[str] = mapped_column(ForeignKey("products.part_number"), index=True)
    contract_price: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date] = mapped_column(Date)


class ReferenceDataMeta(Base):
    """Single-row record of the source export (export_metadata.json)."""

    __tablename__ = "reference_data_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String)
    exported_at_raw: Mapped[str] = mapped_column(String)  # original ISO string with offset
    exported_at: Mapped[datetime] = mapped_column(DateTime)  # naive, UTC
    loaded_at: Mapped[datetime] = mapped_column(DateTime)  # naive, UTC


class Job(Base):
    """Queue row (SqliteQueue)."""

    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_queue_status_available", "queue", "status", "available_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    queue: Mapped[str] = mapped_column(String, default="default")
    job_type: Mapped[str] = mapped_column(String)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String, default="queued")  # queued|processing|done|failed|dead
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    available_at: Mapped[datetime] = mapped_column(DateTime)
    locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    locked_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class Draft(Base):
    """Incoming draft quote as received (before any quote exists)."""

    __tablename__ = "drafts"
    __table_args__ = (Index("ix_drafts_rfq_lines_hash", "rfq_id", "lines_hash"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)  # draft_id
    rfq_id: Mapped[str] = mapped_column(String, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    prepared_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    proposed_discount_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    created_at: Mapped[datetime] = mapped_column(DateTime)  # from the draft (naive UTC)
    received_at: Mapped[datetime] = mapped_column(DateTime)  # when we got it (naive UTC)
    lines_hash: Mapped[str] = mapped_column(String)
    raw_json: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String, default="received")  # received|processed|duplicate|failed
    duplicate_of: Mapped[Optional[str]] = mapped_column(ForeignKey("drafts.id"), nullable=True)


class Quote(Base):
    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("drafts.id"), unique=True)
    rfq_id: Mapped[str] = mapped_column(String, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"))
    prepared_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    # processing|pending_review|pending_approval|pending_signoff|approved|rejected
    status: Mapped[str] = mapped_column(String, default="processing")
    proposed_discount_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    list_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))
    net_total: Mapped[Decimal] = mapped_column(Numeric(14, 2), default=Decimal("0"))
    effective_discount_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4), default=Decimal("0"))
    approval_level: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # specialist|regional_manager|vp_sales
    rules_version: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    reference_exported_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)  # optimistic lock
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class QuoteLine(Base):
    __tablename__ = "quote_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id"), index=True)
    line_no: Mapped[int] = mapped_column(Integer)
    part_number: Mapped[str] = mapped_column(String)  # no FK: unknown parts are flagged, not rejected
    description: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer)
    unit: Mapped[str] = mapped_column(String)
    extraction_confidence: Mapped[Optional[float]] = mapped_column(Numeric(4, 3, asdecimal=False), nullable=True)
    list_price: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    contract_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4), nullable=True)
    price_source: Mapped[str] = mapped_column(String, default="list")  # contract|list|manual
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    discount_pct: Mapped[Decimal] = mapped_column(Numeric(7, 4))
    net_unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    line_list_total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    line_net_total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    stock_by_warehouse: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    stock_as_of: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # naive UTC
    stock_status: Mapped[str] = mapped_column(String, default="unavailable")  # in_stock|out_of_stock|not_found|unavailable
    removed: Mapped[bool] = mapped_column(Boolean, default=False)


class QuoteFlag(Base):
    __tablename__ = "quote_flags"
    __table_args__ = (Index("ix_quote_flags_quote_status", "quote_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id"))
    line_id: Mapped[Optional[int]] = mapped_column(ForeignKey("quote_lines.id"), nullable=True)
    code: Mapped[str] = mapped_column(String)
    detail: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String, default="open")  # open|resolved
    resolution: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    resolved_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class AuditEvent(Base):
    """Append-only audit log; UPDATE/DELETE are blocked by SQLite triggers."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime)
    actor_id: Mapped[str] = mapped_column(String)  # user id or "system"; no FK
    action: Mapped[str] = mapped_column(String, index=True)
    entity_type: Mapped[str] = mapped_column(String)
    entity_id: Mapped[str] = mapped_column(String)
    quote_id: Mapped[Optional[int]] = mapped_column(Integer, index=True, nullable=True)
    before: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    after: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    context: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)


for _op in ("UPDATE", "DELETE"):
    event.listen(
        AuditEvent.__table__,
        "after_create",
        DDL(
            "CREATE TRIGGER IF NOT EXISTS audit_events_no_%s BEFORE %s ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END" % (_op.lower(), _op)
        ).execute_if(dialect="sqlite"),
    )


class ApprovalStep(Base):
    __tablename__ = "approval_steps"
    __table_args__ = (Index("ix_approval_steps_quote_status", "quote_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id"))
    sequence: Mapped[int] = mapped_column(Integer)  # 0 review, 1 manager, 2 sign-off
    step_type: Mapped[str] = mapped_column(String)  # specialist_review|manager_approval|specialist_signoff
    required_role: Mapped[str] = mapped_column(String)
    assigned_to: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id"), nullable=True)
    original_assignee: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id"), nullable=True)
    routing_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String, default="waiting")  # waiting|pending|approved|rejected|superseded
    decided_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
