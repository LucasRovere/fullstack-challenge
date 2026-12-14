"""Settings read from environment variables (evaluated on each call so tests can override)."""
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_APP_NOW = "2026-10-12T09:30:00-05:00"


def _bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    database_url: str
    app_now: str  # ISO datetime with offset; empty string = real time
    stock_api_url: str
    worker_enabled: bool
    worker_poll_seconds: float


def get_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "sqlite:///" + str(ROOT / "quotes.db")),
        app_now=os.environ.get("APP_NOW", DEFAULT_APP_NOW),
        stock_api_url=os.environ.get("STOCK_API_URL", "http://localhost:8080"),
        worker_enabled=_bool(os.environ.get("WORKER_ENABLED", "true")),
        worker_poll_seconds=float(os.environ.get("WORKER_POLL_SECONDS", "1.0")),
    )
