# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Limits on login, code and email attempts, counted in the database (design 6.2, 14.2)."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.models import RateHit
from app.security.runtime import get_email_hasher
from app.services import attempts, retention
from tests.db.conftest import Clock, make_profile
from tests.fake_gotrue import TOTP_CODE, FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

EMAIL = "dana.cohen@example.org"
PASSWORD = "correct horse battery"
WRONG = "wrong password!"


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


def account(db: Session, gotrue: FakeGoTrue, email: str = EMAIL) -> None:
    from app.services.accounts import alias_of

    profile = make_profile(db, email)
    gotrue.users[str(profile.user_id)] = FakeUser(
        str(profile.user_id), alias_of(profile), PASSWORD, confirmed=True
    )


def login(client: TestClient, email: str = EMAIL, password: str = PASSWORD, **kw: object):
    return client.post("/api/auth/login", json={"email": email, "password": password}, **kw)


def fail_logins(client: TestClient, count: int, email: str = EMAIL, **kw: object) -> None:
    for _ in range(count):
        assert login(client, email, WRONG, **kw).status_code == 401


# --- login ---------------------------------------------------------------------------


def test_ten_wrong_passwords_stop_logins_for_15_minutes(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    account(db, gotrue)
    fail_logins(client, 10)
    blocked = login(client)  # even the right password
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "RATE_LIMITED"
    assert 0 < int(blocked.headers["retry-after"]) <= 15 * 60
    calls = len(gotrue.calls)
    login(client)
    assert len(gotrue.calls) == calls  # a blocked login never reaches Supabase

    clock.now += timedelta(minutes=15, seconds=1)
    assert login(client).status_code == 200


def test_the_count_ignores_case_and_spaces(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    account(db, gotrue)
    fail_logins(client, 5, EMAIL)
    fail_logins(client, 5, f"  {EMAIL.upper()} ")
    assert login(client).status_code == 429


def test_an_unknown_email_is_blocked_the_same_way(client: TestClient, gotrue: FakeGoTrue) -> None:
    fail_logins(client, 10, "nobody@example.org")
    blocked = login(client, "nobody@example.org")
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "RATE_LIMITED"


def test_a_success_is_not_counted_and_keeps_earlier_failures(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    # A success gives back only its own hit: a resident's login must not wipe out an
    # attacker's failures against the same email.
    account(db, gotrue)
    fail_logins(client, 9)
    assert [login(client).status_code for _ in range(5)] == [200] * 5
    fail_logins(client, 1)
    assert login(client).status_code == 429


@pytest.mark.parametrize("trouble", ["down", "busy", "unconfirmed"])
def test_answers_that_say_nothing_about_the_password_use_no_tries(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock, trouble: str
) -> None:
    account(db, gotrue)
    if trouble == "unconfirmed":
        gotrue.users[next(iter(gotrue.users))].confirmed = False
    expected = {"down": 503, "busy": 429, "unconfirmed": 403}[trouble]
    for _ in range(12):
        if trouble == "down":
            gotrue.down = True
        elif trouble == "busy":
            # After the first, Supabase isn't asked until the pause ends (CR-3).
            gotrue.fail["/token"] = (429, {"error_code": "over_request_rate_limit"})
        assert login(client).status_code == expected
    gotrue.fail.clear()
    clock.now += timedelta(minutes=2)
    gotrue.down = False
    gotrue.users[next(iter(gotrue.users))].confirmed = True
    assert login(client).status_code == 200
    assert db.scalar(sa.select(sa.func.count()).select_from(RateHit)) == 0


def test_parallel_wrong_passwords_reach_supabase_only_up_to_the_limit(
    app: FastAPI, db: Session, gotrue: FakeGoTrue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each attempt is counted before the slow call, so 30 at once can't all pass the check."""
    account(db, gotrue)
    real_token = gotrue._token

    def slow_token(*args: object):
        time.sleep(0.3)
        return real_token(*args)

    monkeypatch.setattr(gotrue, "_token", slow_token)
    start = threading.Barrier(30)

    def attempt(_: int) -> int:
        client = TestClient(app)
        start.wait()
        return login(client, EMAIL, WRONG).status_code

    with ThreadPoolExecutor(max_workers=30) as pool:
        answers = list(pool.map(attempt, range(30)))
    assert sorted(answers) == [401] * 10 + [429] * 20
    assert gotrue.paths().count("/token") == attempts.LOGIN_EMAIL.limit


def test_one_email_blocked_leaves_others_alone(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    account(db, gotrue)
    account(db, gotrue, "other@example.org")
    fail_logins(client, 10)
    assert login(client, "other@example.org").status_code == 200


def test_many_emails_from_one_address(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    account(db, gotrue)
    here = {"headers": {"x-real-ip": "203.0.113.5"}}
    for n in range(10):
        fail_logins(client, 5, f"guess{n}@example.org", **here)
    assert login(client, **here).status_code == 429
    assert login(client, headers={"x-real-ip": "198.51.100.9"}).status_code == 200


def test_wrong_codes_count_with_wrong_passwords(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    account(db, gotrue)
    for _ in range(10):
        wrong = client.post(
            "/api/auth/verify", json={"type": "email", "email": EMAIL, "code": "000000"}
        )
        assert wrong.status_code == 400
    assert login(client).status_code == 429
    blocked = client.post(
        "/api/auth/verify", json={"type": "email", "email": EMAIL, "code": "000000"}
    )
    assert blocked.status_code == 429


def test_links_are_not_counted_per_email(client: TestClient, gotrue: FakeGoTrue) -> None:
    for _ in range(12):
        wrong = client.post("/api/auth/verify", json={"type": "signup", "token_hash": "0" * 56})
        assert wrong.status_code == 400


# --- two-factor codes ------------------------------------------------------------------


def test_ten_wrong_two_factor_codes(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    account(db, gotrue)
    session = login(client).json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    factor_id = client.post("/api/auth/mfa/enroll", headers=headers).json()["factor_id"]

    def verify(code: str) -> int:
        body = {"factor_id": factor_id, "code": code}
        return client.post("/api/auth/mfa/verify", json=body, headers=headers).status_code

    assert [verify("000000") for _ in range(10)] == [400] * 10
    assert verify(TOTP_CODE) == 429
    clock.now += timedelta(minutes=16)
    assert verify(TOTP_CODE) == 200


# --- auth emails -----------------------------------------------------------------------


@pytest.mark.parametrize("known", [True, False])
def test_five_emails_an_hour_per_address(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock, known: bool
) -> None:
    if known:
        account(db, gotrue)
    routes = ["/api/auth/magic-link", "/api/auth/recover", "/api/auth/resend"]
    answers = [client.post(routes[n % 3], json={"email": EMAIL}).status_code for n in range(5)]
    assert answers == [202] * 5
    blocked = client.post("/api/auth/magic-link", json={"email": EMAIL})
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "RATE_LIMITED"
    signup = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert signup.status_code == 429

    clock.now += timedelta(hours=1, seconds=1)
    assert client.post("/api/auth/magic-link", json={"email": EMAIL}).status_code == 202


def test_ten_emails_a_day_per_address(client: TestClient, gotrue: FakeGoTrue, clock: Clock) -> None:
    for _ in range(2):
        for _ in range(5):
            assert client.post("/api/auth/magic-link", json={"email": EMAIL}).status_code == 202
        clock.now += timedelta(hours=1, seconds=1)
    assert client.post("/api/auth/magic-link", json={"email": EMAIL}).status_code == 429
    clock.now += timedelta(days=1)
    assert client.post("/api/auth/magic-link", json={"email": EMAIL}).status_code == 202


def test_twenty_emails_an_hour_from_one_address(client: TestClient, gotrue: FakeGoTrue) -> None:
    here = {"headers": {"x-real-ip": "203.0.113.5"}}
    for n in range(20):
        sent = client.post("/api/auth/magic-link", json={"email": f"p{n}@example.org"}, **here)
        assert sent.status_code == 202
    blocked = client.post("/api/auth/magic-link", json={"email": "new@example.org"}, **here)
    assert blocked.status_code == 429


# --- what is stored --------------------------------------------------------------------


def test_no_email_or_address_is_stored(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    account(db, gotrue)
    login(client, EMAIL, WRONG, headers={"x-real-ip": "203.0.113.5"})
    client.post("/api/auth/magic-link", json={"email": EMAIL})
    keys = list(db.scalars(sa.select(RateHit.key)))
    assert len(keys) == 5  # login: email, address; email: hour, day, address
    hasher = get_email_hasher()
    for key in keys:
        assert len(key) == 32
        assert b"example.org" not in key and b"203.0.113" not in key
        assert key not in hasher.candidates(EMAIL)  # never joins with profiles.email_hash


def test_the_daily_purge_drops_hits_older_than_a_day(db: Session, clock: Clock) -> None:
    hits = [(attempts.LOGIN_EMAIL, attempts.email_key(EMAIL))]
    attempts.take(db, hits, clock.now - timedelta(days=1, minutes=1))
    attempts.take(db, hits, clock.now - timedelta(hours=23))
    retention.purge(db, clock.now)
    assert db.scalar(sa.select(sa.func.count()).select_from(RateHit)) == 1
