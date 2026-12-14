from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.queue import SqliteQueue
from app.routers.drafts import get_queue
from app.seed import seed
from app.stock_client import set_stock_client
from tests.fakes import FixtureStockClient
from app.worker import Worker


@pytest.fixture()
def session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        seed(db)
    yield factory
    engine.dispose()


@pytest.fixture()
def db(session_factory):
    with session_factory() as s:
        yield s


@pytest.fixture()
def client(session_factory, queue):
    def override():
        with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = override
    app.dependency_overrides[get_queue] = lambda: queue  # shares the injected fake clock
    # No `with`: lifespan (real DB seeding) is intentionally not triggered.
    yield TestClient(app)
    app.dependency_overrides.clear()


class FakeClock:
    """Mutable naive-UTC time source; advance() instead of sleeping."""

    def __init__(self, start=None):
        self.t = start or datetime(2026, 10, 12, 14, 30, 0)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@pytest.fixture()
def fake_now():
    return FakeClock()


@pytest.fixture()
def queue(session_factory, fake_now):
    return SqliteQueue(session_factory, now=fake_now)


@pytest.fixture()
def worker(session_factory, queue):
    import app.handlers  # noqa: F401  (registers process_draft)

    return Worker(session_factory, queue)  # never .start(): no background thread in tests


@pytest.fixture(autouse=True)
def stock_client():
    """Every test gets a fixture-backed stock client: nothing ever touches the network."""
    fake = FixtureStockClient()
    set_stock_client(fake)
    yield fake
    set_stock_client(None)
