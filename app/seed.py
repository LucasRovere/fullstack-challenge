"""Load the read-only reporting export into our own DB (copy only, never written back).

Run manually with: python -m app.seed
"""
import csv
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import Base, SessionLocal, engine
from app.models import ContractPrice, Customer, Product, ReferenceDataMeta, User

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "reporting_db"


def _rows(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        yield from csv.DictReader(f)


def _date(v: str) -> Optional[date]:
    return date.fromisoformat(v) if v else None


def _empty(db: Session, model) -> bool:
    return db.scalar(select(func.count()).select_from(model)) == 0


def seed(db: Session, data_dir: Path = DEFAULT_DATA_DIR) -> Dict[str, int]:
    """Idempotent: each table is loaded only if it is empty. Returns rows inserted per table."""
    data_dir = Path(data_dir)
    inserted = {}

    if _empty(db, User):
        rows = list(_rows(data_dir / "approvers.csv"))
        db.add_all(
            User(
                id=r["approver_id"],
                name=r["name"],
                role=r["role"],
                region=r["region"],
                backup_approver_id=r["backup_approver_id"] or None,
                out_of_office_from=_date(r["out_of_office_from"]),
                out_of_office_to=_date(r["out_of_office_to"]),
            )
            for r in rows
        )
        inserted["users"] = len(rows)

    if _empty(db, Customer):
        rows = list(_rows(data_dir / "customers.csv"))
        db.add_all(
            Customer(id=r["customer_id"], name=r["name"], region=r["region"], pricing_tier=r["pricing_tier"])
            for r in rows
        )
        inserted["customers"] = len(rows)

    if _empty(db, Product):
        rows = list(_rows(data_dir / "products.csv"))
        db.add_all(
            Product(
                part_number=r["part_number"],
                description=r["description"],
                category=r["category"],
                unit=r["unit"],
                list_price=Decimal(r["list_price"]),
                status=r["status"],
                replaced_by=r["replaced_by"] or None,
                primary_warehouse=r["primary_warehouse"],
            )
            for r in rows
        )
        inserted["products"] = len(rows)
    db.flush()

    if _empty(db, ContractPrice):
        rows = list(_rows(data_dir / "contract_prices.csv"))
        db.add_all(
            ContractPrice(
                customer_id=r["customer_id"],
                part_number=r["part_number"],
                contract_price=Decimal(r["contract_price"]),
                valid_from=date.fromisoformat(r["valid_from"]),
                valid_to=date.fromisoformat(r["valid_to"]),
            )
            for r in rows
        )
        inserted["contract_prices"] = len(rows)

    if _empty(db, ReferenceDataMeta):
        meta = json.loads((data_dir / "export_metadata.json").read_text(encoding="utf-8"))
        raw = meta["exported_at"]
        exported = datetime.fromisoformat(raw)
        if exported.tzinfo is None:
            exported = exported.replace(tzinfo=timezone.utc)
        db.add(
            ReferenceDataMeta(
                id=1,
                source=meta.get("source", ""),
                exported_at_raw=raw,
                exported_at=exported.astimezone(timezone.utc).replace(tzinfo=None),
                loaded_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        inserted["reference_data_meta"] = 1

    db.commit()
    return inserted


def init_db() -> Dict[str, int]:
    Base.metadata.create_all(engine)
    # create_all skips indexes added to pre-existing tables
    for ix in ContractPrice.__table__.indexes:
        ix.create(engine, checkfirst=True)
    with SessionLocal() as db:
        return seed(db)


if __name__ == "__main__":
    print(init_db())
