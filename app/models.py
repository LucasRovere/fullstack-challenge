from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import Date, DateTime, ForeignKey, Integer, Numeric, String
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
