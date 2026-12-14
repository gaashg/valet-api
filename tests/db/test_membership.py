# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Joining a building, invites and admin approval (design 7.2, 7.3, 8.7; tasks cycle 2)."""

import threading
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.mail.sender import get_mailer
from app.models import AuditLog, Availability, Booking, Building, Invite, Profile, Role, Spot
from app.models.enums import BookingStatus, InviteKind, MemberRole, MemberStatus
from app.services.members import Contact, accept_invite, hash_token
from app.services.spots import assign, residents_of
from app.timeslots import Interval, utc_now
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, Clock, emails_counted, make_member, make_profile
from tests.db.notify_helpers import free, kinds
from tests.fake_mail import FakeMailer

pytestmark = pytest.mark.db

CONTACT = {"full_name": "נועה לוי", "phone": "050-123-4567"}


def code(response: httpx.Response) -> str:
    return response.json()["code"]


def spot(spots: list[Spot], number: str) -> Spot:
    return next(s for s in spots if s.number == number)


def held(db: Session, spots: list[Spot], number: str) -> set:
    db.expire_all()
    return residents_of(db.get_one(Spot, spot(spots, number).id))


def role_of(db: Session, building: Building, profile: Profile) -> Role | None:
    db.expire_all()
    return db.scalar(
        sa.select(Role).where(Role.building_id == building.id, Role.user_id == profile.user_id)
    )


def join_asking_for(
    client: TestClient, building: Building, profile: Profile, numbers: list[str]
) -> None:
    body = {"join_code": building.join_code, "spots": numbers, **CONTACT}
    response = client.post("/api/join", json=body, headers=bearer(profile.user_id))
    assert response.status_code == 201


def status_of(db: Session, building: Building, profile: Profile) -> MemberStatus | None:
    db.expire_all()
    role = db.scalar(
        sa.select(Role).where(Role.building_id == building.id, Role.user_id == profile.user_id)
    )
    return None if role is None else role.status


def give_spot(db: Session, spots: list[Spot], number: str, profile: Profile) -> None:
    assign(spot(spots, number), profile.user_id, LONG_AGO)
    db.commit()


@pytest.fixture
def admin(db: Session, building: Building) -> Profile:
    profile = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, profile, role=MemberRole.BUILDING_ADMIN)
    return profile


@pytest.fixture
def as_admin(admin: Profile) -> dict[str, str]:
    return bearer(admin.user_id, aal="aal2")


@pytest.fixture
def mailer(app: FastAPI) -> FakeMailer:
    fake = FakeMailer()
    app.dependency_overrides[get_mailer] = lambda: fake
    return fake


# --- join with the building code ------------------------------------------------------


def test_check_code_lists_spots_any_case(
    client: TestClient, resident: Profile, building: Building, spots: list[Spot]
) -> None:
    body = {"join_code": f"  {building.join_code.swapcase()} "}
    response = client.post("/api/join/check", json=body, headers=bearer(resident.user_id))
    assert response.status_code == 200
    assert response.json() == {"building_name": "Test building", "spots": ["7", "12", "15"]}


def test_wrong_code(client: TestClient, resident: Profile, building: Building) -> None:
    headers = bearer(resident.user_id)
    response = client.post("/api/join/check", json={"join_code": "NOPE"}, headers=headers)
    assert (response.status_code, code(response)) == (400, "INVALID_JOIN_CODE")
    response = client.post("/api/join", json={"join_code": "NOPE", **CONTACT}, headers=headers)
    assert code(response) == "INVALID_JOIN_CODE"


def test_wrong_codes_are_limited_per_person(
    client: TestClient, db: Session, resident: Profile, building: Building, clock: Clock
) -> None:
    """Guessing codes would reveal buildings' names and spot numbers (design 6.2)."""
    headers = bearer(resident.user_id)
    for attempt in range(10):
        route = "/api/join/check" if attempt % 2 else "/api/join"
        body = {"join_code": f"WRONG{attempt}", **CONTACT}
        assert code(client.post(route, json=body, headers=headers)) == "INVALID_JOIN_CODE"
    right = {"join_code": building.join_code}
    blocked = client.post("/api/join/check", json=right, headers=headers)
    assert (blocked.status_code, code(blocked)) == (429, "RATE_LIMITED")
    assert int(blocked.headers["Retry-After"]) > 0

    # Someone else isn't affected, and the person can try again after the hour.
    other = make_profile(db, "other@example.org")
    assert (
        client.post("/api/join/check", json=right, headers=bearer(other.user_id)).status_code == 200
    )
    clock.now += timedelta(hours=1)
    assert client.post("/api/join/check", json=right, headers=headers).status_code == 200


