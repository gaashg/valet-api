# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Changing an account's email address (decision 30): from the settings with a code to
each address, or with a building admin's one-time link and a code to the new address.
And the old address's "not me" link, which blocks the account (decision 31).

Supabase Auth is the in-memory fake from tests/fake_gotrue.py.
"""

import re
import time
from datetime import timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.cli import main
from app.mail.sender import get_mailer
from app.models import AuditLog, Building, Notification, Profile, SecurityEvent
from app.models.enums import MemberRole, MemberStatus
from app.services import email_change, join_requests, notifications
from app.services.accounts import alias_of, find_profile
from tests.auth_helpers import bearer, login_amr
from tests.db.conftest import Clock, make_member, make_profile
from tests.fake_gotrue import FakeGoTrue, FakeUser
from tests.fake_mail import FakeMailer

pytestmark = pytest.mark.db

PASSWORD = "a long enough password"
OLD = "dana@example.org"
NEW = "Dana.New@Example.org"
NEW_CLEAN = "dana.new@example.org"


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


@pytest.fixture
def mailer(app: FastAPI) -> FakeMailer:
    fake = FakeMailer()
    app.dependency_overrides[get_mailer] = lambda: fake
    return fake


def signed_up(db: Session, gotrue: FakeGoTrue, email: str) -> Profile:
    profile = make_profile(db, email)
    gotrue.users[str(profile.user_id)] = FakeUser(
        str(profile.user_id), alias_of(profile), PASSWORD, confirmed=True
    )
    return profile


@pytest.fixture
def dana(db: Session, gotrue: FakeGoTrue, building: Building) -> Profile:
    profile = signed_up(db, gotrue, OLD)
    make_member(db, building, profile)
    return profile


@pytest.fixture
def admin(db: Session, gotrue: FakeGoTrue, building: Building) -> Profile:
    profile = signed_up(db, gotrue, "admin@example.org")
    make_member(db, building, profile, role=MemberRole.BUILDING_ADMIN)
    return profile


def login(client: TestClient, email: str) -> httpx.Response:
    return client.post("/api/auth/login", json={"email": email, "password": PASSWORD})


def headers_of(session: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {session['access_token']}"}


def code_sent_to(mailer: FakeMailer, address: str) -> str:
    texts = [email.text for to, email in mailer.sent if to == address]
    assert texts, f"nothing was sent to {address}"
    match = re.search(r"\b(\d{6})\b", texts[-1])
    assert match is not None
    return match.group(1)


def ask_codes(client: TestClient, headers: dict[str, str], email: str = NEW) -> httpx.Response:
    return client.post("/api/me/email/codes", json={"email": email}, headers=headers)


def change(
    client: TestClient, headers: dict[str, str], old_code: str, new_code: str, email: str = NEW
) -> httpx.Response:
    body = {"email": email, "old_code": old_code, "new_code": new_code}
    return client.post("/api/me/email", json=body, headers=headers)


def code(response: httpx.Response) -> str:
    return response.json()["code"]


# --- from the settings -----------------------------------------------------------------


def test_a_change_with_both_codes(
    client: TestClient,
    db: Session,
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
    clock: Clock,
    dana: Profile,
) -> None:
    gotrue.login_age = 60  # an old session: one in the change's own second is let in
    session = login(client, OLD).json()
    gotrue.login_age = 0
    headers = headers_of(session)
    assert ask_codes(client, headers).status_code == 202
    assert [to for to, _ in mailer.sent] == [OLD, NEW_CLEAN]
    old_code, new_code = code_sent_to(mailer, OLD), code_sent_to(mailer, NEW_CLEAN)

    assert change(client, headers, old_code, new_code).status_code == 204

    db.expire_all()
    profile = db.get(Profile, dana.user_id)
    assert profile is not None
    assert profile.email == NEW_CLEAN
    assert find_profile(db, NEW) is not None and find_profile(db, OLD) is None
    assert profile.email_changed_at == clock.now
    # Supabase knows only the new alias: the old address no longer logs in.
    assert gotrue.users[str(dana.user_id)].email == alias_of(profile)
    assert login(client, OLD).status_code == 401
    fresh = login(client, NEW)
    assert fresh.status_code == 200
    # A login right after the change works, even in the same second (web e2e).
    assert client.get("/api/me", headers=headers_of(fresh.json())).status_code == 200
    # Every session ended, this one too, and it can't be renewed.
    assert client.get("/api/me", headers=headers).status_code == 401
    refreshed = client.post("/api/auth/refresh", json={"refresh_token": session["refresh_token"]})
    assert refreshed.status_code == 401
    # A notice to each address; the old one doesn't name the new address.
    notices = mailer.sent[2:]
    assert [to for to, _ in notices] == [OLD, NEW_CLEAN]
    assert NEW_CLEAN not in notices[0][1].text and NEW_CLEAN not in notices[0][1].html
    assert "/not-me#" in notices[0][1].text and "/not-me#" not in notices[1][1].text
    # The audit log and the security events note it, without the addresses.
    entry = db.scalars(sa.select(AuditLog).where(AuditLog.action == "profile.email_change")).one()
    assert entry.change == {"via": "self"}
    assert entry.actor_id == dana.user_id
    kinds = db.scalars(sa.select(SecurityEvent.kind).where(SecurityEvent.user_id == dana.user_id))
    assert "email_changed" in list(kinds)


def test_seven_days_before_the_next_change(
    client: TestClient, db: Session, mailer: FakeMailer, clock: Clock, dana: Profile
) -> None:
    dana.email_changed_at = clock.now - timedelta(days=6)
    db.commit()
    headers = bearer(dana.user_id)
    me = client.get("/api/me", headers=headers).json()
    assert me["email_change_locked_until"] is not None
    response = ask_codes(client, headers)
    assert response.status_code == 409
    assert code(response) == "EMAIL_CHANGE_LOCKED"
    assert change(client, headers, "123456", "123456").status_code == 409
    assert mailer.sent == []

    clock.now += timedelta(days=1)
    assert client.get("/api/me", headers=headers).json()["email_change_locked_until"] is None
    assert ask_codes(client, headers).status_code == 202


def test_wrong_or_swapped_codes(
    client: TestClient,
    db: Session,
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
    clock: Clock,
    dana: Profile,
) -> None:
    headers = bearer(dana.user_id)
    ask_codes(client, headers)
    old_code, new_code = code_sent_to(mailer, OLD), code_sent_to(mailer, NEW_CLEAN)
    wrong = "000000" if new_code != "000000" else "111111"
    for old, new in [(old_code, wrong), (new_code, old_code)]:
        response = change(client, headers, old, new)
        assert response.status_code == 400
        assert code(response) == "INVALID_LINK"
    # A join code for the new address is not its email-change code.
    join_code = join_requests.email_code(NEW_CLEAN, clock.now)
    assert change(client, headers, old_code, join_code).status_code == 400
    db.expire_all()
    assert db.get(Profile, dana.user_id).email == OLD  # type: ignore[union-attr]
    assert gotrue.users[str(dana.user_id)].email == alias_of(dana)


def test_five_wrong_codes_an_hour(
    client: TestClient, mailer: FakeMailer, clock: Clock, dana: Profile
) -> None:
    headers = bearer(dana.user_id)
    ask_codes(client, headers)
    old_code, new_code = code_sent_to(mailer, OLD), code_sent_to(mailer, NEW_CLEAN)
    wrong = "000000" if new_code != "000000" else "111111"
    for _ in range(5):
        assert change(client, headers, old_code, wrong).status_code == 400
    assert change(client, headers, old_code, new_code).status_code == 429


def test_taken_is_told_only_after_the_codes(
    client: TestClient, db: Session, gotrue: FakeGoTrue, mailer: FakeMailer, dana: Profile
) -> None:
    signed_up(db, gotrue, NEW_CLEAN)
    headers = bearer(dana.user_id)
    assert ask_codes(client, headers).status_code == 202  # the same as for a free address
    old_code, new_code = code_sent_to(mailer, OLD), code_sent_to(mailer, NEW_CLEAN)
    response = change(client, headers, old_code, new_code)
    assert response.status_code == 409
    assert code(response) == "EMAIL_TAKEN"
    db.expire_all()
    assert db.get(Profile, dana.user_id).email_changed_at is None  # type: ignore[union-attr]


def test_the_same_address(client: TestClient, mailer: FakeMailer, dana: Profile) -> None:
    response = ask_codes(client, bearer(dana.user_id), " Dana@Example.org")
    assert response.status_code == 422
    assert code(response) == "SAME_EMAIL"
    assert ask_codes(client, bearer(dana.user_id), "not an email").status_code == 422
    assert mailer.sent == []


def test_an_admin_also_needs_a_fresh_code(
    client: TestClient, db: Session, mailer: FakeMailer, admin: Profile
) -> None:
    now = int(time.time())
    stale = bearer(admin.user_id, aal="aal2", amr=login_amr("aal2", now - 3600, mfa_at=now - 600))
    assert ask_codes(client, stale).status_code == 202
    old_code = code_sent_to(mailer, "admin@example.org")
    new_code = code_sent_to(mailer, NEW_CLEAN)
    response = change(client, stale, old_code, new_code)
    assert response.status_code == 403
    assert code(response) == "MFA_FRESH_REQUIRED"
    assert change(client, bearer(admin.user_id, aal="aal2"), old_code, new_code).status_code == 204


def test_a_failed_alias_change_changes_nothing(
    client: TestClient, db: Session, gotrue: FakeGoTrue, mailer: FakeMailer, dana: Profile
) -> None:
    headers = bearer(dana.user_id)
    ask_codes(client, headers)
    old_code, new_code = code_sent_to(mailer, OLD), code_sent_to(mailer, NEW_CLEAN)
    gotrue.fail[f"/admin/users/{dana.user_id}"] = (500, {"error_code": "unexpected_failure"})
    assert change(client, headers, old_code, new_code).status_code == 503
    db.expire_all()
    profile = db.get(Profile, dana.user_id)
    assert profile is not None and profile.email == OLD and profile.sessions_ended_at is None
    assert len(mailer.sent) == 2  # only the codes


# --- the building admin's link ---------------------------------------------------------


def make_link(client: TestClient, admin: Profile, user: Profile) -> httpx.Response:
    return client.post(
        f"/api/admin/email-link/{user.user_id}", headers=bearer(admin.user_id, aal="aal2")
    )


def token_of(response: httpx.Response) -> str:
    url = response.json()["url"]
    assert "/email-change#" in url
    return url.split("#", 1)[1]


def test_a_change_with_the_admins_link(
    client: TestClient,
    db: Session,
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
    clock: Clock,
    building: Building,
    admin: Profile,
    dana: Profile,
) -> None:
    gotrue.login_age = 60  # an old session: one in the change's own second is let in
    session = login(client, OLD).json()
    gotrue.login_age = 0
    dana.email_changed_at = clock.now - timedelta(days=1)  # the 7 days don't stop the link
    db.commit()
    made = make_link(client, admin, dana)
    assert made.status_code == 200
    token = token_of(made)
    entry = db.scalars(sa.select(AuditLog).where(AuditLog.action == "profile.email_link")).one()
    assert entry.actor_id == admin.user_id and entry.building_id == building.id

    assert client.post("/api/email-change/check", json={"token": token}).status_code == 204
    sent = client.post("/api/email-change/code", json={"token": token, "email": NEW})
    assert sent.status_code == 202
    assert [to for to, _ in mailer.sent] == [NEW_CLEAN]  # nothing to the lost address
    body = {"token": token, "email": NEW, "code": code_sent_to(mailer, NEW_CLEAN)}
    assert client.post("/api/email-change", json=body).status_code == 204

    db.expire_all()
    profile = db.get(Profile, dana.user_id)
    assert profile is not None and profile.email == NEW_CLEAN
    assert profile.email_link_hash is None
    assert [to for to, _ in mailer.sent[1:]] == [OLD, NEW_CLEAN]
    assert "/not-me#" in mailer.sent[1][1].text  # someone may have fooled the committee
    # No token to end the old session in Supabase with: a refreshed one is refused anyway.
    refreshed = client.post("/api/auth/refresh", json={"refresh_token": session["refresh_token"]})
    if refreshed.status_code == 200:
        assert client.get("/api/me", headers=headers_of(refreshed.json())).status_code == 401
    # The link is used up.
    response = client.post("/api/email-change/check", json={"token": token})
    assert response.status_code == 400
    assert code(response) == "INVALID_LINK"


def test_a_new_link_cancels_the_old_and_links_expire(
    client: TestClient, clock: Clock, admin: Profile, dana: Profile
) -> None:
    first = token_of(make_link(client, admin, dana))
    second = token_of(make_link(client, admin, dana))
    assert client.post("/api/email-change/check", json={"token": first}).status_code == 400
    assert client.post("/api/email-change/check", json={"token": second}).status_code == 204
    clock.now += email_change.LINK_LIFETIME
    assert client.post("/api/email-change/check", json={"token": second}).status_code == 400


def test_who_gets_a_link(
    client: TestClient,
    db: Session,
    gotrue: FakeGoTrue,
    building: Building,
    admin: Profile,
    dana: Profile,
) -> None:
    other_admin = signed_up(db, gotrue, "second-admin@example.org")
    make_member(db, building, other_admin, role=MemberRole.BUILDING_ADMIN)
    response = make_link(client, admin, other_admin)
    assert response.status_code == 403
    assert code(response) == "EMAIL_LINK_NOT_ALLOWED"

    stranger = signed_up(db, gotrue, "stranger@example.org")
    assert make_link(client, admin, stranger).status_code == 404
    gone = signed_up(db, gotrue, "gone@example.org")
    make_member(db, building, gone, status=MemberStatus.LEFT)
    assert make_link(client, admin, gone).status_code == 404

    now = int(time.time())
    stale = bearer(admin.user_id, aal="aal2", amr=login_amr("aal2", now - 3600, mfa_at=now - 600))
    response = client.post(f"/api/admin/email-link/{dana.user_id}", headers=stale)
    assert response.status_code == 403
    assert code(response) == "MFA_FRESH_REQUIRED"
    resident = client.post(f"/api/admin/email-link/{admin.user_id}", headers=bearer(dana.user_id))
    assert resident.status_code == 403


def test_a_link_doesnt_tell_the_current_address(
    client: TestClient, db: Session, mailer: FakeMailer, admin: Profile, dana: Profile
) -> None:
    """Typing the account's own address is refused only after its code."""
    token = token_of(make_link(client, admin, dana))
    assert (
        client.post("/api/email-change/code", json={"token": token, "email": OLD}).status_code
        == 202
    )
    body = {"token": token, "email": OLD, "code": code_sent_to(mailer, OLD)}
    response = client.post("/api/email-change", json=body)
    assert response.status_code == 422
    assert code(response) == "SAME_EMAIL"


