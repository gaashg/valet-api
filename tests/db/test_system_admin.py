# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The system admin's screen: global retention values, building admins and usage (design
7.1, 7.2 item 8, 10.3)."""

from datetime import datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AuditLog, Building, Notification, Profile, Role
from app.models.enums import MemberRole, MemberStatus
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, emails_counted, make_member, make_profile
from tests.db.notify_helpers import tick

pytestmark = pytest.mark.db


def code(response: httpx.Response) -> str:
    return response.json()["code"]


@pytest.fixture
def system_admin(db: Session) -> Profile:
    profile = make_profile(db, "root@example.org", name="מנהל המערכת")
    profile.is_system_admin = True
    db.commit()
    return profile


@pytest.fixture
def as_system(system_admin: Profile) -> dict[str, str]:
    return bearer(system_admin.user_id, aal="aal2")


def role_of(db: Session, building: Building, profile: Profile) -> Role | None:
    db.expire_all()
    return db.scalar(
        sa.select(Role).where(Role.building_id == building.id, Role.user_id == profile.user_id)
    )


@pytest.mark.parametrize(
    "path", ["/api/system/settings", "/api/system/buildings", "/api/system/usage"]
)
def test_only_the_system_admin_with_mfa(
    client: TestClient, db: Session, building: Building, system_admin: Profile, path: str
) -> None:
    building_admin = make_profile(db, "admin@example.org")
    make_member(db, building, building_admin, role=MemberRole.BUILDING_ADMIN)
    response = client.get(path, headers=bearer(building_admin.user_id, aal="aal2"))
    assert (response.status_code, code(response)) == (403, "FORBIDDEN")
    response = client.get(path, headers=bearer(system_admin.user_id, aal="aal1"))
    assert (response.status_code, code(response)) == (403, "MFA_REQUIRED")


def test_global_retention_values(
    client: TestClient, db: Session, as_system: dict[str, str]
) -> None:
    body = client.get("/api/system/settings", headers=as_system).json()
    assert set(body["values"].values()) == {-1}
    assert body["building_defaults"]["retention_bookings_days"] == 90
    assert body["building_defaults"]["retention_audit_log_months"] == 12

    response = client.put(
        "/api/system/settings",
        json={"retention_bookings_days": 30, "retention_audit_log_months": 24},
        headers=as_system,
    )
    assert response.status_code == 200
    assert response.json()["values"]["retention_bookings_days"] == 30

    response = client.put(
        "/api/system/settings", json={"retention_bookings_days": -1}, headers=as_system
    )
    values = response.json()["values"]
    assert values["retention_bookings_days"] == -1
    assert values["retention_audit_log_months"] == 24  # not sent, so kept

    for bad in (
        {"retention_bookings_days": 0},
        {"retention_bookings_days": -2},
        {"retention_bookings_days": 29},  # the floors and ceilings of DR-4
        {"retention_bookings_days": 181},
        {"retention_audit_log_months": 11},
        {"retention_audit_log_months": 25},
    ):
        response = client.put("/api/system/settings", json=bad, headers=as_system)
        assert response.status_code == 422, bad
    actions = db.scalars(sa.select(AuditLog.action)).all()
    assert actions.count("system.settings") == 2


def test_buildings_show_counts_and_admin_names_only(
    client: TestClient,
    db: Session,
    building: Building,
    spots: list,
    as_system: dict[str, str],
) -> None:
    admin = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    make_member(db, building, make_profile(db, "r@example.org"))
    make_member(db, building, make_profile(db, "p@example.org"), status=MemberStatus.PENDING)

    response = client.get("/api/system/buildings", headers=as_system)

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": str(building.id),
            "name": building.name,
            "active_members": 2,
            "spots": 3,
            "admins": [
                {"user_id": str(admin.user_id), "full_name": "ועד הבית", "status": "active"}
            ],
        }
    ]
    assert "+972" not in response.text and "@" not in response.text


def test_appoint_by_email(
    client: TestClient, db: Session, building: Building, as_system: dict[str, str]
) -> None:
    path = f"/api/system/buildings/{building.id}/admins"
    response = client.post(path, json={"email": "nobody@example.org"}, headers=as_system)
    assert (response.status_code, code(response)) == (404, "ACCOUNT_NOT_FOUND")

    newcomer = make_profile(db, "new@example.org", name="חדש")
    response = client.post(path, json={"email": " NEW@example.org "}, headers=as_system)
    assert response.status_code == 200
    assert [a["full_name"] for a in response.json()["admins"]] == ["חדש"]
    role = role_of(db, building, newcomer)
    assert role is not None
    assert (role.role, role.status) == (MemberRole.BUILDING_ADMIN, MemberStatus.ACTIVE)

    pending = make_profile(db, "pending@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)
    client.post(path, json={"email": "pending@example.org"}, headers=as_system)
    role = role_of(db, building, pending)
    assert role is not None
    assert (role.role, role.status) == (MemberRole.BUILDING_ADMIN, MemberStatus.ACTIVE)

    response = client.post(
        f"/api/system/buildings/{newcomer.user_id}/admins",  # not a building id
        json={"email": "new@example.org"},
        headers=as_system,
    )
    assert (response.status_code, code(response)) == (404, "BUILDING_NOT_FOUND")


def test_remove_an_admin(
    client: TestClient, db: Session, building: Building, as_system: dict[str, str]
) -> None:
    admin = make_profile(db, "admin@example.org")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    resident = make_profile(db, "r@example.org")
    make_member(db, building, resident)

    response = client.post(
        f"/api/system/buildings/{building.id}/admins/{resident.user_id}/remove", headers=as_system
    )
    assert (response.status_code, code(response)) == (404, "MEMBER_NOT_FOUND")
    response = client.post(
        f"/api/system/buildings/{building.id}/admins/{admin.user_id}/remove", headers=as_system
    )
    assert response.status_code == 204
    role = role_of(db, building, admin)
    assert role is not None
    assert (role.role, role.status) == (MemberRole.RESIDENT, MemberStatus.ACTIVE)


def test_usage_counts_emails_faults_and_the_last_tick(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile, as_system: dict
) -> None:
    def sent(hours_ago: float, **delivery: object) -> None:
        db.add(
            Notification(
                recipient_id=system_admin.user_id,
                kind="test",
                content={},
                delivery=delivery,
                created_at=clock.now - timedelta(hours=hours_ago),
            )
        )
        db.commit()

    emails_counted(db, 2, clock.now - timedelta(hours=1))  # today: any kind of email
    emails_counted(db, 1, clock.now - timedelta(hours=30))  # yesterday's: not today
    sent(48, state="done", tries=3, push="failed")  # failed
    sent(48, state="done", tries=1, push="too_large")  # no device could take it (CR-15)
    sent(48, state="done", tries=1, push="failed", email="sent")  # reached them by email
    sent(240, state="done", tries=3, push="failed")  # failed, but over 7 days ago
    sent(2, state="retry", tries=1, telegram="failed")  # still retrying

    body = client.get("/api/system/usage", headers=as_system).json()
    assert body["database_bytes"] > 0
    assert body["storage_bytes"] is None  # plain PostgreSQL has no Supabase Storage
    assert body["active_users"] == 1  # without Supabase Auth: every profile
    assert body["emails_today"] == 2
    assert body["notifications_failed"] == 2
    assert body["notifications_retrying"] == 1
    assert body["last_tick"] is None

    tick(client)
    body = client.get("/api/system/usage", headers=as_system).json()
    assert datetime.fromisoformat(body["last_tick"]) == clock.now