def test_right_codes_are_not_counted(
    client: TestClient, resident: Profile, building: Building
) -> None:
    headers = bearer(resident.user_id)
    for _ in range(12):
        body = {"join_code": building.join_code}
        assert client.post("/api/join/check", json=body, headers=headers).status_code == 200


def test_join_needs_login(client: TestClient, building: Building) -> None:
    response = client.post("/api/join", json={"join_code": building.join_code, **CONTACT})
    assert response.status_code == 401


def test_join_keeps_the_chosen_spot_on_the_request(
    client: TestClient, db: Session, resident: Profile, building: Building, spots: list[Spot]
) -> None:
    """Open issue 4: the spot passes only when an admin approves."""
    body = {"join_code": building.join_code, "spots": ["12"], **CONTACT}
    response = client.post("/api/join", json=body, headers=bearer(resident.user_id))
    assert response.status_code == 201
    assert response.json()["status"] == "pending"
    assert response.json()["spots"] == ["12"]
    assert held(db, spots, "12") == set()
    role = role_of(db, building, resident)
    assert role is not None and role.requested_spots == [str(spot(spots, "12").id)]
    me = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert me["memberships"][0]["spots"] == ["12"]
    db.refresh(resident)
    assert (resident.full_name, resident.phone) == ("נועה לוי", "0501234567")
    [entry] = db.scalars(sa.select(AuditLog).where(AuditLog.action == "member.join")).all()
    assert entry.change == {"spots": ["12"]}


def test_pending_member_is_blocked_from_member_and_admin_routes(
    client: TestClient, resident: Profile, building: Building, spots: list[Spot]
) -> None:
    headers = bearer(resident.user_id, aal="aal2")
    client.post("/api/join", json={"join_code": building.join_code, **CONTACT}, headers=headers)
    response = client.get("/api/admin/members", headers=headers)
    assert (response.status_code, code(response)) == (403, "NOT_ACTIVE_MEMBER")


def test_join_without_a_spot(
    client: TestClient, resident: Profile, building: Building, spots: list[Spot]
) -> None:
    body = {"join_code": building.join_code, "spots": [], **CONTACT}
    response = client.post("/api/join", json=body, headers=bearer(resident.user_id))
    assert response.status_code == 201
    assert response.json()["spots"] == []


def test_unknown_or_inactive_spot_saves_nothing(
    client: TestClient, db: Session, resident: Profile, building: Building, spots: list[Spot]
) -> None:
    spot(spots, "15").is_active = False
    db.commit()
    for numbers in (["12", "99"], ["15"]):
        body = {"join_code": building.join_code, "spots": numbers, **CONTACT}
        response = client.post("/api/join", json=body, headers=bearer(resident.user_id))
        assert (response.status_code, code(response)) == (400, "SPOT_NOT_FOUND")
    assert status_of(db, building, resident) is None
    assert held(db, spots, "12") == set()


@pytest.mark.parametrize(
    ("field", "value"),
    [("phone", "abc"), ("phone", "12"), ("full_name", " א "), ("full_name", "")],
)
def test_contact_details_are_checked(
    client: TestClient, resident: Profile, building: Building, field: str, value: str
) -> None:
    body = {"join_code": building.join_code, **CONTACT, field: value}
    response = client.post("/api/join", json=body, headers=bearer(resident.user_id))
    assert response.status_code == 422
    assert response.json()["fields"] == [field]


def test_join_twice(client: TestClient, resident: Profile, building: Building) -> None:
    body = {"join_code": building.join_code, **CONTACT}
    client.post("/api/join", json=body, headers=bearer(resident.user_id))
    response = client.post("/api/join", json=body, headers=bearer(resident.user_id))
    assert (response.status_code, code(response)) == (409, "ALREADY_MEMBER")


def test_a_resident_who_left_may_join_again(
    client: TestClient, db: Session, resident: Profile, building: Building
) -> None:
    make_member(db, building, resident, status=MemberStatus.LEFT)
    body = {"join_code": building.join_code, **CONTACT}
    response = client.post("/api/join", json=body, headers=bearer(resident.user_id))
    assert response.status_code == 201
    assert status_of(db, building, resident) == MemberStatus.PENDING


# --- admin: members -------------------------------------------------------------------


