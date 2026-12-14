import csv
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import func, select

from app.models import ContractPrice, Customer, Product, ReferenceDataMeta, User
from app.seed import DEFAULT_DATA_DIR, seed


def csv_count(name):
    with open(DEFAULT_DATA_DIR / name, newline="", encoding="utf-8") as f:
        return sum(1 for _ in csv.DictReader(f))


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_counts_match_csvs(db):
    assert count(db, User) == 8 == csv_count("approvers.csv")
    assert count(db, Customer) == 10 == csv_count("customers.csv")
    assert count(db, Product) == 200 == csv_count("products.csv")
    assert count(db, ContractPrice) == 128 == csv_count("contract_prices.csv")
    assert count(db, ReferenceDataMeta) == 1


def test_seed_is_idempotent(db):
    assert seed(db) == {}
    assert count(db, User) == 8
    assert count(db, ContractPrice) == 128


def test_types(db):
    tom = db.get(User, "U02")
    assert tom.out_of_office_from == date(2026, 10, 12)
    assert tom.out_of_office_to == date(2026, 10, 16)
    assert tom.backup_approver_id == "U04"
    assert db.get(User, "U05").backup_approver_id is None
    p = db.get(Product, "RL183810")
    assert p.list_price == Decimal("6.10")
    assert p.replaced_by is None
    cp = db.scalars(select(ContractPrice)).first()
    assert isinstance(cp.contract_price, Decimal) and isinstance(cp.valid_from, date)


def test_export_metadata(db):
    meta = db.get(ReferenceDataMeta, 1)
    assert meta.exported_at_raw == "2026-10-11T02:00:00-05:00"
    assert meta.exported_at == datetime(2026, 10, 11, 7, 0)  # UTC
