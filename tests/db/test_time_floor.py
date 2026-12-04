# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The time floor: login and the email routes take as long whether the account exists or
not (app/timefloor.py, design 6.4)."""

import asyncio
import logging
import time
from collections.abc import Callable

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import timefloor
from app.auth.gotrue import get_gotrue
from app.config import get_settings
from app.services import attempts
from tests.db.conftest import Clock, make_profile
from tests.fake_gotrue import FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

EMAIL = "dana.cohen@example.org"
UNKNOWN = "nobody@example.org"
PASSWORD = "correct horse battery"
FLOOR = 0.8
SLOW = 0.2  # Supabase, the email hook and Gmail, for a known email


@pytest.fixture
def gotrue(app: FastAPI, db: Session, monkeypatch: pytest.MonkeyPatch) -> FakeGoTrue:
    from app.services.accounts import alias_of

    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    profile = make_profile(db, EMAIL)
    fake.users[str(profile.user_id)] = FakeUser(
        str(profile.user_id), alias_of(profile), PASSWORD, confirmed=True
    )
    for name in ("_otp", "_recover", "_resend", "_token", "_verify"):
        real = getattr(fake, name)

        def slow(*args: object, real: Callable = real) -> httpx.Response:
            time.sleep(SLOW)
            return real(*args)

        monkeypatch.setattr(fake, name, slow)
    return fake


@pytest.fixture(autouse=True)
def floors(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_email_floor_seconds", FLOOR)
    monkeypatch.setattr(settings, "auth_login_floor_seconds", FLOOR)
    monkeypatch.setattr(timefloor, "JITTER_MS", 0)  # so the times can be compared


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """How long the middleware waited before each answer. More than 0 means the answer
    came exactly at its floor: the slow path fitted inside it, and didn't show."""
    seen: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        seen.append(seconds)
        await real_sleep(seconds)

    monkeypatch.setattr(timefloor, "_sleep", sleep)
    return seen


def timed(call: Callable[[], httpx.Response]) -> tuple[int, float]:
    started = time.monotonic()
    response = call()
    return response.status_code, time.monotonic() - started


ROUTES = {
    "magic link": ("/api/auth/magic-link", {}),
    "recover": ("/api/auth/recover", {}),
    "resend": ("/api/auth/resend", {}),
    "signup": ("/api/auth/signup", {"password": PASSWORD}),
}


@pytest.mark.parametrize("route", ROUTES)
def test_an_email_route_takes_as_long_for_an_unknown_email(
    client: TestClient, gotrue: FakeGoTrue, waits: list[float], route: str
) -> None:
    path, extra = ROUTES[route]
    known = timed(lambda: client.post(path, json={"email": EMAIL, **extra}))
    unknown = timed(lambda: client.post(path, json={"email": UNKNOWN, **extra}))
    assert known[0] == unknown[0] == 202
    assert known[1] >= FLOOR and unknown[1] >= FLOOR
    assert len(waits) == 2 and min(waits) > 0


@pytest.mark.parametrize("email", [EMAIL, UNKNOWN])
def test_a_wrong_login_takes_as_long_for_an_unknown_email(
    client: TestClient, gotrue: FakeGoTrue, waits: list[float], email: str
) -> None:
    status, took = timed(
        lambda: client.post("/api/auth/login", json={"email": email, "password": "wrong guess!"})
    )
    assert status == 401
    assert took >= FLOOR
    assert len(waits) == 1 and waits[0] > 0


def test_an_answer_past_its_floor_is_logged_without_details(
    client: TestClient, gotrue: FakeGoTrue, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    monkeypatch.setattr(get_settings(), "auth_email_floor_seconds", SLOW / 4)
    with caplog.at_level(logging.WARNING, logger="app.timefloor"):
        assert client.post("/api/auth/magic-link", json={"email": EMAIL}).status_code == 202
    assert "time floor passed: /api/auth/magic-link" in caplog.text
    assert "example.org" not in caplog.text


def test_a_failure_after_the_floor_started_is_padded_too(
    client: TestClient, gotrue: FakeGoTrue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> httpx.Response:
        raise RuntimeError("Supabase answered something unexpected")

    monkeypatch.setattr(gotrue, "_token", broken)
    login = {"email": EMAIL, "password": "wrong guess!"}
    status, took = timed(lambda: client.post("/api/auth/login", json=login))
    assert (status, took >= FLOOR) == (500, True)


def test_early_rejections_are_not_padded(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    status, took = timed(lambda: client.post("/api/auth/magic-link", json={"email": "not-email"}))
    assert (status, took < FLOOR) == (422, True)

    for _ in range(attempts.MAIL_EMAIL.limit):
        attempts.take(db, [(attempts.MAIL_EMAIL, attempts.email_key(EMAIL))], clock.now)
    status, took = timed(lambda: client.post("/api/auth/magic-link", json={"email": EMAIL}))
    assert (status, took < FLOOR) == (429, True)

    for _ in range(attempts.LOGIN_EMAIL.limit):
        attempts.take(db, [(attempts.LOGIN_EMAIL, attempts.email_key(EMAIL))], clock.now)
    login = {"email": EMAIL, "password": PASSWORD}
    status, took = timed(lambda: client.post("/api/auth/login", json=login))
    assert (status, took < FLOOR) == (429, True)


def test_no_database_transaction_is_held_while_waiting(
    client: TestClient, db: Session, engine: sa.Engine, gotrue: FakeGoTrue, monkeypatch
) -> None:
    """The wait must not pin a pooled connection (Supabase's pooler) for seconds."""
    db.commit()
    held: list[int] = []

    async def checking_sleep(_seconds: float) -> None:
        with engine.connect() as connection:
            held.append(
                connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND state LIKE 'idle in transaction%' AND pid <> pg_backend_pid()"
                    )
                )
            )

    monkeypatch.setattr(timefloor, "_sleep", checking_sleep)
    code = {"type": "email", "email": EMAIL, "code": "000000"}
    calls = [
        ("/api/auth/magic-link", {"email": EMAIL}),
        ("/api/auth/magic-link", {"email": UNKNOWN}),
        ("/api/auth/signup", {"email": "newcomer@example.org", "password": PASSWORD}),
        ("/api/auth/login", {"email": EMAIL, "password": "wrong guess!"}),
        ("/api/auth/login", {"email": UNKNOWN, "password": PASSWORD}),
        ("/api/auth/login", {"email": EMAIL, "password": PASSWORD}),
        ("/api/auth/verify", code),
    ]
    statuses = [client.post(path, json=body).status_code for path, body in calls]
    assert statuses == [202, 202, 202, 401, 401, 200, 400]
    assert held == [0] * len(calls)
