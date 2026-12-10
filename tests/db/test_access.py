# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The permission layer (design 3.1, 6.3, 14.2): who gets past which dependency."""

import uuid
from collections.abc import Callable

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.access import ActiveMember, BuildingAdmin, SystemAdmin
from app.models import Building, Profile, Spot
from app.models.enums import MemberRole, MemberStatus
from app.services.spots import assign
from tests.auth_helpers import OTHER_KEY, bearer, make_token
from tests.db.conftest import LONG_AGO, make_member, make_profile

pytestmark = pytest.mark.db

probe = APIRouter(prefix="/probe")


@probe.get("/member")
def member_route(member: ActiveMember) -> dict[str, str]:
    return {"building": str(member.building.id)}


@probe.get("/admin")
def admin_route(member: BuildingAdmin) -> dict[str, str]:
    return {"building": str(member.building.id)}


@probe.get("/system")
def system_route(caller: SystemAdmin) -> dict[str, str]:
    return {"user": str(caller.user_id)}


@pytest.fixture
def probe_client(app: FastAPI) -> TestClient:
    app.include_router(probe)
    return TestClient(app)


def code(response: httpx.Response) -> str:
    return response.json()["code"]


# --- tokens -------------------------------------------------------------------------


def test_no_token(client: TestClient) -> None:
    response = client.get("/api/me")
    assert response.status_code == 401
    assert code(response) == "UNAUTHENTICATED"
    assert response.json()["message"]  # Hebrew text for the app to show


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(lambda uid: f"Bearer {make_token(uid, key=OTHER_KEY)}", id="forged"),
        pytest.param(lambda uid: f"Bearer {make_token(uid, expires_in=-120)}", id="expired"),
        pytest.param(lambda uid: f"Basic {make_token(uid)}", id="not-bearer"),
    ],
)
def test_bad_token(
    client: TestClient, resident: Profile, header: Callable[[uuid.UUID], str]
) -> None:
    response = client.get("/api/me", headers={"Authorization": header(resident.user_id)})
    assert response.status_code == 401


def test_token_for_a_user_without_profile(client: TestClient) -> None:
    response = client.get("/api/me", headers=bearer(uuid.uuid4()))
    assert response.status_code == 401


# --- /api/me ------------------------------------------------------------------------


def test_me_without_building(client: TestClient, resident: Profile) -> None:
    response = client.get("/api/me", headers=bearer(resident.user_id))
    assert response.status_code == 200
    body = response.json()
    assert body["email"] == "dana@example.org"
    assert body["memberships"] == []
    assert body["aal"] == "aal1"


def test_theme_defaults_to_toy_and_can_change(client: TestClient, resident: Profile) -> None:
    headers = bearer(resident.user_id)
    assert client.get("/api/me", headers=headers).json()["theme"] == "toy"
    response = client.put("/api/me/theme", headers=headers, json={"theme": "ticket"})
    assert response.status_code == 204
    assert client.get("/api/me", headers=headers).json()["theme"] == "ticket"


def test_theme_rejects_an_unknown_name(client: TestClient, resident: Profile) -> None:
    headers = bearer(resident.user_id)
    response = client.put("/api/me/theme", headers=headers, json={"theme": "neon"})
    assert response.status_code == 422
    assert client.get("/api/me", headers=headers).json()["theme"] == "toy"


def test_theme_needs_a_login(client: TestClient) -> None:
    assert client.put("/api/me/theme", json={"theme": "ticket"}).status_code == 401


def test_an_unknown_stored_theme_reads_as_the_default(
    client: TestClient, db: Session, resident: Profile
) -> None:
    resident.theme = "retired-theme"
    db.commit()
    assert client.get("/api/me", headers=bearer(resident.user_id)).json()["theme"] == "toy"


