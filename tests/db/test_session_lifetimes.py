# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Session lifetimes (design review DR-15, open issue 21).

A session ends 30 days after login; an admin route needs a two-factor code from the last
2 hours; a message to the whole building, appointing an admin and removing a resident
need one from the last 5 minutes. Token times are real times, so these tests sign tokens
relative to ``time.time()``, whatever the ``clock`` fixture says.
"""

import time
import uuid

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.auth.tokens import FRESH_MFA_SECONDS, MFA_SECONDS, SESSION_SECONDS
from app.models import Building, Notification, Profile, Role
from app.models.enums import MemberRole, MemberStatus
from app.services.accounts import alias_of
from tests.auth_helpers import bearer, login_amr
from tests.db.conftest import make_member, make_profile
from tests.fake_gotrue import TOTP_CODE, FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

PASSWORD = "correct horse battery"


def code(response: httpx.Response) -> str:
    return response.json()["code"]


def signed(user_id: uuid.UUID, *, login_ago: int = 60, mfa_ago: int | None = None) -> dict:
    """A token of a session that logged in ``login_ago`` seconds ago; with ``mfa_ago``,
    its last two-factor code was that long ago (aal2)."""
    now = int(time.time())
    if mfa_ago is None:
        return bearer(user_id, amr=login_amr("aal1", now - login_ago))
    amr = login_amr("aal2", now - login_ago, mfa_at=now - mfa_ago)
    return bearer(user_id, aal="aal2", amr=amr)


@pytest.fixture
def member(db: Session, building: Building, resident: Profile) -> Profile:
    make_member(db, building, resident)
    return resident


@pytest.fixture
def admin(db: Session, building: Building) -> Profile:
    profile = make_profile(db, "admin@example.org", "ועד הבית")
    make_member(db, building, profile, role=MemberRole.BUILDING_ADMIN)
    return profile


@pytest.fixture
def system_admin(db: Session) -> Profile:
    profile = make_profile(db, "system@example.org", "מנהל המערכת")
    profile.is_system_admin = True
    db.commit()
    return profile


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


# --- 30 days after login -------------------------------------------------------------


def test_a_session_ends_30_days_after_login(client: TestClient, member: Profile) -> None:
    almost = signed(member.user_id, login_ago=SESSION_SECONDS - 60)
    assert client.get("/api/me", headers=almost).status_code == 200
    over = signed(member.user_id, login_ago=SESSION_SECONDS + 60)
    response = client.get("/api/me", headers=over)
    assert (response.status_code, code(response)) == (401, "SESSION_EXPIRED")
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_admins_too(client: TestClient, admin: Profile) -> None:
    over = signed(admin.user_id, login_ago=SESSION_SECONDS + 60, mfa_ago=60)
    assert code(client.get("/api/admin/members", headers=over)) == "SESSION_EXPIRED"


def test_logging_out_still_clears_an_expired_session(client: TestClient, member: Profile) -> None:
    over = signed(member.user_id, login_ago=SESSION_SECONDS + 60)
    response = client.post("/api/auth/logout", json={"scope": "local"}, headers=over)
    assert response.status_code == 204


def test_a_refresh_past_30_days_ends_the_session(
    client: TestClient, db: Session, gotrue: FakeGoTrue, resident: Profile
) -> None:
    user = FakeUser(str(resident.user_id), alias_of(resident), PASSWORD, confirmed=True)
    gotrue.users[user.id] = user
    login = client.post("/api/auth/login", json={"email": resident.email, "password": PASSWORD})
    refresh = login.json()["refresh_token"]

    response = client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert response.status_code == 200  # a young session refreshes
    refresh = response.json()["refresh_token"]

    # The same session, 30 days on: Supabase still refreshes it, the server doesn't.
    old = int(time.time()) - SESSION_SECONDS - 60
    gotrue.sessions[refresh] = ("aal1", login_amr("aal1", old))
    gotrue.calls.clear()
    response = client.post("/api/auth/refresh", json={"refresh_token": refresh})
    assert (response.status_code, code(response)) == (401, "SESSION_EXPIRED")
    assert "/logout" in gotrue.paths()  # and its refresh token is ended at Supabase


def test_a_refresh_with_cookies_clears_them(
    client: TestClient, gotrue: FakeGoTrue, resident: Profile
) -> None:
    user = FakeUser(str(resident.user_id), alias_of(resident), PASSWORD, confirmed=True)
    gotrue.users[user.id] = user
    login = client.post("/api/auth/login", json={"email": resident.email, "password": PASSWORD})
    refresh = login.json()["refresh_token"]
    gotrue.sessions[refresh] = ("aal1", login_amr("aal1", int(time.time()) - SESSION_SECONDS - 60))
    response = client.post(
        "/api/auth/refresh",
        json={"refresh_token": refresh},
        headers={"X-Session": "cookie", "Sec-Fetch-Site": "same-origin"},
    )
    assert code(response) == "SESSION_EXPIRED"
    cleared = response.headers.get_list("set-cookie")
    assert any(c.startswith("valet_access=") and "Max-Age=0" in c for c in cleared)


# --- an admin's code counts for 2 hours ------------------------------------------------


def test_an_admin_code_counts_for_two_hours(client: TestClient, admin: Profile) -> None:
    fresh = signed(admin.user_id, login_ago=4 * 3600, mfa_ago=MFA_SECONDS - 60)
    assert client.get("/api/admin/members", headers=fresh).status_code == 200
    assert client.get("/api/me", headers=fresh).json()["mfa_stale"] is False

    stale = signed(admin.user_id, login_ago=4 * 3600, mfa_ago=MFA_SECONDS + 60)
    response = client.get("/api/admin/members", headers=stale)
    assert (response.status_code, code(response)) == (403, "MFA_STALE")
    me = client.get("/api/me", headers=stale).json()
    assert (me["aal"], me["mfa_stale"]) == ("aal2", True)


def test_a_stale_code_still_works_as_a_resident(
    client: TestClient, db: Session, building: Building, admin: Profile
) -> None:
    """Only admin routes age it (issue 21); resident routes need aal2 alone (issue 16)."""
    stale = signed(admin.user_id, mfa_ago=MFA_SECONDS + 60)
    assert client.get("/api/bookings", headers=stale).status_code == 200


def test_aal2_without_a_code_time_counts_as_stale(client: TestClient, admin: Profile) -> None:
    password_only = bearer(admin.user_id, aal="aal2", amr=login_amr("aal1", int(time.time())))
    assert code(client.get("/api/admin/members", headers=password_only)) == "MFA_STALE"


def test_without_two_factor_it_is_still_mfa_required(client: TestClient, admin: Profile) -> None:
    assert code(client.get("/api/admin/members", headers=signed(admin.user_id))) == "MFA_REQUIRED"


def test_the_system_admin_too(client: TestClient, system_admin: Profile) -> None:
    stale = signed(system_admin.user_id, mfa_ago=MFA_SECONDS + 60)
    assert code(client.get("/api/system/buildings", headers=stale)) == "MFA_STALE"
    fresh = signed(system_admin.user_id, mfa_ago=60)
    assert client.get("/api/system/buildings", headers=fresh).status_code == 200


def test_a_new_code_renews_it(client: TestClient, gotrue: FakeGoTrue, admin: Profile) -> None:
    """Checking a code again moves the two-factor time and keeps the login time."""
    factor = {"id": str(uuid.uuid4()), "factor_type": "totp", "status": "verified"}
    user = FakeUser(str(admin.user_id), alias_of(admin), PASSWORD, confirmed=True)
    user.factors.append(factor)
    gotrue.users[user.id] = user
    stale = signed(admin.user_id, login_ago=5 * 3600, mfa_ago=MFA_SECONDS + 60)
    response = client.post(
        "/api/auth/mfa/verify", json={"factor_id": factor["id"], "code": TOTP_CODE}, headers=stale
    )
    assert response.status_code == 200
    renewed = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert client.get("/api/admin/members", headers=renewed).status_code == 200
    message = {"text": "שטיפת חניות ביום ב׳"}
    assert client.post("/api/admin/messages", json=message, headers=renewed).status_code == 200


# --- a code from the last 5 minutes ----------------------------------------------------

AFTER_FIVE = FRESH_MFA_SECONDS + 60


def notifications(db: Session) -> int:
    return db.scalar(sa.select(sa.func.count()).select_from(Notification))


def test_a_message_to_the_whole_building(
    client: TestClient, db: Session, admin: Profile, member: Profile
) -> None:
    body = {"text": "שטיפת חניות ביום ב׳"}
    older = signed(admin.user_id, mfa_ago=AFTER_FIVE)
    response = client.post("/api/admin/messages", json=body, headers=older)
    assert (response.status_code, code(response)) == (403, "MFA_FRESH_REQUIRED")
    assert notifications(db) == 0
    # To one resident, a code within 2 hours is enough.
    one = body | {"user_id": str(member.user_id)}
    assert client.post("/api/admin/messages", json=one, headers=older).status_code == 200
    fresh = signed(admin.user_id, mfa_ago=60)
    response = client.post("/api/admin/messages", json=body, headers=fresh)
    assert response.json() == {"sent_to": 1}


def role_status(db: Session, building: Building, person: Profile) -> tuple[str, str]:
    db.expire_all()
    role = db.scalar(
        sa.select(Role).where(Role.user_id == person.user_id, Role.building_id == building.id)
    )
    return role.status, role.role


def test_removing_a_resident(
    client: TestClient, db: Session, building: Building, admin: Profile, member: Profile
) -> None:
    path = f"/api/admin/members/{member.user_id}/left"
    response = client.post(path, headers=signed(admin.user_id, mfa_ago=AFTER_FIVE))
    assert (response.status_code, code(response)) == (403, "MFA_FRESH_REQUIRED")
    assert role_status(db, building, member)[0] == MemberStatus.ACTIVE
    assert client.post(path, headers=signed(admin.user_id, mfa_ago=60)).status_code == 204
    assert role_status(db, building, member)[0] == MemberStatus.LEFT


def test_suspending_needs_no_new_code(
    client: TestClient, db: Session, building: Building, admin: Profile, member: Profile
) -> None:
    path = f"/api/admin/members/{member.user_id}/suspend"
    assert client.post(path, headers=signed(admin.user_id, mfa_ago=AFTER_FIVE)).status_code == 204


def test_appointing_a_building_admin(
    client: TestClient, db: Session, building: Building, admin: Profile, member: Profile
) -> None:
    path = f"/api/admin/members/{member.user_id}/make_admin"
    response = client.post(path, headers=signed(admin.user_id, mfa_ago=AFTER_FIVE))
    assert code(response) == "MFA_FRESH_REQUIRED"
    assert role_status(db, building, member)[1] == MemberRole.RESIDENT
    assert client.post(path, headers=signed(admin.user_id, mfa_ago=60)).status_code == 204
    assert role_status(db, building, member)[1] == MemberRole.BUILDING_ADMIN


def test_the_system_admin_appointing_an_admin(
    client: TestClient, db: Session, building: Building, system_admin: Profile
) -> None:
    path = f"/api/system/buildings/{building.id}/admins"
    older = signed(system_admin.user_id, mfa_ago=AFTER_FIVE)
    # Before the email is looked up, so it doesn't tell whether an account exists.
    response = client.post(path, json={"email": "nobody@example.org"}, headers=older)
    assert (response.status_code, code(response)) == (403, "MFA_FRESH_REQUIRED")
    fresh = signed(system_admin.user_id, mfa_ago=60)
    response = client.post(path, json={"email": "nobody@example.org"}, headers=fresh)
    assert code(response) == "ACCOUNT_NOT_FOUND"
