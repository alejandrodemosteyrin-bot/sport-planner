"""Shared fixtures. Database tests run against a real PostgreSQL (see README: Tests).

Each test runs inside a transaction that is rolled back, so tests never see each other's
data and code under test is free to call `commit()`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("WHATSAPP_MODE", "log")
os.environ.setdefault("ADMIN_SECURE_COOKIES", "false")

from admtaller import db  # noqa: E402
from admtaller.config import get_settings  # noqa: E402
from admtaller.models import Base, Garage, Job, Mechanic, Part, Vehicle  # noqa: E402

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/admtaller_test"
)

# A fixed "now" for deterministic tests: Monday 2027-02-08 10:00 in Madrid (09:00 UTC).
NOW = datetime(2027, 2, 8, 9, 0, tzinfo=UTC)
TODAY = date(2027, 2, 8)


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    engine = create_engine(TEST_DATABASE_URL)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    connection = engine.connect()
    outer = connection.begin()
    factory = sessionmaker(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    previous = (db._engine, db._factory)
    db._engine, db._factory = engine, factory
    session = factory()
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()
        db._engine, db._factory = previous


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- factories ----------------------------------------------------------------------------


def make_garage(session: Session, **kw: Any) -> Garage:
    number = kw.pop("number", None) or f"+3460000{session.query(Garage).count():04d}"
    mechanic_name = kw.pop("mechanic_name", "Paco")
    defaults: dict[str, Any] = {
        "name": "Taller Paco",
        "region": "AN",
        "work_start": time(8, 0),
        "work_end": time(18, 0),
        "lunch_start": time(13, 0),
        "lunch_end": time(15, 0),
        "morning_send_time": time(7, 30),
        "plan_price_eur": Decimal("96.00"),
        "created_at": NOW,
    }
    defaults.update(kw)
    garage = Garage(**defaults)
    garage.mechanics.append(Mechanic(name=mechanic_name, whatsapp_number=number))
    session.add(garage)
    session.flush()
    return garage


def make_job(
    session: Session,
    garage: Garage,
    nickname: str,
    *,
    parts: list[dict[str, Any]] | None = None,
    make: str | None = None,
    model: str | None = None,
    color: str | None = None,
    plate: str | None = None,
    **kw: Any,
) -> Job:
    vehicle = Vehicle(
        garage_id=garage.id, nickname=nickname, make=make, model=model, color=color, plate=plate
    )
    kw.setdefault("created_at", NOW)
    kw.setdefault("updated_at", NOW)
    job = Job(garage_id=garage.id, vehicle=vehicle, **kw)
    for spec in parts or []:
        job.parts.append(Part(garage_id=garage.id, **spec))
    session.add_all([vehicle, job])
    session.flush()
    return job
