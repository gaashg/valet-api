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
from urllib.parse import unquote

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.models import Notification, Profile, SecurityEvent
from app.services import auth_hold
from app.services.accounts import alias_of
from tests.auth_helpers import bearer, login_amr
from tests.db.conftest import Clock, make_profile
from tests.db.notify_helpers import tick
from tests.fake_gotrue import QR_SVG, SECRET_KEY, TOTP_CODE, FakeGoTrue, FakeUser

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
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": PASSWORD})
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
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": "ten-chars!"})
    assert response.status_code == 202


@pytest.mark.parametrize("password", ["password1234", "QWERTYUIOP", " 1234567890 "])
def test_signup_refuses_a_common_password(
    client: TestClient, db: Session, gotrue: FakeGoTrue, password: str
) -> None:
    """ASVS 6.2.11 (open issue 11a): the list ignores case and spaces around."""
    response = client.post("/api/auth/signup", json={"email": EMAIL, "password": password})
    assert (response.status_code, code(response)) == (422, "COMMON_PASSWORD")
    assert gotrue.calls == []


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


def test_a_supabase_pause_is_a_security_event_once_and_an_alert(
    client: TestClient, db: Session, gotrue: FakeGoTrue, clock: Clock
) -> None:
    """Open issue 10: the system admin hears about it, to raise Supabase's limits."""
    admin = make_profile(db, "system@example.org")
    admin.is_system_admin = True
    db.commit()
    signed_up(db, gotrue, EMAIL, confirmed=True)
    gotrue.fail["/token"] = (*LIMITED, {"Retry-After": "120"})
    body = {"email": EMAIL, "password": PASSWORD}
    client.post("/api/auth/login", json=body)
    # A request already on its way when the pause began doesn't start another one.
    auth_hold.hold(db, clock.now, 120)
    db.expire_all()
    [event] = db.scalars(sa.select(SecurityEvent).where(SecurityEvent.kind == "auth_hold"))
    assert event.detail == {"seconds": 120}

    tick(client)
    db.expire_all()
    [alert] = db.scalars(sa.select(Notification).where(Notification.kind == "security_alert"))
    assert alert.content == {"alert": "auth_hold", "n": 1}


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
    common = client.post("/api/auth/password", json={"password": "iloveyou12"}, headers=headers)
    assert (common.status_code, code(common)) == (422, "COMMON_PASSWORD")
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
    gotrue.login_age = 60  # older than the second the sessions end in, which is let in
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

    # A session that logs in after it works.
    later = int(profile.sessions_ended_at.timestamp()) + 1
    fresh = bearer(profile.user_id, iat=later, amr=login_amr("aal1", later))
    assert client.get("/api/me", headers=fresh).status_code == 200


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
    # An <img> can show it: a data URI, with the "#" encoded so it doesn't end the URI.
    prefix, _, svg = enrolled.json()["qr_code"].partition(",")
    assert prefix == "data:image/svg+xml;charset=utf-8"
    assert "#" not in svg and unquote(svg) == QR_SVG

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


# --- the session in httpOnly cookies (design 6.2, open issue 28 row 3) --------------

COOKIE_MODE = {"X-Session": "cookie"}


@pytest.fixture
def browser(app: FastAPI) -> TestClient:
    """Over https, like the web app in production: the cookies are Secure."""
    return TestClient(app, base_url="https://testserver")


def set_cookies(response: object) -> dict[str, str]:
    """Each Set-Cookie of an answer, by cookie name."""
    lines = response.headers.get_list("set-cookie")  # type: ignore[attr-defined]
    return {line.split("=", 1)[0]: line for line in lines}