def test_wrong_links_count_per_address(client: TestClient, clock: Clock) -> None:
    for _ in range(20):
        response = client.post("/api/email-change/check", json={"token": "x" * 43})
        assert response.status_code == 400
    assert client.post("/api/email-change/check", json={"token": "x" * 43}).status_code == 429


def test_the_system_admins_link_for_an_admin(
    engine: sa.Engine, db: Session, admin: Profile, capsys: pytest.CaptureFixture[str]
) -> None:
    session = lambda: Session(engine, expire_on_commit=False)  # noqa: E731
    assert main(["email-link", "nobody@example.org"], session=session) == 1
    assert main(["email-link", "Admin@Example.org"], session=session) == 0
    assert "/email-change#" in capsys.readouterr().out
    db.expire_all()
    assert db.get(Profile, admin.user_id).email_link_hash is not None  # type: ignore[union-attr]


# --- "not me" (decision 31) ------------------------------------------------------------

THIRD = "dana.third@example.org"


def changed_by_codes(client: TestClient, mailer: FakeMailer, dana: Profile) -> str:
    """Dana's own change to NEW. Returns the token of the old address's "not me" link."""
    headers = bearer(dana.user_id)
    assert ask_codes(client, headers).status_code == 202
    old_code, new_code = code_sent_to(mailer, OLD), code_sent_to(mailer, NEW_CLEAN)
    assert change(client, headers, old_code, new_code).status_code == 204
    return not_me_token(mailer, OLD)


