# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Asking to join with no account (open issue 13, design 7.3 items 1-2).

Nothing is stored until the email code comes back, and no account exists until an admin
approves. Supabase Auth is the in-memory fake from tests/fake_gotrue.py.
"""

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue, get_gotrue_factory
from app.mail.sender import get_mailer
from app.models import Building, JoinRequest, Profile, Role, Spot
from app.models.enums import MemberRole, MemberStatus
from app.services import deletion, join_requests, retention
from app.services.accounts import alias_of
from app.services.spots import residents_of
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import kinds
from tests.fake_gotrue import FakeGoTrue, FakeUser
from tests.fake_mail import FakeMailer

pytestmark = pytest.mark.db

EMAIL = "Noa.Levi@Example.org"
CLEAN = "noa.levi@example.org"
CONTACT = {"full_name": "נועה לוי", "phone": "050-123-4567"}


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    app.dependency_overrides[get_gotrue_factory] = lambda: lambda: fake.client
    return fake


@pytest.fixture
def mailer(app: FastAPI) -> FakeMailer:
    fake = FakeMailer()
    app.dependency_overrides[get_mailer] = lambda: fake
    return fake


@pytest.fixture
def admin(db: Session, building: Building) -> Profile:
    profile = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, profile, role=MemberRole.BUILDING_ADMIN)
    return profile


@pytest.fixture
def as_admin(admin: Profile) -> dict[str, str]:
    return bearer(admin.user_id, aal="aal2")


def code(response: httpx.Response) -> str:
    return response.json()["code"]


def stored(db: Session) -> list[JoinRequest]:
    db.expire_all()
    return list(db.scalars(sa.select(JoinRequest)))


def ask_for_code(client: TestClient, email: str = EMAIL) -> httpx.Response:
    return client.post("/api/join-requests/code", json={"email": email})


def mailed_code(mailer: FakeMailer) -> str:
    _, email = mailer.sent[-1]
    match = re.search(r"\b(\d{6})\b", email.text)
    assert match is not None
    return match.group(1)


def submit(
    client: TestClient, building: Building, the_code: str, *, email: str = EMAIL, **extra: object
) -> httpx.Response:
    body = {
        "email": email,
        "code": the_code,
        "join_code": building.join_code,
        "spots": ["12"],
        "privacy_version": 1,
        "adult": True,
        **CONTACT,
        **extra,
    }
    return client.post("/api/join-requests", json=body)


@pytest.fixture
def sent(
    client: TestClient,
    db: Session,
    building: Building,
    spots: list[Spot],
    admin: Profile,
    mailer: FakeMailer,
    gotrue: FakeGoTrue,
    clock: Clock,
) -> JoinRequest:
    """A request that was sent: the code asked for, then given back with the details."""
    assert ask_for_code(client).status_code == 202
    assert submit(client, building, mailed_code(mailer)).status_code == 201
    mailer.sent.clear()
    [request] = stored(db)
    db.expunge(request)
    return request


def answer(client: TestClient, headers: dict[str, str], request_id: object, action: str):
    return client.post(f"/api/admin/members/{request_id}/{action}", headers=headers)


def spot(spots: list[Spot], number: str) -> Spot:
    return next(s for s in spots if s.number == number)


def held(db: Session, spots: list[Spot], number: str) -> set:
    db.expire_all()
    return residents_of(db.get_one(Spot, spot(spots, number).id))


# --- the building code, with no login -----------------------------------------------------


def test_the_building_code_shows_the_name_and_spots_with_no_login(
    client: TestClient, building: Building, spots: list[Spot]
) -> None:
    response = client.post("/api/join-requests/check", json={"join_code": building.join_code})
    assert response.status_code == 200
    assert response.json() == {"building_name": "Test building", "spots": ["7", "12", "15"]}


def test_wrong_building_codes_are_limited_per_address(
    client: TestClient, building: Building, clock: Clock
) -> None:
    for attempt in range(20):
        wrong = client.post("/api/join-requests/check", json={"join_code": f"NOPE{attempt}"})
        assert code(wrong) == "INVALID_JOIN_CODE"
    right = client.post("/api/join-requests/check", json={"join_code": building.join_code})
    assert right.status_code == 429


# --- the email code ------------------------------------------------------------------------


def test_the_code_is_emailed_and_nothing_is_stored(
    client: TestClient, db: Session, mailer: FakeMailer, clock: Clock
) -> None:
    assert ask_for_code(client).status_code == 202
    [(to, _)] = mailer.sent
    assert to == CLEAN
    assert mailed_code(mailer) == join_requests.email_code(CLEAN, clock.now)
    assert stored(db) == []
    assert list(db.scalars(sa.select(Profile))) == []


def test_an_email_with_an_account_gets_a_login_link_and_no_code(
    client: TestClient, db: Session, mailer: FakeMailer, clock: Clock
) -> None:
    make_profile(db, CLEAN)
    assert ask_for_code(client).status_code == 202  # the same answer
    [(_, email)] = mailer.sent
    assert "/login" in email.text
    assert join_requests.email_code(CLEAN, clock.now) not in email.text


def test_the_code_differs_by_email_and_by_window(clock: Clock) -> None:
    now = clock.now
    assert join_requests.email_code(CLEAN, now) == join_requests.email_code(EMAIL.lower(), now)
    assert join_requests.email_code(CLEAN, now) != join_requests.email_code("a@example.org", now)
    later = now + join_requests.CODE_WINDOW
    assert join_requests.email_code(CLEAN, now) != join_requests.email_code(CLEAN, later)


def test_a_code_lasts_into_the_next_window_only(
    client: TestClient,
    db: Session,
    building: Building,
    spots: list[Spot],
    admin: Profile,
    clock: Clock,
) -> None:
    old = join_requests.email_code(CLEAN, clock.now - 2 * join_requests.CODE_WINDOW)
    assert code(submit(client, building, old)) == "INVALID_LINK"
    recent = join_requests.email_code(CLEAN, clock.now - join_requests.CODE_WINDOW)
    assert submit(client, building, recent).status_code == 201


def test_a_wrong_code_stores_nothing(
    client: TestClient, db: Session, building: Building, spots: list[Spot], clock: Clock
) -> None:
    right = join_requests.email_code(CLEAN, clock.now)
    wrong = f"{(int(right) + 1) % 1_000_000:06d}"
    response = submit(client, building, wrong)
    assert (response.status_code, code(response)) == (400, "INVALID_LINK")
    assert stored(db) == []


def test_five_wrong_codes_block_that_email_for_an_hour(
    client: TestClient, db: Session, building: Building, spots: list[Spot], clock: Clock
) -> None:
    """Five guesses at a 6-digit code: one chance in 200,000."""
    right = join_requests.email_code(CLEAN, clock.now)
    wrong = f"{(int(right) + 1) % 1_000_000:06d}"
    for _ in range(5):
        assert code(submit(client, building, wrong)) == "INVALID_LINK"
    assert submit(client, building, right).status_code == 429
    clock.now += timedelta(hours=1, minutes=1)
    later = join_requests.email_code(CLEAN, clock.now)
    assert submit(client, building, later).status_code == 201


def test_a_wrong_building_code_with_a_right_email_code(
    client: TestClient, db: Session, building: Building, clock: Clock
) -> None:
    right = join_requests.email_code(CLEAN, clock.now)
    response = submit(client, building, right, join_code="NOPE")
    assert code(response) == "INVALID_JOIN_CODE"
    assert stored(db) == []


# --- the request -----------------------------------------------------------------------------


def test_the_request_is_stored_encrypted_and_admins_are_told(
    client: TestClient, db: Session, sent: JoinRequest, admin: Profile, spots: list[Spot]
) -> None:
    assert sent.email == CLEAN
    assert sent.full_name == CONTACT["full_name"]
    assert sent.requested_spots == [str(spot(spots, "12").id)]
    assert sent.adult_confirmed_at is not None
    raw = db.execute(sa.text("SELECT email_enc, full_name_enc, phone_enc FROM join_requests"))
    for value in raw.one():
        assert CLEAN.encode() not in value
        assert CONTACT["full_name"].encode() not in value
    assert "join_request" in kinds(client, admin)
    assert list(db.scalars(sa.select(Profile).where(Profile.email_hash == sent.email_hash))) == []


def test_sending_again_replaces_the_request(
    client: TestClient, db: Session, sent: JoinRequest, building: Building, clock: Clock
) -> None:
    again = join_requests.email_code(CLEAN, clock.now)
    response = submit(client, building, again, spots=[], full_name="נועה כהן")
    assert response.status_code == 201
    [request] = stored(db)
    assert (request.id, request.full_name, request.requested_spots) == (sent.id, "נועה כהן", None)


def test_an_email_with_an_account_is_sent_to_the_app(
    client: TestClient, db: Session, building: Building, clock: Clock
) -> None:
    make_profile(db, CLEAN)
    response = submit(client, building, join_requests.email_code(CLEAN, clock.now))
    assert (response.status_code, code(response)) == (409, "ACCOUNT_EXISTS")
    assert stored(db) == []


def test_an_adult_is_required(
    client: TestClient, db: Session, building: Building, clock: Clock
) -> None:
    right = join_requests.email_code(CLEAN, clock.now)
    response = submit(client, building, right, adult=False)
    assert code(response) == "ADULT_REQUIRED"
    assert stored(db) == []


def test_an_unknown_spot_is_refused(
    client: TestClient, db: Session, building: Building, spots: list[Spot], clock: Clock
) -> None:
    right = join_requests.email_code(CLEAN, clock.now)
    assert submit(client, building, right, spots=["99"]).status_code == 400
    assert stored(db) == []


# --- the admin's side ------------------------------------------------------------------------


def test_the_admin_sees_the_request_as_a_pending_member(
    client: TestClient, sent: JoinRequest, as_admin: dict[str, str]
) -> None:
    members = client.get("/api/admin/members", headers=as_admin).json()
    assert members[0] == {
        "user_id": str(sent.id),
        "full_name": CONTACT["full_name"],
        "phone": "0501234567",
        "role": "resident",
        "status": "pending",
        "spots": ["12"],
        "status_changed_at": members[0]["status_changed_at"],
        "blocked": False,
    }
    dashboard = client.get("/api/admin/dashboard", headers=as_admin).json()
    assert dashboard["pending_members"] == 1


def test_another_buildings_admin_cannot_see_or_answer_it(
    client: TestClient, db: Session, sent: JoinRequest
) -> None:
    other = Building(name="Other", join_code="other123")
    db.add(other)
    db.commit()
    stranger = make_profile(db, "other-admin@example.org")
    make_member(db, other, stranger, role=MemberRole.BUILDING_ADMIN)
    headers = bearer(stranger.user_id, aal="aal2")
    listed = client.get("/api/admin/members", headers=headers).json()
    assert [member["user_id"] for member in listed] == [str(stranger.user_id)]
    assert answer(client, headers, sent.id, "approve").status_code == 404
    assert len(stored(db)) == 1


def test_approving_makes_an_active_account_with_the_spots(
    client: TestClient,
    db: Session,
    sent: JoinRequest,
    spots: list[Spot],
    as_admin: dict[str, str],
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
) -> None:
    assert answer(client, as_admin, sent.id, "approve").status_code == 204
    assert stored(db) == []
    profile = db.get_one(Profile, sent.id)
    assert (profile.email, profile.full_name, profile.phone) == (
        CLEAN,
        CONTACT["full_name"],
        "0501234567",
    )
    assert profile.privacy_version == 1
    assert profile.adult_confirmed_at == sent.adult_confirmed_at
    role = db.scalar(sa.select(Role).where(Role.user_id == sent.id))
    assert role is not None and role.status == MemberStatus.ACTIVE
    assert sent.id in held(db, spots, "12")

    user = gotrue.users[str(sent.id)]
    assert (user.email, user.confirmed, user.password) == (alias_of(profile), True, None)

    [(to, email)] = mailer.sent
    assert to == CLEAN
    link = re.search(r"https?://\S+/auth/confirm\?\S+", email.text)
    assert link is not None
    query = parse_qs(urlparse(link.group(0)).query)
    assert query["type"] == ["recovery"]
    assert [made.token_hash for made in gotrue.links] == query["token_hash"]
    assert "/login" in email.text


def test_without_a_password_link_the_welcome_email_points_to_login(
    client: TestClient,
    db: Session,
    sent: JoinRequest,
    as_admin: dict[str, str],
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
) -> None:
    gotrue.fail["/admin/generate_link"] = (500, "unexpected_failure")
    assert answer(client, as_admin, sent.id, "approve").status_code == 204
    [(_, email)] = mailer.sent
    assert "/auth/confirm" not in email.text
    assert "/login" in email.text


def test_when_supabase_auth_fails_nothing_changes(
    client: TestClient,
    db: Session,
    sent: JoinRequest,
    spots: list[Spot],
    as_admin: dict[str, str],
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
) -> None:
    gotrue.down = True
    response = answer(client, as_admin, sent.id, "approve")
    assert (response.status_code, code(response)) == (503, "SERVICE_UNAVAILABLE")
    assert len(stored(db)) == 1
    assert db.get(Profile, sent.id) is None
    assert held(db, spots, "12") == set()
    assert mailer.sent == []


def test_an_account_made_since_joins_instead(
    client: TestClient,
    db: Session,
    sent: JoinRequest,
    spots: list[Spot],
    building: Building,
    as_admin: dict[str, str],
    gotrue: FakeGoTrue,
) -> None:
    """An invite to another building, say, made an account for the same email."""
    existing = make_profile(db, CLEAN, name="שם ישן")
    assert answer(client, as_admin, sent.id, "approve").status_code == 204
    assert stored(db) == []
    assert db.get(Profile, sent.id) is None
    role = db.scalar(sa.select(Role).where(Role.user_id == existing.user_id))
    assert role is not None and role.status == MemberStatus.ACTIVE
    assert existing.user_id in held(db, spots, "12")
    db.expire_all()
    assert db.get_one(Profile, existing.user_id).full_name == CONTACT["full_name"]
    assert gotrue.users == {}  # no new auth user
    assert "member_approved" in kinds(client, existing)


def test_an_account_already_in_the_building_just_closes_the_request(
    client: TestClient,
    db: Session,
    sent: JoinRequest,
    spots: list[Spot],
    building: Building,
    as_admin: dict[str, str],
    mailer: FakeMailer,
) -> None:
    existing = make_profile(db, CLEAN)
    make_member(db, building, existing, status=MemberStatus.SUSPENDED)
    assert answer(client, as_admin, sent.id, "approve").status_code == 204
    assert stored(db) == []
    db.expire_all()
    role = db.scalar(sa.select(Role).where(Role.user_id == existing.user_id))
    assert role is not None and role.status == MemberStatus.SUSPENDED  # unchanged
    assert held(db, spots, "12") == set()
    assert mailer.sent == []


def test_rejecting_deletes_the_request_and_tells_the_person(
    client: TestClient,
    db: Session,
    sent: JoinRequest,
    as_admin: dict[str, str],
    gotrue: FakeGoTrue,
    mailer: FakeMailer,
) -> None:
    assert answer(client, as_admin, sent.id, "reject").status_code == 204
    assert stored(db) == []
    assert db.get(Profile, sent.id) is None
    assert gotrue.users == {}
    [(to, email)] = mailer.sent
    assert to == CLEAN
    assert "Test building" in email.subject


@pytest.mark.parametrize("action", ["suspend", "make_admin"])
def test_other_actions_do_not_fit_a_request(
    client: TestClient, db: Session, sent: JoinRequest, as_admin: dict[str, str], action: str
) -> None:
    response = answer(client, as_admin, sent.id, action)
    assert (response.status_code, code(response)) == (409, "INVALID_STATUS_CHANGE")
    assert len(stored(db)) == 1


# --- how long it stays --------------------------------------------------------------------


def test_an_unanswered_request_goes_after_30_days(
    db: Session, sent: JoinRequest, clock: Clock
) -> None:
    retention.purge(db, clock.now + timedelta(days=29))
    assert len(stored(db)) == 1
    retention.purge(db, clock.now + timedelta(days=30, minutes=1))
    assert stored(db) == []


def test_deleting_the_account_deletes_its_requests(
    db: Session, sent: JoinRequest, gotrue: FakeGoTrue, clock: Clock
) -> None:
    """A request sent before an invite made an account for the same email."""
    profile = make_profile(db, CLEAN)
    key = str(profile.user_id)
    gotrue.users[key] = FakeUser(key, alias_of(profile), "x" * 10, confirmed=True)
    deletion.delete_account(db, profile.user_id, has_mfa=False, gotrue=gotrue.client, now=clock.now)
    assert stored(db) == []