def test_admin_lists_members_pending_first_without_email(
    client: TestClient,
    db: Session,
    admin: Profile,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    make_member(db, building, resident, status=MemberStatus.PENDING)
    role_of(db, building, resident).requested_spots = [str(spot(spots, "12").id)]
    db.commit()
    gone = make_profile(db, "gone@example.org")
    make_member(db, building, gone, status=MemberStatus.LEFT)
    response = client.get("/api/admin/members", headers=as_admin)
    assert response.status_code == 200
    rows = response.json()
    assert [r["user_id"] for r in rows] == [str(resident.user_id), str(admin.user_id)]
    assert rows[0]["full_name"] == "דנה כהן"
    assert rows[0]["phone"] == "+972541234567"
    assert rows[0]["spots"] == ["12"]
    assert "example.org" not in response.text


def test_admin_routes_need_an_admin_with_two_factor(
    client: TestClient, db: Session, admin: Profile, resident: Profile, building: Building
) -> None:
    make_member(db, building, resident)
    response = client.get("/api/admin/members", headers=bearer(resident.user_id, aal="aal2"))
    assert (response.status_code, code(response)) == (403, "FORBIDDEN")
    response = client.get("/api/admin/members", headers=bearer(admin.user_id))
    assert (response.status_code, code(response)) == (403, "MFA_REQUIRED")


def act(client: TestClient, headers: dict[str, str], profile: Profile, action: str):
    return client.post(f"/api/admin/members/{profile.user_id}/{action}", headers=headers)


def test_approve_then_suspend_then_approve_again(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
) -> None:
    make_member(db, building, resident, status=MemberStatus.PENDING)
    for action, status in [
        ("approve", MemberStatus.ACTIVE),
        ("suspend", MemberStatus.SUSPENDED),
        ("approve", MemberStatus.ACTIVE),
    ]:
        assert act(client, as_admin, resident, action).status_code == 204
        assert status_of(db, building, resident) == status
    actions = db.scalars(sa.select(AuditLog.action).order_by(AuditLog.id)).all()
    assert actions[-3:] == ["member.approve", "member.suspend", "member.approve"]


def test_approval_assigns_the_spots_asked_for(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    other = make_profile(db, "other@example.org")
    make_member(db, building, other)
    give_spot(db, spots, "12", other)
    join_asking_for(client, building, resident, ["7", "12"])
    assert held(db, spots, "7") == set()
    assert held(db, spots, "12") == {other.user_id}

    assert act(client, as_admin, resident, "approve").status_code == 204
    assert held(db, spots, "7") == {resident.user_id}
    assert held(db, spots, "12") == {other.user_id, resident.user_id}
    assert role_of(db, building, resident).requested_spots is None
    entry = db.scalars(
        sa.select(AuditLog).where(AuditLog.action == "member.approve").order_by(AuditLog.id)
    ).all()[-1]
    assert entry.change == {"spots": ["7", "12"]}


def test_approval_skips_a_spot_deleted_since_the_request(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    join_asking_for(client, building, resident, ["7", "15"])
    db.delete(db.get_one(Spot, spot(spots, "15").id))
    db.commit()
    assert act(client, as_admin, resident, "approve").status_code == 204
    assert held(db, spots, "7") == {resident.user_id}
    assert status_of(db, building, resident) == MemberStatus.ACTIVE


def test_reject_and_left_never_touch_the_spot_asked_for(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    other = make_profile(db, "other@example.org")
    make_member(db, building, other)
    give_spot(db, spots, "12", other)
    second = make_profile(db, "second@example.org")
    join_asking_for(client, building, resident, ["12"])
    join_asking_for(client, building, second, ["12"])

    assert act(client, as_admin, resident, "reject").status_code == 204
    assert act(client, as_admin, second, "left").status_code == 204
    assert held(db, spots, "12") == {other.user_id}
    assert role_of(db, building, second).requested_spots is None


def test_approved_member_gets_in(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
) -> None:
    make_member(db, building, resident, status=MemberStatus.PENDING)
    act(client, as_admin, resident, "approve")
    response = client.get("/api/me", headers=bearer(resident.user_id))
    assert response.json()["memberships"][0]["status"] == "active"


def test_left_unassigns_every_spot(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    make_member(db, building, resident)
    give_spot(db, spots, "7", resident)
    give_spot(db, spots, "12", resident)
    assert act(client, as_admin, resident, "left").status_code == 204
    assert status_of(db, building, resident) == MemberStatus.LEFT
    assert held(db, spots, "7") == held(db, spots, "12") == set()
    response = client.get("/api/admin/members", headers=as_admin)
    assert str(resident.user_id) not in response.text


def test_reject_removes_the_request(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    make_member(db, building, resident, status=MemberStatus.PENDING)
    give_spot(db, spots, "12", resident)
    assert act(client, as_admin, resident, "reject").status_code == 204
    assert status_of(db, building, resident) is None
    assert held(db, spots, "12") == set()
    body = {"join_code": building.join_code, **CONTACT}
    assert client.post("/api/join", json=body, headers=bearer(resident.user_id)).status_code == 201


def test_reject_forgets_the_contact_of_someone_with_no_other_building(
    client: TestClient,
    db: Session,
    clock: Clock,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
) -> None:
    """CR-13: the name and phone go at once; the account goes 30 days later."""
    make_member(db, building, resident, status=MemberStatus.PENDING)
    assert act(client, as_admin, resident, "reject").status_code == 204
    db.expire_all()
    profile = db.get_one(Profile, resident.user_id)
    assert (profile.full_name, profile.phone, profile.orphaned_at) == (None, None, clock.now)

    body = {"join_code": building.join_code, **CONTACT}
    assert client.post("/api/join", json=body, headers=bearer(resident.user_id)).status_code == 201
    db.expire_all()
    profile = db.get_one(Profile, resident.user_id)
    assert (profile.full_name, profile.orphaned_at) == (CONTACT["full_name"], None)


def test_reject_keeps_the_contact_of_a_member_of_another_building(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
) -> None:
    other = Building(name="Other", join_code=uuid.uuid4().hex[:8])
    db.add(other)
    db.commit()
    make_member(db, other, resident)
    make_member(db, building, resident, status=MemberStatus.PENDING)
    assert act(client, as_admin, resident, "reject").status_code == 204
    db.expire_all()
    profile = db.get_one(Profile, resident.user_id)
    assert (profile.full_name, profile.orphaned_at) == ("דנה כהן", None)
    assert profile.phone is not None


@pytest.mark.parametrize(
    ("status", "action"),
    [
        (MemberStatus.PENDING, "suspend"),
        (MemberStatus.ACTIVE, "approve"),
        (MemberStatus.ACTIVE, "reject"),
        (MemberStatus.LEFT, "approve"),
    ],
)
def test_impossible_changes(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    status: MemberStatus,
    action: str,
) -> None:
    make_member(db, building, resident, status=status)
    response = act(client, as_admin, resident, action)
    assert (response.status_code, code(response)) == (409, "INVALID_STATUS_CHANGE")
    assert status_of(db, building, resident) == status


def test_admin_cannot_change_self_or_another_admin(
    client: TestClient,
    db: Session,
    admin: Profile,
    as_admin: dict[str, str],
    building: Building,
) -> None:
    response = act(client, as_admin, admin, "suspend")
    assert (response.status_code, code(response)) == (400, "CANNOT_CHANGE_SELF")
    other = make_profile(db, "other-admin@example.org")
    make_member(db, building, other, role=MemberRole.BUILDING_ADMIN)
    response = act(client, as_admin, other, "suspend")
    assert (response.status_code, code(response)) == (403, "FORBIDDEN")


def test_member_of_another_building_is_not_found(
    client: TestClient, db: Session, as_admin: dict[str, str], resident: Profile
) -> None:
    other = Building(name="Other", join_code="OTHER")
    db.add(other)
    db.commit()
    make_member(db, other, resident, status=MemberStatus.PENDING)
    response = act(client, as_admin, resident, "approve")
    assert (response.status_code, code(response)) == (404, "MEMBER_NOT_FOUND")
    assert status_of(db, other, resident) == MemberStatus.PENDING


def test_unknown_action(client: TestClient, as_admin: dict[str, str], resident: Profile) -> None:
    assert act(client, as_admin, resident, "promote").status_code == 422


# --- invites --------------------------------------------------------------------------


def invite(client: TestClient, headers: dict[str, str], kind: str, spots: list[str], **extra):
    return client.post(
        "/api/admin/invites", json={"kind": kind, "spots": spots, **extra}, headers=headers
    )


def token_of(response: httpx.Response) -> str:
    link = response.json()["link"]
    assert link.startswith("https://app.test.invalid/invite#")
    return link.split("#", 1)[1]


def test_create_invite_stores_only_the_hash(
    client: TestClient, db: Session, as_admin: dict[str, str], spots: list[Spot]
) -> None:
    response = invite(client, as_admin, "add", ["12"])
    assert response.status_code == 201
    token = token_of(response)
    assert len(token) >= 22  # 128 bits
    assert response.json()["emailed"] is False
    [row] = db.scalars(sa.select(Invite)).all()
    assert row.token_hash == hash_token(token)
    assert row.spot_ids == [spot(spots, "12").id]
    expires = datetime.fromisoformat(response.json()["expires_at"])
    assert timedelta(days=6, hours=23) < expires - datetime.now(UTC) <= timedelta(days=7)


def test_invite_by_email_sends_without_storing_the_address(
    client: TestClient, db: Session, as_admin: dict[str, str], spots: list[Spot], mailer: FakeMailer
) -> None:
    response = invite(client, as_admin, "add", [], email="New.Tenant@Example.org")
    assert response.json()["emailed"] is True
    [(to, email)] = mailer.sent
    assert to == "new.tenant@example.org"
    assert response.json()["link"] in email.text
    assert "Test building" in email.subject
    dumped = db.execute(sa.text("SELECT * FROM invites, audit_log")).all()
    assert "tenant" not in repr(dumped).lower()


def test_invite_email_failure_still_gives_the_link(
    client: TestClient, as_admin: dict[str, str], mailer: FakeMailer
) -> None:
    mailer.broken = True
    response = invite(client, as_admin, "add", [], email="new@example.org")
    assert response.status_code == 201
    assert response.json()["emailed"] is False


def test_invite_emails_stop_at_30_a_building_a_day(
    client: TestClient,
    db: Session,
    clock: Clock,
    building: Building,
    as_admin: dict[str, str],
    mailer: FakeMailer,
) -> None:
    emails_counted(db, 30, clock.now, "mail:invite", f"building:{building.id}")
    response = invite(client, as_admin, "add", [], email="new@example.org")
    assert response.status_code == 201
    assert response.json()["emailed"] is False  # the screen shows the link to pass on
    assert mailer.sent == []


def test_invite_input_errors(
    client: TestClient, as_admin: dict[str, str], spots: list[Spot]
) -> None:
    response = invite(client, as_admin, "replace", [])
    assert (response.status_code, code(response)) == (400, "REPLACE_NEEDS_SPOT")
    response = invite(client, as_admin, "add", ["99"])
    assert (response.status_code, code(response)) == (400, "SPOT_NOT_FOUND")
    response = invite(client, as_admin, "add", [], email="not an email")
    assert (response.status_code, code(response)) == (422, "INVALID_EMAIL")


def test_an_invite_gives_no_more_spots_than_the_building_allows(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str], spots: list[Spot]
) -> None:
    building.settings = {"max_spots_per_invite": 2}
    db.commit()
    for kind in ("add", "replace"):
        response = invite(client, as_admin, kind, ["7", "12", "15"])
        assert (response.status_code, code(response)) == (400, "INVITE_TOO_MANY_SPOTS")
    # The same spot twice is one spot.
    assert invite(client, as_admin, "add", ["7", "12", "12"]).status_code == 201
    assert db.scalar(sa.select(sa.func.count()).select_from(Invite)) == 1
    # Never more than 10, whatever the building says.
    numbers = [str(n) for n in range(11)]
    assert invite(client, as_admin, "add", numbers).status_code == 422


def test_only_an_admin_invites(
    client: TestClient, db: Session, resident: Profile, building: Building
) -> None:
    make_member(db, building, resident)
    response = invite(client, bearer(resident.user_id, aal="aal2"), "add", [])
    assert response.status_code == 403


def test_check_invite_needs_no_login(
    client: TestClient, as_admin: dict[str, str], spots: list[Spot]
) -> None:
    token = token_of(invite(client, as_admin, "add", ["12", "7"]))
    response = client.post("/api/invites/check", json={"token": token})
    assert response.json() == {"building_name": "Test building", "spots": ["7", "12"]}
    response = client.post("/api/invites/check", json={"token": "x" * 22})
    assert (response.status_code, code(response)) == (400, "INVITE_INVALID")


def test_accept_add_invite(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    partner = make_profile(db, "partner@example.org")
    make_member(db, building, partner)
    give_spot(db, spots, "12", partner)
    token = token_of(invite(client, as_admin, "add", ["12"]))
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert response.status_code == 200
    assert response.json()["status"] == "active"
    assert held(db, spots, "12") == {partner.user_id, resident.user_id}
    assert status_of(db, building, partner) == MemberStatus.ACTIVE

    again = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(partner.user_id)
    )
    assert (again.status_code, code(again)) == (400, "INVITE_INVALID")


def test_accept_replace_invite(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    old_tenant = make_profile(db, "old@example.org")
    make_member(db, building, old_tenant)
    give_spot(db, spots, "12", old_tenant)
    neighbour = make_profile(db, "neighbour@example.org")
    make_member(db, building, neighbour)
    give_spot(db, spots, "15", neighbour)

    token = token_of(invite(client, as_admin, "replace", ["12"]))
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert response.status_code == 200
    assert held(db, spots, "12") == {resident.user_id}
    assert status_of(db, building, old_tenant) == MemberStatus.LEFT  # no spot left
    assert status_of(db, building, neighbour) == MemberStatus.ACTIVE
    assert held(db, spots, "15") == {neighbour.user_id}
    actions = db.scalars(sa.select(AuditLog.action)).all()
    assert "member.left" in actions
    assert "invite.accept" in actions


def windows_on(db: Session, spot: Spot) -> int:
    return db.scalar(
        sa.select(sa.func.count()).select_from(Availability).where(Availability.spot_id == spot.id)
    )


def test_a_replace_invite_takes_only_its_own_spots(
    client: TestClient,
    db: Session,
    clock: Clock,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    """Open issue 3: a holder who keeps another spot stays, loses only the invite's spot,
    and is told. The spot passes clean, as when its only holder leaves."""
    old_tenant = make_profile(db, "old@example.org")
    make_member(db, building, old_tenant)
    give_spot(db, spots, "12", old_tenant)
    give_spot(db, spots, "7", old_tenant)
    booker = make_profile(db, "booker@example.org")
    make_member(db, building, booker)
    on_12 = spot_booking(db, "12", spots, booker, clock.now + timedelta(hours=3))
    own = spot_booking(db, "15", spots, old_tenant, clock.now + timedelta(hours=3))
    tomorrow = clock.now + timedelta(days=1)
    free(db, spot(spots, "12"), tomorrow, tomorrow + timedelta(hours=2))
    free(db, spot(spots, "7"), tomorrow, tomorrow + timedelta(hours=2))

    token = token_of(invite(client, as_admin, "replace", ["12"]))
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert response.status_code == 200, response.text
    assert held(db, spots, "12") == {resident.user_id}
    assert held(db, spots, "7") == {old_tenant.user_id}
    assert status_of(db, building, old_tenant) == MemberStatus.ACTIVE
    assert db.get_one(Booking, on_12.id).status == BookingStatus.CANCELLED
    assert db.get_one(Booking, own.id).status == BookingStatus.CONFIRMED  # still a resident
    assert (windows_on(db, spot(spots, "12")), windows_on(db, spot(spots, "7"))) == (0, 1)
    assert "spot_passed" in kinds(client, old_tenant)
    assert "tenant_change_cancelled" in kinds(client, booker)
    actions = db.scalars(sa.select(AuditLog.action)).all()
    assert "member.spots_passed" in actions
    assert "member.left" not in actions


def test_a_spot_shared_with_a_leaver_is_released_once(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    keeps = make_profile(db, "keeps@example.org")
    make_member(db, building, keeps)
    give_spot(db, spots, "12", keeps)
    give_spot(db, spots, "7", keeps)
    goes = make_profile(db, "goes@example.org")
    make_member(db, building, goes)
    give_spot(db, spots, "12", goes)

    token = token_of(invite(client, as_admin, "replace", ["12"]))
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert response.status_code == 200, response.text
    assert status_of(db, building, keeps) == MemberStatus.ACTIVE
    assert status_of(db, building, goes) == MemberStatus.LEFT
    assert held(db, spots, "12") == {resident.user_id}
    assert held(db, spots, "7") == {keeps.user_id}
    assert db.scalars(sa.select(AuditLog.action)).all().count("spot.released") == 1


def test_a_replace_invite_may_take_one_of_an_admins_spots(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    """CR-2 keeps another admin in the building. One who keeps a spot isn't removed."""
    other_admin = make_profile(db, "other-admin@example.org")
    make_member(db, building, other_admin, role=MemberRole.BUILDING_ADMIN)
    give_spot(db, spots, "12", other_admin)
    give_spot(db, spots, "7", other_admin)
    assert code(invite(client, as_admin, "replace", ["7", "12"])) == "SPOT_HELD_BY_ADMIN"

    token = token_of(invite(client, as_admin, "replace", ["12"]))
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert response.status_code == 200, response.text
    assert status_of(db, building, other_admin) == MemberStatus.ACTIVE
    assert held(db, spots, "7") == {other_admin.user_id}


def spot_booking(db: Session, number: str, spots: list[Spot], by: Profile, start, hours=1):
    booking = Booking(
        building_id=spot(spots, number).building_id,
        spot_id=spot(spots, number).id,
        user_id=by.user_id,
        period=Interval(start, start + timedelta(hours=hours)).as_range(),
        status=BookingStatus.CONFIRMED,
    )
    db.add(booking)
    db.commit()
    return booking


def listed(client: TestClient, profile: Profile) -> list[str]:
    response = client.get("/api/spots/bookings", headers=bearer(profile.user_id))
    return [b["id"] for b in response.json()["bookings"]]


def test_a_new_tenant_doesnt_see_who_booked_from_the_old_one(
    client: TestClient,
    db: Session,
    clock: Clock,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    """CR-23: A holds 12 and B books it. A is replaced, and C sees none of B's bookings."""
    old_tenant = make_profile(db, "old@example.org")
    make_member(db, building, old_tenant)
    give_spot(db, spots, "12", old_tenant)
    booker = make_profile(db, "booker@example.org", name="רון שלום")
    make_member(db, building, booker)
    past = spot_booking(db, "12", spots, booker, clock.now - timedelta(days=2))
    past.status = BookingStatus.COMPLETED
    spot_booking(db, "12", spots, booker, clock.now + timedelta(hours=3))  # cancelled below
    db.commit()
    assert len(listed(client, old_tenant)) == 2

    token = token_of(invite(client, as_admin, "replace", ["12"]))
    accepted = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert accepted.status_code == 200
    assert listed(client, resident) == []

    clock.now += timedelta(hours=1)
    mine = spot_booking(db, "12", spots, booker, clock.now + timedelta(hours=1))
    assert listed(client, resident) == [str(mine.id)]


def test_a_spot_moved_to_another_resident_hides_the_earlier_bookers(
    client: TestClient,
    db: Session,
    clock: Clock,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    """CR-23: the admin moves 12 from one existing resident to another."""
    holder = make_profile(db, "holder@example.org")
    make_member(db, building, holder)
    make_member(db, building, resident)
    give_spot(db, spots, "12", holder)
    give_spot(db, spots, "7", resident)
    booker = make_profile(db, "booker@example.org", name="רון שלום")
    make_member(db, building, booker)
    past = spot_booking(db, "12", spots, booker, clock.now - timedelta(days=2))
    past.status = BookingStatus.COMPLETED
    upcoming = spot_booking(db, "12", spots, booker, clock.now + timedelta(hours=3))

    moved = client.put(
        f"/api/admin/spots/{spot(spots, '12').id}/residents",
        json={"user_ids": [str(resident.user_id)]},
        headers=as_admin,
    )
    assert moved.status_code == 200
    # A booking still to come is on the new holder's spot, so they see it.
    assert listed(client, resident) == [str(upcoming.id)]


def test_a_replace_invite_never_removes_an_admin(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    """Only the system admin replaces a building admin (design 3.1; CR-2)."""
    other_admin = make_profile(db, "other-admin@example.org")
    make_member(db, building, other_admin, role=MemberRole.BUILDING_ADMIN)
    give_spot(db, spots, "12", other_admin)
    assert code(invite(client, as_admin, "replace", ["12"])) == "SPOT_HELD_BY_ADMIN"

    # Made while the holder was a resident, accepted after they became an admin.
    tenant = make_profile(db, "tenant@example.org")
    tenant_role = make_member(db, building, tenant)
    give_spot(db, spots, "7", tenant)
    token = token_of(invite(client, as_admin, "replace", ["7"]))
    tenant_role.role = MemberRole.BUILDING_ADMIN
    db.commit()
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert code(response) == "SPOT_HELD_BY_ADMIN"
    assert status_of(db, building, tenant) == MemberStatus.ACTIVE
    assert held(db, spots, "7") == {tenant.user_id}


def test_an_admin_may_replace_themselves_but_not_as_the_last_one(
    client: TestClient,
    db: Session,
    admin: Profile,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
    spots: list[Spot],
) -> None:
    """Moving out: the same rule when the invite is made and when it is accepted."""
    give_spot(db, spots, "12", admin)
    assert code(invite(client, as_admin, "replace", ["12"])) == "LAST_ADMIN"

    second = make_profile(db, "second-admin@example.org")
    second_role = make_member(db, building, second, role=MemberRole.BUILDING_ADMIN)
    token = token_of(invite(client, as_admin, "replace", ["12"]))
    second_role.status = MemberStatus.SUSPENDED  # meanwhile, the other admin is gone
    db.commit()
    accept = {"token": token, **CONTACT}
    response = client.post("/api/invites/accept", json=accept, headers=bearer(resident.user_id))
    assert code(response) == "LAST_ADMIN"

    second_role.status = MemberStatus.ACTIVE
    db.commit()
    response = client.post("/api/invites/accept", json=accept, headers=bearer(resident.user_id))
    assert response.status_code == 200, response.text
    assert status_of(db, building, admin) == MemberStatus.LEFT
    assert held(db, spots, "12") == {resident.user_id}


def test_expired_invite(
    client: TestClient, db: Session, as_admin: dict[str, str], resident: Profile
) -> None:
    token = token_of(invite(client, as_admin, "add", []))
    db.execute(sa.update(Invite).values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
    db.commit()
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert code(response) == "INVITE_INVALID"


def test_invite_expiry_follows_the_app_clock(
    client: TestClient, as_admin: dict[str, str], resident: Profile, clock: Clock
) -> None:
    token = token_of(invite(client, as_admin, "add", []))
    assert client.post("/api/invites/check", json={"token": token}).status_code == 200
    clock.now += timedelta(days=8)
    assert code(client.post("/api/invites/check", json={"token": token})) == "INVITE_INVALID"
    [row] = client.get("/api/admin/invites", headers=as_admin).json()
    assert row["state"] == "expired"
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(resident.user_id)
    )
    assert code(response) == "INVITE_INVALID"


def test_invite_activates_a_pending_member_but_not_a_suspended_one(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    building: Building,
) -> None:
    make_member(db, building, resident, status=MemberStatus.PENDING)
    role_of(db, building, resident).requested_spots = [str(uuid.uuid4())]
    db.commit()
    token = token_of(invite(client, as_admin, "add", []))
    body = {"token": token, **CONTACT}
    client.post("/api/invites/accept", json=body, headers=bearer(resident.user_id))
    assert status_of(db, building, resident) == MemberStatus.ACTIVE
    assert role_of(db, building, resident).requested_spots is None  # the invite decides

    suspended = make_profile(db, "suspended@example.org")
    make_member(db, building, suspended, status=MemberStatus.SUSPENDED)
    token = token_of(invite(client, as_admin, "add", []))
    response = client.post(
        "/api/invites/accept", json={"token": token, **CONTACT}, headers=bearer(suspended.user_id)
    )
    assert (response.status_code, code(response)) == (403, "NOT_ACTIVE_MEMBER")
    assert status_of(db, building, suspended) == MemberStatus.SUSPENDED


def test_list_invites_shows_who_used_them(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    spots: list[Spot],
) -> None:
    used = token_of(invite(client, as_admin, "add", ["7"]))
    invite(client, as_admin, "add", [])
    expired = token_of(invite(client, as_admin, "add", []))
    db.execute(
        sa.update(Invite)
        .where(Invite.token_hash == hash_token(expired))
        .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    db.commit()
    body = {"token": used, **CONTACT}
    client.post("/api/invites/accept", json=body, headers=bearer(resident.user_id))

    rows = client.get("/api/admin/invites", headers=as_admin).json()
    assert sorted(r["state"] for r in rows) == ["expired", "open", "used"]
    [used_row] = [r for r in rows if r["state"] == "used"]
    assert used_row["used_by_name"] == "נועה לוי"
    assert used_row["spots"] == ["7"]  # from the encrypted audit entry
    # Used: the plain ids no longer say who got which spot (open issue 2).
    db.expire_all()
    stored = db.scalar(sa.select(Invite).where(Invite.token_hash == hash_token(used)))
    assert stored is not None and stored.spot_ids == []


def test_an_invite_used_before_the_ids_were_cleared_still_lists_its_spots(
    client: TestClient,
    db: Session,
    as_admin: dict[str, str],
    resident: Profile,
    spots: list[Spot],
) -> None:
    token = token_of(invite(client, as_admin, "add", ["7"]))
    db.execute(
        sa.update(Invite)
        .where(Invite.token_hash == hash_token(token))
        .values(used_at=datetime.now(UTC), used_by=resident.user_id)
    )
    db.commit()

    [row] = client.get("/api/admin/invites", headers=as_admin).json()
    assert (row["state"], row["spots"]) == ("used", ["7"])


def test_an_invite_is_used_once_under_concurrency(
    engine: sa.Engine, db: Session, building: Building, admin: Profile, spots: list[Spot]
) -> None:
    token = "concurrent-invite-token-0001"
    db.add(
        Invite(
            building_id=building.id,
            spot_ids=[spot(spots, "12").id],
            kind=InviteKind.REPLACE,
            token_hash=hash_token(token),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            invited_by=admin.user_id,
        )
    )
    db.commit()
    people = [make_profile(db, f"racer{i}@example.org") for i in range(4)]
    barrier = threading.Barrier(len(people))
    results: list[str] = []

    def accept(profile_id: object) -> None:
        with Session(engine, expire_on_commit=False) as session:
            profile = session.get_one(Profile, profile_id)
            barrier.wait()
            try:
                accept_invite(session, profile, token, Contact(**CONTACT), utc_now())
                session.commit()
                results.append("ok")
            except ApiError as error:
                session.rollback()
                results.append(error.code)

    threads = [threading.Thread(target=accept, args=(p.user_id,)) for p in people]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(results) == ["INVITE_INVALID"] * 3 + ["ok"]
    assert len(held(db, spots, "12")) == 1
