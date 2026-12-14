"""CLI: python -m app.cli load-sample [--drain] | drain"""
import argparse
from typing import Optional, Sequence

from app.db import SessionLocal
from app.intake import import_sample
from app.queue import SqliteQueue
from app.seed import init_db
from app.worker import build_worker


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    load = sub.add_parser("load-sample", help="import data/draft_quotes.json and enqueue processing")
    load.add_argument("--drain", action="store_true", help="also process the queue now")
    sub.add_parser("drain", help="process all available jobs")
    args = parser.parse_args(argv)

    init_db()
    if args.cmd == "load-sample":
        with SessionLocal() as db:
            imported, skipped = import_sample(db, SqliteQueue(SessionLocal))
        print("imported %d, skipped %d (already present)" % (len(imported), len(skipped)))
    if args.cmd == "drain" or getattr(args, "drain", False):
        print("processed %d job(s)" % build_worker().drain())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
