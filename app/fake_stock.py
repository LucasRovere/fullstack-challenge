"""Fixture-backed stock client (data/stock_fixture.json). Used by tests and by `python -m app.demo --fake-stock`."""
import json
from datetime import datetime
from typing import Dict, Iterable

from app.config import ROOT
from app.stock_client import NOT_FOUND, OK, UNAVAILABLE, StockClient, StockResult

FIXTURE = json.loads((ROOT / "data" / "stock_fixture.json").read_text())  # read only


class FixtureStockClient(StockClient):
    """Parts missing from the fixture are `not_found`; parts in `unavailable` simulate an exhausted retry."""

    def __init__(self, fixture=None, unavailable=()):
        self.fixture = FIXTURE if fixture is None else fixture
        self.unavailable = set(unavailable)
        self.calls = []

    def get_stock(self, part_numbers: Iterable[str]) -> Dict[str, StockResult]:
        parts = list(part_numbers)
        self.calls.append(parts)
        out = {}
        for p in parts:
            if p in self.unavailable:
                out[p] = StockResult(p, UNAVAILABLE)
            elif p in self.fixture:
                item = self.fixture[p]
                out[p] = StockResult(p, OK, dict(item["warehouses"]), datetime.fromisoformat(item["as_of"]))
            else:
                out[p] = StockResult(p, NOT_FOUND)
        return out
