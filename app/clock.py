"""Injectable clock. Business time comes from APP_NOW (fixed by default); stored datetimes are naive UTC."""
from datetime import date, datetime, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings

CHICAGO = ZoneInfo("America/Chicago")

_override: Optional[Callable[[], datetime]] = None


def set_clock(fn: Optional[Callable[[], datetime]]) -> None:
    """Override the clock (tests). Pass None to restore the configured clock."""
    global _override
    _override = fn


def now() -> datetime:
    """Timezone-aware current business time."""
    if _override is not None:
        return _override()
    raw = get_settings().app_now
    if raw:
        return datetime.fromisoformat(raw)
    return datetime.now(timezone.utc)


def utcnow() -> datetime:
    """Business time as naive UTC (storage format)."""
    return now().astimezone(timezone.utc).replace(tzinfo=None)


def today() -> date:
    """Business date in America/Chicago."""
    return now().astimezone(CHICAGO).date()


def wall_utcnow() -> datetime:
    """Real naive UTC time. Used for job scheduling so retries/backoff progress even with a frozen APP_NOW."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(dt: datetime) -> datetime:
    """Normalise an aware datetime to naive UTC (naive input is assumed to be UTC already)."""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def to_chicago(dt: Optional[datetime]) -> Optional[datetime]:
    """Naive UTC (storage) -> aware America/Chicago (display)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(CHICAGO)