def not_me_token(mailer: FakeMailer, address: str) -> str:
    text = [email.text for to, email in mailer.sent if to == address][-1]
    match = re.search(r"/not-me#([\w-]+)", text)
    assert match is not None
    return match.group(1)


def not_me(client: TestClient, token: str) -> httpx.Response:
    return client.post("/api/email-change/not-me", json={"token": token})


def blocked(client: TestClient, admin: Profile) -> dict[str, bool]:
    members = client.get("/api/admin/members", headers=bearer(admin.user_id, aal="aal2"))
    return {m["full_name"]: m["blocked"] for m in members.json()}


def test_not_me_blocks_the_account(
    client: TestClient,
    db: Session,
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
    clock: Clock,
    admin: Profile,
    dana: Profile,
) -> None:
    system = signed_up(db, gotrue, "system@example.org")
    system.is_system_admin = True
    db.commit()
    token = changed_by_codes(client, mailer, dana)
    profile = db.get(Profile, dana.user_id)
    assert profile is not None
    profile.telegram_chat_id = "12345"
    profile.push_subscriptions = [{"endpoint": "https://push.example.org/1"}]
    db.commit()

    assert not_me(client, token).status_code == 204

    db.expire_all()
    profile = db.get(Profile, dana.user_id)
    assert profile is not None
    assert profile.blocked_at == clock.now and profile.not_me_hash is None
    assert profile.telegram_chat_id is None and profile.push_subscriptions is None
    assert profile.email == NEW_CLEAN  # the address stays; the committee changes it
    # No one logs in: the right password is told it's blocked, a wrong one isn't.
    response = login(client, NEW)
    assert response.status_code == 403
    assert code(response) == "ACCOUNT_BLOCKED"
    assert login(client, OLD).status_code == 401
    wrong = client.post("/api/auth/login", json={"email": NEW, "password": "not the password"})
    assert wrong.status_code == 401
    client.post("/api/auth/magic-link", json={"email": NEW})
    sent = gotrue.last_email()
    by_link = client.post(
        "/api/auth/verify", json={"type": "magiclink", "token_hash": sent.token_hash}
    )
    assert by_link.status_code == 403
    assert code(by_link) == "ACCOUNT_BLOCKED"
    # A session from right now is refused too.
    assert client.get("/api/me", headers=bearer(dana.user_id)).status_code == 401
    # The link is used up.
    again = not_me(client, token)
    assert again.status_code == 400
    assert code(again) == "INVALID_LINK"
    # The audit log, the security events, the building's admins and the system admin.
    entry = db.scalars(sa.select(AuditLog).where(AuditLog.action == "profile.block")).one()
    assert entry.entity_id == str(dana.user_id) and entry.actor_id is None
    kinds = db.scalars(sa.select(SecurityEvent.kind).where(SecurityEvent.user_id == dana.user_id))
    assert "account_blocked" in list(kinds)
    told = {
        (row.recipient_id, row.kind): row.content for row in db.scalars(sa.select(Notification))
    }
    assert told[(admin.user_id, "member_blocked")] == {"name": dana.full_name}
    assert told[(system.user_id, "security_alert")] == {"alert": "account_blocked", "n": 1}
    assert blocked(client, admin)[dana.full_name] is True


