# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Signup and login through the server (design 6.4, 7.4, 14.2).

Supabase Auth is the in-memory fake from tests/fake_gotrue.py.
"""

import json
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.models import Profile
from app.services.accounts import alias_of
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_profile
from tests.fake_gotrue import SECRET_KEY, TOTP_CODE, FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

EMAIL = "Dana.Cohen@Example.org"
PASSWORD = "correct horse battery"


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


def profiles(db: Session) -> list[Profile]:
    db.expire_all()
    return list(db.scalars(sa.select(Profile)))


def signed_up(db: Session, gotrue: FakeGoTrue, email: str, *, confirmed: bool) -> Profile:
    """An account that exists both here and in the fake Supabase."""
    profile = make_profile(db, email.lower())
    alias = alias_of(profile)
    gotrue.users[str(profile.user_id)] = FakeUser(
        str(profile.user_id), alias, PASSWORD, confirmed=confirmed
    )
    return profile


def code(response: object) -> str:
    return response.json()["code"]  # type: ignore[attr-defined]


# --- signup -------------------------------------------------------------------------


def test_signup_creates_profile_and_pseudonymous_auth_user(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 202

    [profile] = profiles(db)
    assert profile.email == "dana.cohen@example.org"
    assert profile.full_name is None
    user = gotrue.users[str(profile.user_id)]  # Supabase got our id
    assert user.email == alias_of(profile)
    assert user.email.endswith("@users.test.invalid")
    assert user.password == PASSWORD
    assert not user.confirmed
    assert gotrue.last_email().type == "signup"


def test_supabase_never_sees_the_real_email(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    client.post("/api/auth/magic-link", json={"email": EMAIL})
    client.post("/api/auth/recover", json={"email": EMAIL})
    assert len(gotrue.calls) >= 4
    for call in gotrue.calls:
        sent = json.dumps(call.body).lower() + str(call.params).lower()
        assert "example.org" not in sent
        assert "dana" not in sent


def test_secret_key_goes_only_in_apikey(client: TestClient, gotrue: FakeGoTrue) -> None:
    client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    for call in gotrue.calls:
        assert call.headers["apikey"] == SECRET_KEY
        assert SECRET_KEY not in call.headers.get("authorization", "")


def test_signup_without_password(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    assert client.post("/api/auth/signup", json={"email": EMAIL}).status_code == 202
    [profile] = profiles(db)
    assert gotrue.users[str(profile.user_id)].password is None


def test_signup_again_answers_the_same_and_resends(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    first = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    again = client.post("/api/auth/signup", json={"email": " dana.cohen@EXAMPLE.org"})
    assert first.status_code == again.status_code == 202
    assert first.content == again.content
    assert len(profiles(db)) == 1
    assert [e.type for e in gotrue.emails] == ["signup", "signup"]


def test_signup_of_a_confirmed_account_sends_nothing(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": "x" * 12})
    assert response.status_code == 202
    assert gotrue.emails == []


@pytest.mark.parametrize("password", ["short", "123456789", "א" * 37])
def test_signup_rejects_weak_or_too_long_password(
    client: TestClient, db: Session, gotrue: FakeGoTrue, password: str
) -> None:
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": password})
    assert response.status_code == 422
    assert code(response) in {"WEAK_PASSWORD", "VALIDATION_ERROR"}
    assert profiles(db) == []
    assert gotrue.calls == []


def test_ten_characters_are_enough(client: TestClient, gotrue: FakeGoTrue) -> None:
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": "abcdefghij"})
    assert response.status_code == 202


@pytest.mark.parametrize("email", ["no-at-sign", "a@b", "@example.org", "a b@example.org"])
def test_signup_rejects_bad_email(client: TestClient, gotrue: FakeGoTrue, email: str) -> None:
    response = client.post("/api/auth/signup", json={"email": email, "password": PASSWORD})
    assert response.status_code == 422
    assert code(response) == "INVALID_EMAIL"


def test_signup_leaves_nothing_when_supabase_is_down(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    gotrue.down = True
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 503
    assert profiles(db) == []


def test_signup_when_the_email_fails_still_creates_the_account(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    gotrue.fail["/resend"] = (500, {"error_code": "hook_timeout"})
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 202  # the app offers "send again"
    assert len(profiles(db)) == 1


def test_signup_removes_the_auth_user_if_saving_the_profile_fails(
    client: TestClient, db: Session, gotrue: FakeGoTrue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_commit(self: Session) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(Session, "commit", broken_commit)
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert (response.status_code, response.json()["code"]) == (500, "INTERNAL_ERROR")
    monkeypatch.undo()
    assert gotrue.users == {}
    assert profiles(db) == []


# --- confirming and logging in --------------------------------------------------------


def test_signup_link_logs_in_and_me_works(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    email = gotrue.last_email()
    response = client.post(
        "/api/auth/verify", json={"type": "signup", "token_hash": email.token_hash}
    )
    assert response.status_code == 200
    session = response.json()
    assert session["aal"] == "aal1"
    assert session["mfa_factor_id"] is None

    me = client.get("/api/me", headers={"Authorization": f"Bearer {session['access_token']}"})
    assert me.status_code == 200
    assert me.json()["email"] == "dana.cohen@example.org"
    assert me.json()["memberships"] == []


def test_signup_code_typed_in_the_app(client: TestClient, gotrue: FakeGoTrue) -> None:
    client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    sent = gotrue.last_email()
    response = client.post(
        "/api/auth/verify", json={"type": "signup", "email": EMAIL, "code": sent.code}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"type": "signup", "token_hash": "0" * 56},
        {"type": "signup", "email": EMAIL, "code": "000000"},
        {"type": "signup", "email": "nobody@example.org", "code": "000000"},
    ],
)
def test_verify_rejects_a_wrong_link_or_code(
    client: TestClient, gotrue: FakeGoTrue, body: dict[str, str]
) -> None:
    client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    response = client.post("/api/auth/verify", json=body)
    assert response.status_code == 400
    assert code(response) == "INVALID_LINK"


def test_login(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    response = client.post("/api/auth/login", json={"email": EMAIL.upper(), "password": PASSWORD})
    assert response.status_code == 200
    assert response.json()["aal"] == "aal1"


def test_login_failures_look_the_same(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    wrong = client.post("/api/auth/login", json={"email": EMAIL, "password": "wrong password"})
    unknown = client.post("/api/auth/login", json={"email": "x@example.org", "password": PASSWORD})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert code(wrong) == "INVALID_CREDENTIALS"


def test_login_before_confirming(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=False)
    response = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 403
    assert code(response) == "EMAIL_NOT_CONFIRMED"


def test_login_rate_limited_by_supabase(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    gotrue.fail["/token"] = (429, {"error_code": "over_request_rate_limit"})
    response = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert code(response) == "RATE_LIMITED"


LIMITED = (429, {"error_code": "over_request_rate_limit"})


def test_supabase_limit_answers_429_for_every_email_until_it_ends(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    """CR-3: while Supabase limits sign-ins, an unknown email looks like a known one."""
    signed_up(db, gotrue, EMAIL, confirmed=True)
    gotrue.fail["/token"] = (*LIMITED, {"Retry-After": "120"})
    assert code(client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})) == (
        "RATE_LIMITED"
    )
    calls = len(gotrue.calls)
    unknown = {"email": "nobody@example.org", "password": PASSWORD}
    known = {"email": EMAIL, "password": PASSWORD}
    assert code(client.post("/api/auth/login", json=unknown)) == "RATE_LIMITED"
    assert code(client.post("/api/auth/login", json=known)) == "RATE_LIMITED"
    assert len(gotrue.calls) == calls  # Supabase isn't asked during the pause

    clock.now += timedelta(seconds=121)
    assert code(client.post("/api/auth/login", json=unknown)) == "INVALID_CREDENTIALS"
    assert client.post("/api/auth/login", json=known).status_code == 200


def test_supabase_limit_without_retry_after_pauses_a_minute(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    gotrue.fail["/token"] = LIMITED
    client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    unknown = {"email": "nobody@example.org", "password": PASSWORD}
    clock.now += timedelta(seconds=59)
    assert code(client.post("/api/auth/login", json=unknown)) == "RATE_LIMITED"
    clock.now += timedelta(seconds=2)
    assert code(client.post("/api/auth/login", json=unknown)) == "INVALID_CREDENTIALS"


def test_supabase_limit_on_a_typed_code_pauses_codes_too(
    client: TestClient, gotrue: FakeGoTrue, clock: Clock
) -> None:
    client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    sent = gotrue.last_email()
    gotrue.fail["/verify"] = LIMITED
    typed = {"type": "signup", "email": EMAIL, "code": sent.code}
    assert code(client.post("/api/auth/verify", json=typed)) == "RATE_LIMITED"
    unknown = {"type": "signup", "email": "nobody@example.org", "code": "000000"}
    assert code(client.post("/api/auth/verify", json=unknown)) == "RATE_LIMITED"
    login = {"email": "nobody@example.org", "password": PASSWORD}
    assert code(client.post("/api/auth/login", json=login)) == "RATE_LIMITED"
    clock.now += timedelta(minutes=2)
    assert code(client.post("/api/auth/verify", json=unknown)) == "INVALID_LINK"
    assert client.post("/api/auth/verify", json=typed).status_code == 200


def test_login_when_supabase_is_down(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    gotrue.down = True
    response = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 503


def test_refresh(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    response = client.post("/api/auth/refresh", json={"refresh_token": login["refresh_token"]})
    assert response.status_code == 200
    again = client.post("/api/auth/refresh", json={"refresh_token": login["refresh_token"]})
    assert code(again) == "UNAUTHENTICATED"


def test_refresh_rate_limited_is_not_a_logout(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    gotrue.fail["/token"] = (429, {"error_code": "over_request_rate_limit"})
    response = client.post("/api/auth/refresh", json={"refresh_token": login["refresh_token"]})
    assert response.status_code == 429
    assert code(response) == "RATE_LIMITED"


def test_refresh_when_supabase_is_down(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    gotrue.down = True
    response = client.post("/api/auth/refresh", json={"refresh_token": login["refresh_token"]})
    assert response.status_code == 503


# --- emails that must not reveal who has an account ---------------------------------


@pytest.mark.parametrize("route", ["/api/auth/magic-link", "/api/auth/recover", "/api/auth/resend"])
def test_email_routes_answer_the_same_for_unknown_emails(
    client: TestClient, db: Session, gotrue: FakeGoTrue, route: str
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    known = client.post(route, json={"email": EMAIL})
    unknown = client.post(route, json={"email": "nobody@example.org"})
    assert known.status_code == unknown.status_code == 202
    assert known.content == unknown.content


def test_magic_link_logs_in(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    client.post("/api/auth/magic-link", json={"email": EMAIL})
    sent = gotrue.last_email()
    assert sent.type == "magiclink"
    response = client.post(
        "/api/auth/verify", json={"type": "magiclink", "token_hash": sent.token_hash}
    )
    assert response.status_code == 200


def test_magic_link_for_unknown_email_never_reaches_supabase(
    client: TestClient, gotrue: FakeGoTrue
) -> None:
    client.post("/api/auth/magic-link", json={"email": "nobody@example.org"})
    assert gotrue.calls == []


def test_password_reset(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    client.post("/api/auth/recover", json={"email": EMAIL})
    sent = gotrue.last_email()
    session = client.post(
        "/api/auth/verify", json={"type": "recovery", "token_hash": sent.token_hash}
    ).json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}

    short = client.post("/api/auth/password", json={"password": "short"}, headers=headers)
    assert code(short) == "WEAK_PASSWORD"
    same = client.post("/api/auth/password", json={"password": PASSWORD}, headers=headers)
    assert code(same) == "SAME_PASSWORD"
    done = client.post(
        "/api/auth/password", json={"password": "a new long password"}, headers=headers
    )
    assert done.status_code == 204
    assert gotrue.users[str(profile.user_id)].password == "a new long password"


def reset_session(client: TestClient, gotrue: FakeGoTrue) -> dict[str, str]:
    client.post("/api/auth/recover", json={"email": EMAIL})
    token_hash = gotrue.last_email().token_hash
    body = {"type": "recovery", "token_hash": token_hash}
    session = client.post("/api/auth/verify", json=body).json()
    return {"Authorization": f"Bearer {session['access_token']}"}


def test_a_session_alone_cannot_change_the_password(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    """ASVS 6.2.3: a stolen token must not be enough to lock the owner out."""
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {login['access_token']}"}
    response = client.post(
        "/api/auth/password", json={"password": "a new long password"}, headers=headers
    )
    assert code(response) == "RESET_LINK_REQUIRED"
    assert response.status_code == 403
    assert gotrue.users[str(profile.user_id)].password == PASSWORD

    # Nor does a magic link: it proves the email to log in, not to replace the password.
    client.post("/api/auth/magic-link", json={"email": EMAIL})
    sent = gotrue.last_email()
    link = client.post(
        "/api/auth/verify", json={"type": "magiclink", "token_hash": sent.token_hash}
    )
    headers = {"Authorization": f"Bearer {link.json()['access_token']}"}
    response = client.post(
        "/api/auth/password", json={"password": "a new long password"}, headers=headers
    )
    assert code(response) == "RESET_LINK_REQUIRED"


def test_a_reset_link_allows_one_new_password(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    headers = reset_session(client, gotrue)
    first = client.post(
        "/api/auth/password", json={"password": "a new long password"}, headers=headers
    )
    assert first.status_code == 204
    again = client.post(
        "/api/auth/password", json={"password": "another long password"}, headers=headers
    )
    assert code(again) == "RESET_LINK_REQUIRED"


def test_the_reset_window_closes(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    headers = reset_session(client, gotrue)
    clock.now += timedelta(minutes=31)
    response = client.post(
        "/api/auth/password", json={"password": "a new long password"}, headers=headers
    )
    assert code(response) == "RESET_LINK_REQUIRED"
    assert gotrue.users[str(profile.user_id)].password == PASSWORD


def test_password_change_needs_a_session(client: TestClient, gotrue: FakeGoTrue) -> None:
    response = client.post("/api/auth/password", json={"password": "a new long password"})
    assert response.status_code == 401
    assert gotrue.calls == []


def test_logout_succeeds_even_if_the_session_is_gone(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {login['access_token']}"}
    gotrue.fail["/logout"] = (404, {"error_code": "session_not_found"})
    response = client.post("/api/auth/logout", json={"scope": "global"}, headers=headers)
    assert response.status_code == 204
    assert gotrue.calls[-1].params == {"scope": "global"}


def test_logout_everywhere_ends_the_other_sessions(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    here = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    there = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    other_phone = {"Authorization": f"Bearer {there['access_token']}"}
    assert client.get("/api/me", headers=other_phone).status_code == 200
    profile.push_subscriptions = [{"endpoint": "https://push.test/1", "p256dh": "k", "auth": "a"}]
    db.commit()

    headers = {"Authorization": f"Bearer {here['access_token']}"}
    response = client.post("/api/auth/logout", json={"scope": "global"}, headers=headers)
    assert response.status_code == 204
    # The other phone's token hasn't expired, but it's refused, and it can't be renewed.
    assert client.get("/api/me", headers=other_phone).status_code == 401
    response = client.post("/api/auth/refresh", json={"refresh_token": there["refresh_token"]})
    assert response.status_code == 401
    db.refresh(profile)
    assert profile.push_subscriptions is None
    assert profile.sessions_ended_at is not None

    # A token issued after it works.
    later = int(profile.sessions_ended_at.timestamp()) + 1
    assert client.get("/api/me", headers=bearer(profile.user_id, iat=later)).status_code == 200


def test_logging_out_here_leaves_the_other_sessions(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    here = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    there = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    profile.push_subscriptions = [{"endpoint": "https://push.test/1", "p256dh": "k", "auth": "a"}]
    db.commit()
    headers = {"Authorization": f"Bearer {here['access_token']}"}
    response = client.post("/api/auth/logout", json={"scope": "local"}, headers=headers)
    assert response.status_code == 204
    other_phone = {"Authorization": f"Bearer {there['access_token']}"}
    assert client.get("/api/me", headers=other_phone).status_code == 200
    db.refresh(profile)
    assert profile.sessions_ended_at is None
    assert profile.push_subscriptions is not None


@pytest.mark.parametrize(
    ("failure", "expected"),
    [((503, {}), (503, "SERVICE_UNAVAILABLE")), ((429, {}), (429, "RATE_LIMITED"))],
)
def test_logout_everywhere_says_when_it_failed(
    client: TestClient, db: Session, gotrue: FakeGoTrue, failure: tuple, expected: tuple
) -> None:
    """Unlike logging out here, a global logout that didn't happen must not look done."""
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {login['access_token']}"}
    gotrue.fail["/logout"] = failure
    response = client.post("/api/auth/logout", json={"scope": "global"}, headers=headers)
    assert (response.status_code, response.json()["code"]) == expected
    db.refresh(profile)
    assert profile.sessions_ended_at is None
    # Logging out of this phone alone still succeeds quietly.
    gotrue.fail["/logout"] = failure
    response = client.post("/api/auth/logout", json={"scope": "local"}, headers=headers)
    assert response.status_code == 204


# --- two-factor login ---------------------------------------------------------------


def test_two_factor_enroll_verify_and_next_login(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {login['access_token']}"}

    enrolled = client.post("/api/auth/mfa/enroll", headers=headers)
    assert enrolled.status_code == 200
    factor_id = enrolled.json()["factor_id"]

    wrong = client.post(
        "/api/auth/mfa/verify", json={"factor_id": factor_id, "code": "000000"}, headers=headers
    )
    assert code(wrong) == "MFA_INVALID_CODE"
    right = client.post(
        "/api/auth/mfa/verify", json={"factor_id": factor_id, "code": TOTP_CODE}, headers=headers
    )
    assert right.status_code == 200
    assert right.json()["aal"] == "aal2"

    # From now on, password login stops at aal1 and names the factor to ask a code for.
    next_login = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert next_login.json()["aal"] == "aal1"
    assert next_login.json()["mfa_factor_id"] == factor_id
