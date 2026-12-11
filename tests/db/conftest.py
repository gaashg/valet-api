# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Fixtures for tests that need a real PostgreSQL.

Where the database comes from:
- ``TEST_DATABASE_URL`` if set (CI uses a postgres service). Its database name must
  contain "test", because these tests drop and recreate every table.
- Otherwise a throwaway server from the portable binaries (devtools/portable_pg.py),
  in a temp folder, on a free port, for this test run only.
- Otherwise the tests are skipped.
"""

import os
import shutil
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.auth.access import get_token_verifier
from app.config import normalize_database_url
from app.db.session import create_db_engine, get_session
from app.main import create_app
from app.models import Base, Building, Profile, RateHit, Role, Spot
from app.models.enums import MemberRole, MemberStatus
from app.privacy import PRIVACY_VERSION
from app.security.runtime import get_email_hasher
from app.timeslots import get_now
from devtools.portable_pg import PortableServer, find_bin_dir, free_port
from tests.auth_helpers import fake_verifier
from tests.fake_channels import FakeChannels

API_ROOT = Path(__file__).resolve().parents[2]
DAY = datetime(2026, 12, 10, tzinfo=UTC)


def slot(start_hour: float, end_hour: float) -> Range[datetime]:
    """A half-open period on a fixed test day, in hours from midnight UTC."""
    return Range(DAY + timedelta(hours=start_hour), DAY + timedelta(hours=end_hour))


def alembic_config(connection: sa.Connection) -> Config:
    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    config.attributes["connection"] = connection
    return config


def migrate(engine: sa.Engine, revision: str = "head", *, down: bool = False) -> None:
    with engine.begin() as connection:
        config = alembic_config(connection)
        if down:
            command.downgrade(config, revision)
        else:
            command.upgrade(config, revision)


@pytest.fixture(scope="session")
def pg_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    configured = os.environ.get("TEST_DATABASE_URL")
    if configured:
        url = normalize_database_url(configured)
        if "test" not in (make_url(url).database or ""):
            pytest.fail("TEST_DATABASE_URL must name a database containing 'test'")
        yield url
        return

    bin_dir = find_bin_dir()
    if bin_dir is None:
        pytest.skip("no PostgreSQL: set TEST_DATABASE_URL or add portable binaries")

    data_dir = tmp_path_factory.mktemp("pg") / "data"
    server = PortableServer(bin_dir, data_dir, free_port(), fast_and_unsafe=True)
    server.init()
    server.start()
    try:
        server.create_database("parking_test")
        yield server.url("parking_test")
    finally:
        server.stop()
        shutil.rmtree(data_dir, ignore_errors=True)


def as_role(url: str, role: str) -> str:
    """The same database, with the session's role set at connect, as one of migration
    0018's roles (design review DR-5). The test server's user may take any role."""
    with_role = make_url(url).update_query_dict({"options": f"-c role={role}"})
    return with_role.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def owner_engine(pg_url: str) -> Iterator[sa.Engine]:
    """The tables' owner: migrations, the cleanup after each test, schema changes, and the
    commands the owner runs by hand with the owner's connection (key rotation)."""
    engine = create_db_engine(pg_url, pool_size=2, max_overflow=8)
    migrate(engine)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def engine(pg_url: str, owner_engine: sa.Engine) -> Iterator[sa.Engine]:
    """The server's role, app_rw, as in production: every DB test runs with its grants, so
    a missing one fails here and not in the pilot (design review DR-5)."""
    # The race tests hold up to 30 connections at once.
    engine = create_db_engine(as_role(pg_url, "app_rw"), pool_size=5, max_overflow=40)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def retention_engine(pg_url: str, owner_engine: sa.Engine) -> Iterator[sa.Engine]:
    """The audit-log purge's role, app_retention (RETENTION_DATABASE_URL in production)."""
    engine = create_db_engine(as_role(pg_url, "app_retention"), pool_size=1, max_overflow=2)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def retention_role(retention_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.db.session.get_retention_engine", lambda: retention_engine)


@pytest.fixture
def db(engine: sa.Engine, owner_engine: sa.Engine) -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as session:
        yield session
    tables = ", ".join(Base.metadata.tables)
    with owner_engine.begin() as connection:
        connection.execute(sa.text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


# When fixtures assign residents to spots: long before any test's clock, so a resident
# sees every booking of their spot in the tests' windows (CR-23).
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
def building(db: Session) -> Building:
    building = Building(name="Test building", join_code=uuid.uuid4().hex[:8])
    db.add(building)
    db.commit()
    return building


@pytest.fixture
def spots(db: Session, building: Building) -> list[Spot]:
    spots = [Spot(building_id=building.id, number=str(n), floor="-1") for n in (7, 12, 15)]
    db.add_all(spots)
    db.commit()
    return spots


def emails_counted(
    db: Session, count: int, at: datetime, bucket: str = "mail:global", value: str = "all"
) -> None:
    """Count emails against the day's budget (app/services/mail_budget.py) at once."""
    key = get_email_hasher().rate_key(value)
    db.add_all(RateHit(bucket=bucket, key=key, at=at) for _ in range(count))
    db.commit()


def make_profile(db: Session, email: str, name: str = "דנה כהן") -> Profile:
    """A person who agreed to the current privacy policy (open issue 29)."""
    profile = Profile(
        user_id=uuid.uuid4(),
        full_name=name,
        phone="+972541234567",
        email=email,
        email_hash=get_email_hasher().hash(email),
        privacy_version=PRIVACY_VERSION,
    )
    db.add(profile)
    db.commit()
    return profile


@pytest.fixture
def resident(db: Session) -> Profile:
    return make_profile(db, "dana@example.org")


def make_member(
    db: Session,
    building: Building,
    profile: Profile,
    status: MemberStatus = MemberStatus.ACTIVE,
    role: MemberRole = MemberRole.RESIDENT,
) -> Role:
    member = Role(user_id=profile.user_id, building_id=building.id, role=role, status=status)
    db.add(member)
    db.commit()
    return member


@pytest.fixture
def app(engine: sa.Engine, db: Session) -> FastAPI:
    """The real app on the test database, with test token keys.

    Depends on ``db`` so that every table is emptied after the test.
    """
    app = create_app()

    def test_session() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_session] = test_session
    app.dependency_overrides[get_token_verifier] = fake_verifier
    return app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


class Clock:
    """The app's "now", moved by hand. Starts on the test day at 06:00 UTC (08:00 local)."""

    def __init__(self, now: datetime) -> None:
        self.now = now


@pytest.fixture
def clock(app: FastAPI) -> Clock:
    clock = Clock(DAY + timedelta(hours=6))
    app.dependency_overrides[get_now] = lambda: clock.now
    return clock


@pytest.fixture(autouse=True)
def channels(monkeypatch: pytest.MonkeyPatch) -> FakeChannels:
    """Notifications go to fakes in every database test, never out."""
    fakes = FakeChannels()
    monkeypatch.setattr("app.notify.channels.get_channels", lambda: fakes.channels)
    return fakes