def test_nothing_is_sent_to_a_blocked_account(
    client: TestClient, db: Session, mailer: FakeMailer, clock: Clock, dana: Profile
) -> None:
    """Not even by email: the address may not be the resident's."""
    assert not_me(client, changed_by_codes(client, mailer, dana)).status_code == 204
    sent = len(mailer.sent)
    db.expire_all()
    notifications.notify(db, dana.user_id, "data_exported", {}, building_id=None, now=clock.now)
    db.commit()
    notifications.send_pending(db, clock.now)
    row = db.scalars(sa.select(Notification).where(Notification.kind == "data_exported")).one()
    assert row.delivery == {"state": "done"}
    assert len(mailer.sent) == sent


def test_the_admins_link_opens_a_blocked_account(
    client: TestClient,
    db: Session,
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
    admin: Profile,
    dana: Profile,
) -> None:
    """The committee met Dana, and the address was really hers: it stays."""
    assert not_me(client, changed_by_codes(client, mailer, dana)).status_code == 204
    token = token_of(make_link(client, admin, dana))
    assert (
        client.post("/api/email-change/code", json={"token": token, "email": NEW}).status_code
        == 202
    )
    sent = len(mailer.sent)
    body = {"token": token, "email": NEW, "code": code_sent_to(mailer, NEW_CLEAN)}
    assert client.post("/api/email-change", json=body).status_code == 204

    db.expire_all()
    profile = db.get(Profile, dana.user_id)
    assert profile is not None and profile.blocked_at is None and profile.email == NEW_CLEAN
    assert len(mailer.sent) == sent  # nothing changed to tell about
    assert login(client, NEW).status_code == 200
    assert blocked(client, admin)[dana.full_name] is False
    entry = db.scalars(sa.select(AuditLog).where(AuditLog.action == "profile.unblock")).one()
    assert entry.change == {"via": "admin_link"}


