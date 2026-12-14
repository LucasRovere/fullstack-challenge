"""End-to-end demo: seed, import the sample drafts, drain the queue, print a summary per draft.

    python -m app.demo [--db PATH] [--force] [--fake-stock]

By default it runs against a throw-away temp database (deleted on exit), so the app's quotes.db is never touched.
`--db PATH` (or env DEMO_DB) keeps the database at PATH; an existing file there is refused unless `--force`.
Stock comes from STOCK_API_URL (run `MOCK_FAILURE_RATE=0 python data/mock_stock_api.py`), or from
data/stock_fixture.json with `--fake-stock` (no server needed).
"""
import argparse
import os
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.db import Base
from app.intake import import_sample
from app.models import ApprovalStep, Draft, Quote, QuoteFlag, QuoteLine
from app.queue import SqliteQueue
from app.seed import seed
from app.stock_client import set_stock_client
from app.worker import build_worker


def summarize(db: Session) -> List[Dict[str, str]]:
    """One row per draft: status, totals, effective discount, open flags and the current assignee."""
    quotes = {q.draft_id: q for q in db.scalars(select(Quote))}
    rows = []
    for d in db.scalars(select(Draft).order_by(Draft.id)):
        q = quotes.get(d.id)
        row = {"draft": d.id, "status": d.status, "list": "", "net": "", "eff": "", "flags": "", "assignee": ""}
        if q is None:
            if d.duplicate_of:
                row["flags"] = "duplicate of %s" % d.duplicate_of
            rows.append(row)
            continue
        lines = {l.id: l.line_no for l in db.scalars(select(QuoteLine).where(QuoteLine.quote_id == q.id))}
        flags = db.scalars(select(QuoteFlag).where(QuoteFlag.quote_id == q.id, QuoteFlag.status == "open").order_by(QuoteFlag.id))
        step = db.scalars(
            select(ApprovalStep).where(ApprovalStep.quote_id == q.id, ApprovalStep.status == "pending")
        ).first()
        row.update(
            status=q.status, list="{:,.2f}".format(q.list_total), net="{:,.2f}".format(q.net_total),
            eff="{:.4f}%".format(q.effective_discount_pct),
            flags=", ".join(
                "%s%s" % (f.code, "" if f.line_id is None else "@L%d" % lines[f.line_id]) for f in flags
            ) or "-",
            assignee=("%s (%s)" % (step.assigned_to, step.step_type)) if step else "-",
        )
        rows.append(row)
    return rows


def format_table(rows: List[Dict[str, str]]) -> str:
    cols = [("draft", "Draft"), ("status", "Status"), ("list", "List total"), ("net", "Net total"),
            ("eff", "Eff. disc."), ("flags", "Open flags"), ("assignee", "Current assignee")]
    width = {k: max(len(h), *(len(r[k]) for r in rows)) for k, h in cols}
    line = lambda vals: "  ".join(v.ljust(width[k]) for (k, _), v in zip(cols, vals)).rstrip()  # noqa: E731
    out = [line([h for _, h in cols]), "  ".join("-" * width[k] for k, _ in cols)]
    out += [line([r[k] for k, _ in cols]) for r in rows]
    return "\n".join(out)


def run_demo(db_path: Path, fake_stock: bool = False) -> List[Dict[str, str]]:
    """Seed `db_path` (a new SQLite file), import the sample, drain the queue and return the summary rows.

    Uses its own engine, so the app's global DATABASE_URL is irrelevant. Stock client: fake or STOCK_API_URL.
    """
    engine = create_engine("sqlite:///%s" % db_path, connect_args={"check_same_thread": False})
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(engine)
    try:
        if fake_stock:
            from app.fake_stock import FixtureStockClient

            set_stock_client(FixtureStockClient())
        with factory() as db:
            seed(db)
            import_sample(db, SqliteQueue(factory))
        build_worker(factory).drain()
        with factory() as db:
            return summarize(db)
    finally:
        if fake_stock:
            set_stock_client(None)
        engine.dispose()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.demo", description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default=os.environ.get("DEMO_DB"), help="keep the demo database at this path")
    parser.add_argument("--force", action="store_true", help="with --db: overwrite an existing file")
    parser.add_argument("--fake-stock", action="store_true", help="use data/stock_fixture.json instead of STOCK_API_URL")
    args = parser.parse_args(argv)

    if args.db:
        path = Path(args.db).resolve()
        if path.exists():
            if not args.force:
                parser.error("%s already exists (use --force to overwrite it)" % path)
            path.unlink()
        rows = run_demo(path, args.fake_stock)
        print("database: %s" % path)
    else:
        with tempfile.TemporaryDirectory(prefix="quotes-demo-") as tmp:
            rows = run_demo(Path(tmp) / "demo.db", args.fake_stock)
    print(format_table(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
