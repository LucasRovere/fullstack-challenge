"""Client for the Ridgeline stock API (batch endpoint, retries, injectable sleep)."""
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, Iterable, List, Optional

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)

OK = "ok"
NOT_FOUND = "not_found"
UNAVAILABLE = "unavailable"

MAX_BATCH = 50
MAX_ATTEMPTS = 3
DEFAULT_RETRY_AFTER = 1.0
MAX_RETRY_AFTER = 10.0


@dataclass(frozen=True)
class StockResult:
    part_number: str
    status: str  # ok | not_found | unavailable
    warehouses: Optional[Dict[str, int]] = None
    as_of: Optional[datetime] = None  # timezone-aware, as reported by the API


class StockClient:
    """Interface: look up many parts, one StockResult per requested part (never raises)."""

    def get_stock(self, part_numbers: Iterable[str]) -> Dict[str, StockResult]:  # pragma: no cover
        raise NotImplementedError


class _Unavailable(Exception):
    def __init__(self, wait: float) -> None:
        self.wait = wait


class HttpStockClient(StockClient):
    def __init__(
        self,
        base_url: Optional[str] = None,
        client: Optional[httpx.Client] = None,
        sleep: Callable[[float], None] = time.sleep,
        attempts: int = MAX_ATTEMPTS,
        chunk_size: int = MAX_BATCH,
        timeout: float = 10.0,
    ) -> None:
        self._base = (base_url or get_settings().stock_api_url).rstrip("/")
        self._client = client
        self._sleep = sleep
        self._attempts = attempts
        self._chunk = min(chunk_size, MAX_BATCH)
        self._timeout = timeout

    def get_stock(self, part_numbers: Iterable[str]) -> Dict[str, StockResult]:
        parts = list(dict.fromkeys(part_numbers))  # de-dupe, keep order
        out: Dict[str, StockResult] = {}
        if not parts:
            return out
        client = self._client or httpx.Client(timeout=self._timeout)
        try:
            for i in range(0, len(parts), self._chunk):
                out.update(self._fetch_chunk(client, parts[i : i + self._chunk]))
        finally:
            if self._client is None:
                client.close()
        return out

    def _fetch_chunk(self, client: httpx.Client, chunk: List[str]) -> Dict[str, StockResult]:
        for attempt in range(1, self._attempts + 1):
            try:
                return self._parse(chunk, self._request(client, chunk))
            except _Unavailable as exc:
                log.warning("stock API unavailable (attempt %d/%d)", attempt, self._attempts)
                if attempt < self._attempts:
                    self._sleep(exc.wait)
        return {p: StockResult(p, UNAVAILABLE) for p in chunk}

    def _request(self, client: httpx.Client, chunk: List[str]) -> dict:
        try:
            r = client.get(self._base + "/v1/stock", params={"part_numbers": ",".join(chunk)})
        except httpx.TransportError:
            raise _Unavailable(DEFAULT_RETRY_AFTER)
        if r.status_code == 200:
            try:
                return r.json()
            except ValueError:
                raise _Unavailable(DEFAULT_RETRY_AFTER)
        wait = DEFAULT_RETRY_AFTER
        if r.status_code == 503:
            try:
                wait = float(r.json().get("retry_after_seconds", wait))
            except (ValueError, TypeError, AttributeError):
                pass
        raise _Unavailable(max(0.0, min(wait, MAX_RETRY_AFTER)))

    @staticmethod
    def _parse(chunk: List[str], body: dict) -> Dict[str, StockResult]:
        out: Dict[str, StockResult] = {}
        for item in body.get("items", []):
            pn = item["part_number"]
            out[pn] = StockResult(
                pn, OK, {k: int(v) for k, v in item["warehouses"].items()}, datetime.fromisoformat(item["as_of"])
            )
        for pn in chunk:  # explicit not_found list, and anything the API silently omitted
            if pn not in out:
                out[pn] = StockResult(pn, NOT_FOUND)
        return out


_override: Optional[StockClient] = None


def set_stock_client(client: Optional[StockClient]) -> None:
    """Inject a client (tests). Pass None to restore the HTTP client."""
    global _override
    _override = client


def get_stock_client() -> StockClient:
    return _override if _override is not None else HttpStockClient()