def test_me_shows_pending_membership_and_spots(
    client: TestClient, db: Session, building: Building, spots: list[Spot], resident: Profile
) -> None:
    make_member(db, building, resident, MemberStatus.PENDING)
    assign(spots[1], resident.user_id, LONG_AGO)
    building.settings = {"max_booking_minutes": 240}
    db.commit()
    body = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert body["memberships"] == [
        {
            "building_id": str(building.id),
            "building_name": building.name,
            "role": "resident",
            "status": "pending",
            "spots": ["12"],
            # The building's own value, and the defaults for the rest (web CR-2).
            "limits": {"max_booking_minutes": 240, "max_days_ahead": 3, "max_future_bookings": 4},
        }
    ]


def test_me_hides_a_building_the_resident_left(
    client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    make_member(db, building, resident, MemberStatus.LEFT)
    body = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert body["memberships"] == []


# --- active member ------------------------------------------------------------------


def test_active_member_passes(
    probe_client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    make_member(db, building, resident)
    response = probe_client.get("/probe/member", headers=bearer(resident.user_id))
    assert response.status_code == 200
    assert response.json() == {"building": str(building.id)}


@pytest.mark.parametrize("status", [MemberStatus.PENDING, MemberStatus.SUSPENDED])
def test_unapproved_or_suspended_member_is_blocked(
    probe_client: TestClient,
    db: Session,
    building: Building,
    resident: Profile,
    status: MemberStatus,
) -> None:
    make_member(db, building, resident, status)
    response = probe_client.get("/probe/member", headers=bearer(resident.user_id))
    assert response.status_code == 403
    assert code(response) == "NOT_ACTIVE_MEMBER"


def test_departed_member_is_blocked(
    probe_client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    make_member(db, building, resident, MemberStatus.LEFT)
    response = probe_client.get("/probe/member", headers=bearer(resident.user_id))
    assert response.status_code == 403
    assert code(response) == "NO_BUILDING"


def test_status_change_applies_to_a_token_already_issued(
    probe_client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    member = make_member(db, building, resident)
    headers = bearer(resident.user_id)
    assert probe_client.get("/probe/member", headers=headers).status_code == 200
    member.status = MemberStatus.SUSPENDED
    db.commit()
    assert probe_client.get("/probe/member", headers=headers).status_code == 403


def test_two_buildings_need_a_choice(
    probe_client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    other = Building(name="Other", join_code="OTHER")
    db.add(other)
    db.commit()
    make_member(db, building, resident)
    make_member(db, other, resident, MemberStatus.PENDING)

    headers = bearer(resident.user_id)
    assert code(probe_client.get("/probe/member", headers=headers)) == "BUILDING_REQUIRED"

    chosen = probe_client.get(
        "/probe/member", headers=headers | {"X-Building-Id": str(building.id)}
    )
    assert chosen.json() == {"building": str(building.id)}
    pending = probe_client.get("/probe/member", headers=headers | {"X-Building-Id": str(other.id)})
    assert code(pending) == "NOT_ACTIVE_MEMBER"


def test_a_building_the_caller_is_not_in(
    probe_client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    make_member(db, building, resident)
    response = probe_client.get(
        "/probe/member",
        headers=bearer(resident.user_id) | {"X-Building-Id": str(uuid.uuid4())},
    )
    assert code(response) == "NO_BUILDING"


# --- admins and two-factor ----------------------------------------------------------


@pytest.fixture
def admin(db: Session, building: Building) -> Profile:
    profile = make_profile(db, "admin@example.org", "נועה לוי")
    make_member(db, building, profile, role=MemberRole.BUILDING_ADMIN)
    return profile


def test_building_admin_with_mfa_passes(probe_client: TestClient, admin: Profile) -> None:
    response = probe_client.get("/probe/admin", headers=bearer(admin.user_id, aal="aal2"))
    assert response.status_code == 200


def test_building_admin_without_mfa_is_blocked(probe_client: TestClient, admin: Profile) -> None:
    response = probe_client.get("/probe/admin", headers=bearer(admin.user_id))
    assert code(response) == "MFA_REQUIRED"


def test_an_admin_needs_two_factor_on_member_routes_too(
    probe_client: TestClient, db: Session, building: Building, admin: Profile
) -> None:
    """A password alone mustn't book, publish or read contacts as an admin (issue 16)."""
    one_step = bearer(admin.user_id)
    assert code(probe_client.get("/probe/member", headers=one_step)) == "MFA_REQUIRED"
    assert code(probe_client.get("/api/me/export", headers=one_step)) == "MFA_REQUIRED"
    two_step = bearer(admin.user_id, aal="aal2")
    assert probe_client.get("/probe/member", headers=two_step).status_code == 200


def test_an_admin_without_two_factor_can_still_reach_the_way_to_it(
    probe_client: TestClient, admin: Profile
) -> None:
    """/api/me tells the web app to ask for a code, and the auth routes set one up."""
    response = probe_client.get("/api/me", headers=bearer(admin.user_id))
    assert response.status_code == 200
    assert response.json()["aal"] == "aal1"


def test_admin_anywhere_needs_two_factor_everywhere(
    probe_client: TestClient, db: Session, admin: Profile
) -> None:
    other = Building(name="Other", join_code="OTHER")
    db.add(other)
    db.commit()
    make_member(db, other, admin)  # a plain resident there
    headers = bearer(admin.user_id) | {"X-Building-Id": str(other.id)}
    assert code(probe_client.get("/probe/member", headers=headers)) == "MFA_REQUIRED"


def test_a_former_admin_is_a_resident_again(
    probe_client: TestClient, db: Session, building: Building
) -> None:
    """A role that left no longer counts, so the next building's one step is enough."""
    profile = make_profile(db, "former-admin@example.org")
    make_member(db, building, profile, MemberStatus.LEFT, MemberRole.BUILDING_ADMIN)
    other = Building(name="Other", join_code="OTHER")
    db.add(other)
    db.commit()
    make_member(db, other, profile)
    assert probe_client.get("/probe/member", headers=bearer(profile.user_id)).status_code == 200


def test_resident_is_not_admin_even_with_mfa(
    probe_client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    make_member(db, building, resident)
    response = probe_client.get("/probe/admin", headers=bearer(resident.user_id, aal="aal2"))
    assert code(response) == "FORBIDDEN"


def test_suspended_admin_is_blocked(
    probe_client: TestClient, db: Session, building: Building
) -> None:
    profile = make_profile(db, "old-admin@example.org")
    make_member(db, building, profile, MemberStatus.SUSPENDED, MemberRole.BUILDING_ADMIN)
    response = probe_client.get("/probe/admin", headers=bearer(profile.user_id, aal="aal2"))
    assert code(response) == "NOT_ACTIVE_MEMBER"


def test_admin_of_another_building_is_not_admin_here(
    probe_client: TestClient, db: Session, admin: Profile
) -> None:
    other = Building(name="Other", join_code="OTHER")
    db.add(other)
    db.commit()
    make_member(db, other, admin)  # a plain resident there
    headers = bearer(admin.user_id, aal="aal2") | {"X-Building-Id": str(other.id)}
    assert code(probe_client.get("/probe/admin", headers=headers)) == "FORBIDDEN"


def test_system_admin(probe_client: TestClient, db: Session, resident: Profile) -> None:
    with_mfa = bearer(resident.user_id, aal="aal2")
    assert code(probe_client.get("/probe/system", headers=with_mfa)) == "FORBIDDEN"
    resident.is_system_admin = True
    db.commit()
    without_mfa = bearer(resident.user_id)
    assert code(probe_client.get("/probe/system", headers=without_mfa)) == "MFA_REQUIRED"
    assert probe_client.get("/probe/system", headers=with_mfa).status_code == 200
    # Every route but the way to two-factor (issue 16), so not the export either.
    assert code(probe_client.get("/api/me/export", headers=without_mfa)) == "MFA_REQUIRED"


def test_system_admin_is_not_a_building_member(
    probe_client: TestClient, db: Session, resident: Profile
) -> None:
    """The system admin does not see bookings or residents (design 3)."""
    resident.is_system_admin = True
    db.commit()
    response = probe_client.get("/probe/member", headers=bearer(resident.user_id, aal="aal2"))
    assert code(response) == "NO_BUILDING"