def test_the_admins_link_with_a_new_address_gives_no_not_me(
    client: TestClient, db: Session, mailer: FakeMailer, admin: Profile, dana: Profile
) -> None:
    """Whoever changed the address to NEW can't block the account again: the committee
    met the resident."""
    assert not_me(client, changed_by_codes(client, mailer, dana)).status_code == 204
    token = token_of(make_link(client, admin, dana))
    client.post("/api/email-change/code", json={"token": token, "email": THIRD})
    body = {"token": token, "email": THIRD, "code": code_sent_to(mailer, THIRD)}
    assert client.post("/api/email-change", json=body).status_code == 204

    db.expire_all()
    profile = db.get(Profile, dana.user_id)
    assert profile is not None and profile.blocked_at is None and profile.not_me_hash is None
    notice = [email.text for to, email in mailer.sent if to == NEW_CLEAN][-1]
    assert "/not-me#" not in notice
    assert login(client, THIRD).status_code == 200


def test_not_me_lasts_7_days_and_a_later_change_replaces_it(
    client: TestClient, db: Session, mailer: FakeMailer, clock: Clock, admin: Profile, dana: Profile
) -> None:
    first = changed_by_codes(client, mailer, dana)
    token = token_of(make_link(client, admin, dana))
    client.post("/api/email-change/code", json={"token": token, "email": THIRD})
    body = {"token": token, "email": THIRD, "code": code_sent_to(mailer, THIRD)}
    assert client.post("/api/email-change", json=body).status_code == 204
    assert not_me(client, first).status_code == 400
    second = not_me_token(mailer, NEW_CLEAN)
    clock.now += email_change.NOT_ME_LIFETIME
    assert not_me(client, second).status_code == 400
    clock.now -= timedelta(minutes=10)
    assert not_me(client, second).status_code == 204