def test_cookie_login_keeps_the_tokens_out_of_the_answer(
    browser: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    profile = signed_up(db, gotrue, EMAIL, confirmed=True)
    login = browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    assert login.status_code == 200
    body = login.json()
    assert body["access_token"] is None and body["refresh_token"] is None
    assert body["user_id"] == str(profile.user_id)
    sent = set_cookies(login)
    access, refresh = sent["valet_access"].lower(), sent["valet_refresh"].lower()
    for line in (access, refresh):
        assert "httponly" in line and "samesite=strict" in line
        assert "; secure" in line  # APP_BASE_URL is https in the tests
    assert "path=/api;" in access
    assert "path=/api/auth/refresh" in refresh
    assert "max-age=2592000" in refresh

    # The cookie is the session: no header needed.
    assert browser.get("/api/me").status_code == 200


def test_without_the_header_nothing_changes(
    browser: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = browser.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert login.json()["access_token"] and login.json()["refresh_token"]
    assert "set-cookie" not in login.headers
    # Without a cookie or a header, nobody is logged in.
    assert browser.get("/api/me").status_code == 401


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_a_request_another_site_starts_gets_no_cookie_session(
    browser: TestClient, db: Session, gotrue: FakeGoTrue, site: str
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    assert browser.get("/api/me", headers={"Sec-Fetch-Site": site}).status_code == 401
    assert browser.get("/api/me", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    refused = browser.post("/api/auth/refresh", headers={**COOKIE_MODE, "Sec-Fetch-Site": site})
    assert refused.status_code == 401
    # Nor can such a request log the person out.
    browser.post("/api/auth/logout", json={}, headers={**COOKIE_MODE, "Sec-Fetch-Site": site})
    assert browser.get("/api/me").status_code == 200


def test_cookie_refresh_rotates_and_a_refused_one_clears_the_cookies(
    browser: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    first = browser.cookies.get("valet_refresh")
    refreshed = browser.post("/api/auth/refresh", headers=COOKIE_MODE)
    assert refreshed.status_code == 200
    assert refreshed.json()["refresh_token"] is None
    assert browser.cookies.get("valet_refresh") not in (None, first)
    assert browser.get("/api/me").status_code == 200

    # A spent refresh token is refused, and the answer clears both cookies.
    browser.cookies.set("valet_refresh", first or "", path="/api/auth/refresh")
    refused = browser.post("/api/auth/refresh", headers=COOKIE_MODE)
    assert code(refused) == "UNAUTHENTICATED"
    sent = set_cookies(refused)
    assert all("max-age=0" in sent[name].lower() for name in ("valet_access", "valet_refresh"))


def test_a_session_kept_before_cookies_moves_into_them(
    browser: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    login = browser.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    moved = browser.post(
        "/api/auth/refresh", json={"refresh_token": login["refresh_token"]}, headers=COOKIE_MODE
    )
    assert moved.status_code == 200
    assert moved.json()["access_token"] is None
    assert set(set_cookies(moved)) == {"valet_access", "valet_refresh"}
    assert browser.get("/api/me").status_code == 200


def test_logging_out_clears_the_cookies_even_after_the_session_ended(
    browser: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    out = browser.post("/api/auth/logout", json={"scope": "local"}, headers=COOKIE_MODE)
    assert out.status_code == 204
    assert set(set_cookies(out)) == {"valet_access", "valet_refresh"}
    assert browser.get("/api/me").status_code == 401
    # No session left: logging out here still answers 204 and clears; everywhere can't.
    again = browser.post("/api/auth/logout", json={"scope": "local"}, headers=COOKIE_MODE)
    assert again.status_code == 204
    assert set(set_cookies(again)) == {"valet_access", "valet_refresh"}
    everywhere = browser.post("/api/auth/logout", json={"scope": "global"}, headers=COOKIE_MODE)
    assert code(everywhere) == "UNAUTHENTICATED"


def test_two_factor_in_cookies(browser: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    factor_id = browser.post("/api/auth/mfa/enroll").json()["factor_id"]
    verified = browser.post(
        "/api/auth/mfa/verify",
        json={"factor_id": factor_id, "code": TOTP_CODE},
        headers=COOKIE_MODE,
    )
    assert verified.json()["aal"] == "aal2"
    assert verified.json()["access_token"] is None
    assert set(set_cookies(verified)) == {"valet_access", "valet_refresh"}

    # A password login that still needs the code sets no cookies: its tokens stay in the
    # answer, for the login page to hold in memory until the code (CR-5).
    browser.cookies.clear()
    pending = browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    assert pending.json()["aal"] == "aal1" and pending.json()["access_token"]
    assert "set-cookie" not in pending.headers
    assert browser.get("/api/me").status_code == 401
    done = browser.post(
        "/api/auth/mfa/verify",
        json={"factor_id": factor_id, "code": TOTP_CODE},
        headers={**COOKIE_MODE, "Authorization": f"Bearer {pending.json()['access_token']}"},
    )
    assert done.json()["aal"] == "aal2" and done.json()["access_token"] is None
    assert browser.get("/api/me").status_code == 200


def test_deleting_the_account_clears_the_cookies(
    browser: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue, EMAIL, confirmed=True)
    browser.post(
        "/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers=COOKIE_MODE
    )
    deleted = browser.delete("/api/me", headers=COOKIE_MODE)
    assert deleted.status_code == 204
    assert set(set_cookies(deleted)) == {"valet_access", "valet_refresh"}
