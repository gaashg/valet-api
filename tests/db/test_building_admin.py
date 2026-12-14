# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building admin screens: spots, settings, the building code, plans (design 7.1, 7.2)."""

import json

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.admin_maps import storage_dependency
from app.models import (
    AuditLog,
    Building,
    Notification,
    ParkingMap,
    Profile,
    Role,
    Spot,
    SystemSetting,
)
from app.models.enums import MemberRole, MemberStatus
from app.services.spots import assign, residents_of
from app.storage import MAX_IMAGE_BYTES
from tests import images
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, make_member, make_profile
from tests.fake_storage import FakeStorage

pytestmark = pytest.mark.db


def code(response: httpx.Response) -> str:
    return response.json()["code"]


@pytest.fixture
def admin(db: Session, building: Building) -> Profile:
    profile = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, profile, role=MemberRole.BUILDING_ADMIN)
    return profile


@pytest.fixture
def as_admin(admin: Profile) -> dict[str, str]:
    return bearer(admin.user_id, aal="aal2")


@pytest.fixture
def other_building(db: Session) -> Building:
    building = Building(name="Other", join_code="OTHER123")
    db.add(building)
    db.flush()
    db.add(Spot(building_id=building.id, number="99"))
    db.commit()
    return building


def spot_id(client: TestClient, headers: dict[str, str], number: str) -> str:
    spots = client.get("/api/admin/spots", headers=headers).json()
    return next(s["id"] for s in spots if s["number"] == number)


# --- who may use the admin screens ---------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/api/admin/spots", "/api/admin/settings", "/api/admin/building", "/api/admin/dashboard"],
)
def test_residents_and_admins_without_mfa_are_kept_out(
    client: TestClient, db: Session, building: Building, admin: Profile, path: str
) -> None:
    resident = make_profile(db, "res@example.org")
    make_member(db, building, resident)
    response = client.get(path, headers=bearer(resident.user_id, aal="aal2"))
    assert (response.status_code, code(response)) == (403, "FORBIDDEN")
    response = client.get(path, headers=bearer(admin.user_id, aal="aal1"))
    assert (response.status_code, code(response)) == (403, "MFA_REQUIRED")


# --- spots -----------------------------------------------------------------------------


def test_list_spots_in_number_order_with_residents(
    client: TestClient,
    db: Session,
    building: Building,
    other_building: Building,
    spots: list[Spot],
    as_admin: dict[str, str],
) -> None:
    db.add(Spot(building_id=building.id, number="100", is_active=False))
    resident = make_profile(db, "res@example.org", name="נועה")
    make_member(db, building, resident)
    assign(spots[1], resident.user_id, LONG_AGO)
    db.commit()

    response = client.get("/api/admin/spots", headers=as_admin)

    assert response.status_code == 200
    body = response.json()
    assert [s["number"] for s in body] == ["7", "12", "15", "100"]  # not "99" of the other
    assert body[1]["residents"] == [
        {"user_id": str(resident.user_id), "full_name": "נועה", "status": "active"}
    ]
    assert body[3]["is_active"] is False


def test_add_and_edit_spot(
    client: TestClient, db: Session, spots: list[Spot], as_admin: dict[str, str]
) -> None:
    body = {"number": " 21 ", "floor": "-2", "entrance": "רחוב הדקל"}
    response = client.post("/api/admin/spots", json=body, headers=as_admin)
    assert response.status_code == 201
    created = response.json()
    assert (created["number"], created["floor"], created["entrance"]) == ("21", "-2", "רחוב הדקל")

    response = client.patch(
        f"/api/admin/spots/{created['id']}",
        json={"entrance": "", "notes": "צמודה לעמוד", "is_active": False},
        headers=as_admin,
    )
    assert response.status_code == 200
    edited = response.json()
    assert edited["entrance"] is None
    assert edited["notes"] == "צמודה לעמוד"
    assert edited["floor"] == "-2"  # not sent, so kept
    assert edited["is_active"] is False
    actions = db.scalars(sa.select(AuditLog.action).order_by(AuditLog.id)).all()
    assert actions[-2:] == ["spot.add", "spot.edit"]


def test_spot_numbers_are_unique_in_the_building(
    client: TestClient, spots: list[Spot], other_building: Building, as_admin: dict[str, str]
) -> None:
    response = client.post("/api/admin/spots", json={"number": "12"}, headers=as_admin)
    assert (response.status_code, code(response)) == (409, "SPOT_NUMBER_TAKEN")
    response = client.patch(
        f"/api/admin/spots/{spots[0].id}", json={"number": "15"}, headers=as_admin
    )
    assert (response.status_code, code(response)) == (409, "SPOT_NUMBER_TAKEN")
    # Another building's number is free here.
    response = client.post("/api/admin/spots", json={"number": "99"}, headers=as_admin)
    assert response.status_code == 201


def test_another_buildings_spot_is_not_found(
    client: TestClient, db: Session, other_building: Building, as_admin: dict[str, str]
) -> None:
    other = db.scalars(sa.select(Spot).where(Spot.building_id == other_building.id)).one()
    response = client.patch(f"/api/admin/spots/{other.id}", json={"notes": "x"}, headers=as_admin)
    assert (response.status_code, code(response)) == (404, "SPOT_NOT_FOUND")
    response = client.put(
        f"/api/admin/spots/{other.id}/residents", json={"user_ids": []}, headers=as_admin
    )
    assert (response.status_code, code(response)) == (404, "SPOT_NOT_FOUND")


def test_assign_residents_only_from_this_building(
    client: TestClient,
    db: Session,
    building: Building,
    other_building: Building,
    spots: list[Spot],
    as_admin: dict[str, str],
) -> None:
    resident = make_profile(db, "res@example.org")
    make_member(db, building, resident, status=MemberStatus.PENDING)
    outsider = make_profile(db, "out@example.org")
    make_member(db, other_building, outsider)
    departed = make_profile(db, "left@example.org")
    make_member(db, building, departed, status=MemberStatus.LEFT)
    path = f"/api/admin/spots/{spots[0].id}/residents"

    for stranger in (outsider, departed):
        response = client.put(path, json={"user_ids": [str(stranger.user_id)]}, headers=as_admin)
        assert (response.status_code, code(response)) == (404, "MEMBER_NOT_FOUND")

    response = client.put(path, json={"user_ids": [str(resident.user_id)]}, headers=as_admin)
    assert response.status_code == 200
    assert [r["user_id"] for r in response.json()["residents"]] == [str(resident.user_id)]
    db.expire_all()
    assert residents_of(db.get_one(Spot, spots[0].id)) == {resident.user_id}

    response = client.put(path, json={"user_ids": []}, headers=as_admin)
    assert response.json()["residents"] == []


CSV = "﻿מספר;קומה;כניסה;הערות\n7;-1;;\n12;-2;צפונית;\n30;-2;;חדשה\n"


def test_csv_import_dry_run_then_apply(
    client: TestClient, db: Session, spots: list[Spot], as_admin: dict[str, str]
) -> None:
    response = client.post("/api/admin/spots/import", json={"csv": CSV}, headers=as_admin)
    assert response.status_code == 200
    preview = response.json()
    assert preview == {
        "applied": False,
        "created": ["30"],
        "updated": ["12"],
        "unchanged": ["7"],
        "problems": [],
    }
    assert db.scalar(sa.select(sa.func.count()).select_from(Spot)) == 3

    response = client.post(
        "/api/admin/spots/import", json={"csv": CSV, "apply": True}, headers=as_admin
    )
    assert response.json()["applied"] is True
    db.expire_all()
    by_number = {s.number: s for s in db.scalars(sa.select(Spot))}
    assert (by_number["12"].floor, by_number["12"].entrance) == ("-2", "צפונית")
    assert by_number["30"].notes == "חדשה"


def test_csv_import_with_problems_saves_nothing(
    client: TestClient, db: Session, spots: list[Spot], as_admin: dict[str, str]
) -> None:
    text = "number,floor\n40,-1\n,-1\n40,-2\n" + "x" * 17 + ",-1\n"
    response = client.post(
        "/api/admin/spots/import", json={"csv": text, "apply": True}, headers=as_admin
    )
    body = response.json()
    assert body["applied"] is False
    assert body["problems"] == [
        {"line": 3, "problem": "no_number"},
        {"line": 4, "problem": "duplicate"},
        {"line": 5, "problem": "too_long"},
    ]
    assert db.scalar(sa.select(sa.func.count()).select_from(Spot)) == 3


# --- settings --------------------------------------------------------------------------


def test_settings_change_and_bounds(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    response = client.get("/api/admin/settings", headers=as_admin)
    assert response.status_code == 200
    assert response.json()["values"]["max_days_ahead"] == 3
    assert response.json()["values"]["max_spots_per_invite"] == 5
    assert response.json()["locked"] == []

    response = client.patch("/api/admin/settings", json={"max_days_ahead": 30}, headers=as_admin)
    assert response.status_code == 200
    assert response.json()["values"]["max_days_ahead"] == 30
    db.refresh(building)
    assert building.settings == {"max_days_ahead": 30}  # only what differs from defaults

    for bad in (
        {"max_days_ahead": 0},
        {"max_booking_minutes": 95},  # not in 10-minute steps
        # An invite gives 1 to 10 spots (the owner, 2026-12-14).
        {"max_spots_per_invite": 0},
        {"max_spots_per_invite": 11},
        {"request_hours_start": "23:00", "request_hours_end": "07:00"},
        {"request_hours_start": "7am"},
        {"max_days_ahead": None},
        # DR-4: no building keeps less than a dispute needs, or more than it needs.
        {"retention_bookings_days": 29},
        {"retention_bookings_days": 181},
        {"retention_requests_days": 6},
        {"retention_requests_days": 91},
        {"retention_notifications_days": 6},
        {"retention_notifications_days": 31},
        {"retention_guest_passes_days": 0},
        {"retention_guest_passes_days": 31},
        # DR-18: steps of 5 minutes, which the tick can keep.
        {"reminder_minutes_before_end": 7},
        {"overstay_grace_minutes": 12},
    ):
        response = client.patch("/api/admin/settings", json=bad, headers=as_admin)
        assert response.status_code == 422, bad
    db.refresh(building)
    assert building.settings == {"max_days_ahead": 30}


def test_a_global_value_locks_the_setting(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    db.add(SystemSetting(key="retention_bookings_days", value=30))
    db.add(SystemSetting(key="retention_requests_days", value=-1))  # not set
    db.commit()

    body = client.get("/api/admin/settings", headers=as_admin).json()
    assert body["locked"] == ["retention_bookings_days"]
    assert body["values"]["retention_bookings_days"] == 30
    assert body["defaults"]["retention_bookings_days"] == 90

    response = client.patch(
        "/api/admin/settings", json={"retention_bookings_days": 60}, headers=as_admin
    )
    assert (response.status_code, code(response)) == (409, "SETTING_LOCKED")
    response = client.patch(
        "/api/admin/settings", json={"retention_requests_days": 60}, headers=as_admin
    )
    assert response.status_code == 200


def test_the_audit_log_retention_is_not_the_buildings(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    response = client.patch(
        "/api/admin/settings", json={"retention_audit_log_months": 1}, headers=as_admin
    )
    assert response.status_code == 200
    assert "retention_audit_log_months" not in response.json()["values"]
    db.refresh(building)
    assert building.settings == {}


def test_a_retention_change_tells_the_system_admins(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    system_admin = make_profile(db, "system@example.org")
    system_admin.is_system_admin = True
    db.commit()
    response = client.patch(
        "/api/admin/settings",
        json={"retention_bookings_days": 30, "max_days_ahead": 7},
        headers=as_admin,
    )
    assert response.status_code == 200
    [notice] = db.scalars(sa.select(Notification)).all()
    assert (notice.recipient_id, notice.kind) == (system_admin.user_id, "retention_changed")
    assert notice.content == {
        "building": "Test building",
        "retention": {"retention_bookings_days": 30},
    }
    body = client.get("/api/notifications", headers=bearer(system_admin.user_id, aal="aal2")).json()
    assert body["items"][0]["body"] == "Test building: הזמנות 30 ימים"

    # Other settings don't.
    client.patch("/api/admin/settings", json={"max_days_ahead": 9}, headers=as_admin)
    assert db.scalar(sa.select(sa.func.count()).select_from(Notification)) == 1


# --- the building code, appointing an admin, the dashboard -----------------------------


def test_new_join_code_replaces_the_old(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    old = building.join_code
    response = client.post("/api/admin/building/join-code", headers=as_admin)
    assert response.status_code == 200
    new = response.json()["join_code"]
    assert new != old
    newcomer = make_profile(db, "new@example.org")
    response = client.post(
        "/api/join/check", json={"join_code": old}, headers=bearer(newcomer.user_id)
    )
    assert code(response) == "INVALID_JOIN_CODE"
    response = client.post(
        "/api/join/check", json={"join_code": new}, headers=bearer(newcomer.user_id)
    )
    assert response.status_code == 200


def test_the_admin_names_the_building_then_renames_it(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    """A new building's name is the system admin's working name until its admin saves one
    (2026-12-11): the admin area asks for it first, and the settings rename it later."""
    assert client.get("/api/admin/building", headers=as_admin).json()["named"] is False

    # Keeping the working name counts as naming it.
    response = client.put(
        "/api/admin/building/name", json={"name": " Test   building "}, headers=as_admin
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Test building"
    assert response.json()["named"] is True
    db.refresh(building)
    named_at = building.named_at
    assert named_at is not None

    response = client.put("/api/admin/building/name", json={"name": "הרצל 12"}, headers=as_admin)
    assert response.json()["name"] == "הרצל 12"
    db.refresh(building)
    assert building.name == "הרצל 12"
    assert building.named_at == named_at  # the first time it was named

    # The same name again changes nothing, and logs nothing.
    client.put("/api/admin/building/name", json={"name": "הרצל 12"}, headers=as_admin)
    entries = db.scalars(sa.select(AuditLog).where(AuditLog.action == "building.name")).all()
    assert len(entries) == 2
    log = client.get("/api/admin/audit", headers=as_admin).json()
    shown = [item for item in log["items"] if item["action"] == "building.name"]
    assert shown[0]["details"] == {"building_name": "הרצל 12"}

    # The app shows the new name.
    me = client.get("/api/me", headers=as_admin).json()
    assert me["memberships"][0]["building_name"] == "הרצל 12"


@pytest.mark.parametrize(
    "name",
    [
        "א",  # too short
        "   ",
        "א" * 61,  # too long
        "הרצל 12\nBcc: x@example.org",  # a line break would reach an email subject
        "הרצל\t12",
        "\u202eהרצל 12",  # a direction override
        "הרצל\u200f 12",  # a direction mark
    ],
)
def test_a_bad_building_name_is_refused(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str], name: str
) -> None:
    response = client.put("/api/admin/building/name", json={"name": name}, headers=as_admin)
    assert response.status_code == 422
    assert code(response) == "VALIDATION_ERROR"
    db.refresh(building)
    assert building.name == "Test building"
    assert building.named_at is None


def test_only_the_buildings_admin_names_it(
    client: TestClient,
    db: Session,
    building: Building,
    other_building: Building,
    resident: Profile,
) -> None:
    response = client.put(
        "/api/admin/building/name", json={"name": "שלי"}, headers=bearer(resident.user_id)
    )
    assert response.status_code == 403
    # The admin of another building changes only their own.
    other_admin = make_profile(db, "other-admin@example.org")
    make_member(db, other_building, other_admin, role=MemberRole.BUILDING_ADMIN)
    response = client.put(
        "/api/admin/building/name",
        json={"name": "אחר"},
        headers=bearer(other_admin.user_id, aal="aal2"),
    )
    assert response.status_code == 200
    db.refresh(building)
    assert building.name == "Test building"


def test_admin_appoints_another_admin(
    client: TestClient, db: Session, building: Building, as_admin: dict[str, str]
) -> None:
    active = make_profile(db, "a@example.org")
    make_member(db, building, active)
    pending = make_profile(db, "p@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)

    response = client.post(f"/api/admin/members/{pending.user_id}/make_admin", headers=as_admin)
    assert (response.status_code, code(response)) == (409, "INVALID_STATUS_CHANGE")
    response = client.post(f"/api/admin/members/{active.user_id}/make_admin", headers=as_admin)
    assert response.status_code == 204
    role = db.scalar(sa.select(Role).where(Role.user_id == active.user_id))
    db.refresh(role)
    assert role.role == MemberRole.BUILDING_ADMIN
    # The new admin is now out of reach of the other building admin.
    response = client.post(f"/api/admin/members/{active.user_id}/suspend", headers=as_admin)
    assert response.status_code == 403


def test_dashboard_counts(
    client: TestClient, db: Session, building: Building, spots: list[Spot], as_admin: dict[str, str]
) -> None:
    for n, status in enumerate((MemberStatus.PENDING, MemberStatus.PENDING, MemberStatus.LEFT)):
        make_member(db, building, make_profile(db, f"m{n}@example.org"), status=status)
    response = client.get("/api/admin/dashboard", headers=as_admin)
    assert response.status_code == 200
    assert response.json() == {
        "pending_members": 2,
        "active_members": 1,  # the admin
        "active_spots": 3,
        "open_requests": 0,
        "overstays": 0,
        "booked_today": 0,
    }


# --- parking-lot plans -----------------------------------------------------------------


@pytest.fixture
def storage(app: FastAPI) -> FakeStorage:
    fake = FakeStorage()
    app.dependency_overrides[storage_dependency] = fake.client
    return fake


def upload(client: TestClient, headers: dict[str, str], floor: str, data: bytes, ctype: str):
    return client.put(
        f"/api/admin/maps/floors/{floor}/image",
        content=data,
        headers={**headers, "Content-Type": ctype},
    )


def test_upload_a_plan(
    client: TestClient,
    db: Session,
    building: Building,
    storage: FakeStorage,
    as_admin: dict[str, str],
) -> None:
    # The type comes from the bytes, not from the header.
    response = upload(client, as_admin, "-1", images.png(1600, 900), "application/octet-stream")

    assert response.status_code == 200
    body = response.json()
    assert (body["floor"], body["width"], body["height"]) == ("-1", 1600, 900)
    assert body["image_url"].startswith("https://storage.test/storage/v1/object/sign/")
    [(path, (_, ctype))] = storage.objects.items()
    assert path.startswith(f"{building.id}/") and path.endswith(".png")
    assert ctype == "image/png"
    assert db.scalars(sa.select(ParkingMap)).one().image_path == path
    # The list signs the same 10-minute links as the guest page (design 6.2, CR-18).
    assert client.get("/api/admin/maps", headers=as_admin).status_code == 200
    signs = [c for c in storage.calls if "/object/sign" in c.url.path]
    assert {json.loads(c.content)["expiresIn"] for c in signs} == {600}


def test_replacing_a_plan_keeps_marked_spots_and_deletes_the_old_image(
    client: TestClient, spots: list[Spot], storage: FakeStorage, as_admin: dict[str, str]
) -> None:
    first = upload(client, as_admin, "-1", images.png(1600, 900), "image/png").json()
    square = [[0.1, 0.1], [0.2, 0.1], [0.2, 0.3], [0.1, 0.3]]
    client.put(
        f"/api/admin/maps/{first['id']}/positions",
        json={"positions": [{"spot_id": str(spots[0].id), "polygon": square}]},
        headers=as_admin,
    )
    old_paths = set(storage.objects)

    second = upload(client, as_admin, "-1", images.jpeg(1600, 900), "image/jpeg").json()

    assert second["id"] == first["id"]
    assert second["spots"] == [{"spot_id": str(spots[0].id), "number": "7", "polygon": square}]
    assert len(storage.objects) == 1
    assert not old_paths & set(storage.objects)  # a new path, so old links never show it


def test_upload_rejects_non_images_and_large_files(
    client: TestClient, db: Session, storage: FakeStorage, as_admin: dict[str, str]
) -> None:
    response = upload(client, as_admin, "-1", b"<svg onload='x'/>", "image/svg+xml")
    assert (response.status_code, code(response)) == (422, "IMAGE_INVALID")
    big = images.png(1600, 900) + b"\x00" * MAX_IMAGE_BYTES
    response = upload(client, as_admin, "-1", big, "image/png")
    assert (response.status_code, code(response)) == (413, "IMAGE_TOO_LARGE")
    assert storage.objects == {}
    assert db.scalar(sa.select(sa.func.count()).select_from(ParkingMap)) == 0


def test_storage_failure_saves_nothing(
    client: TestClient, db: Session, storage: FakeStorage, as_admin: dict[str, str]
) -> None:
    storage.fail_with = 500
    response = upload(client, as_admin, "-1", images.png(1600, 900), "image/png")
    assert (response.status_code, code(response)) == (503, "SERVICE_UNAVAILABLE")
    assert db.scalar(sa.select(sa.func.count()).select_from(ParkingMap)) == 0


def test_mark_spots_and_take_them_off(
    client: TestClient,
    db: Session,
    other_building: Building,
    spots: list[Spot],
    storage: FakeStorage,
    as_admin: dict[str, str],
) -> None:
    plan = upload(client, as_admin, "-1", images.png(1600, 900), "image/png").json()
    path = f"/api/admin/maps/{plan['id']}/positions"
    triangle = [[0.5, 0.5], [0.6, 0.5], [0.55, 0.6]]

    for bad in ([[0.1, 0.1], [1.5, 0.1], [0.1, 0.2]], [[0.1, 0.1], [0.2, 0.2]]):
        body = {"positions": [{"spot_id": str(spots[0].id), "polygon": bad}]}
        assert client.put(path, json=body, headers=as_admin).status_code == 422
    other = db.scalars(sa.select(Spot).where(Spot.building_id == other_building.id)).one()
    body = {"positions": [{"spot_id": str(other.id), "polygon": triangle}]}
    response = client.put(path, json=body, headers=as_admin)
    assert (response.status_code, code(response)) == (404, "SPOT_NOT_FOUND")

    body = {
        "positions": [
            {"spot_id": str(spots[0].id), "polygon": triangle},
            {"spot_id": str(spots[1].id), "polygon": triangle},
        ]
    }
    assert client.put(path, json=body, headers=as_admin).status_code == 204
    body = {"positions": [{"spot_id": str(spots[1].id), "polygon": None}]}
    assert client.put(path, json=body, headers=as_admin).status_code == 204

    [listed] = client.get("/api/admin/maps", headers=as_admin).json()
    assert [s["number"] for s in listed["spots"]] == ["7"]
    assert client.get("/api/admin/spots", headers=as_admin).json()[0]["map_id"] == plan["id"]


def test_delete_a_plan(
    client: TestClient,
    db: Session,
    spots: list[Spot],
    storage: FakeStorage,
    as_admin: dict[str, str],
) -> None:
    plan = upload(client, as_admin, "-1", images.png(1600, 900), "image/png").json()
    triangle = [[0.5, 0.5], [0.6, 0.5], [0.55, 0.6]]
    client.put(
        f"/api/admin/maps/{plan['id']}/positions",
        json={"positions": [{"spot_id": str(spots[0].id), "polygon": triangle}]},
        headers=as_admin,
    )

    assert client.delete(f"/api/admin/maps/{plan['id']}", headers=as_admin).status_code == 204

    assert storage.objects == {}
    db.expire_all()
    spot = db.get_one(Spot, spots[0].id)
    assert (spot.map_id, spot.map_polygon) == (None, None)
    response = client.delete(f"/api/admin/maps/{plan['id']}", headers=as_admin)
    assert (response.status_code, code(response)) == (404, "MAP_NOT_FOUND")


def test_another_buildings_plan_is_not_found(
    client: TestClient,
    db: Session,
    other_building: Building,
    storage: FakeStorage,
    as_admin: dict[str, str],
) -> None:
    plan = ParkingMap(building_id=other_building.id, floor="-1", image_path="x/y.png")
    plan.width = plan.height = 500
    db.add(plan)
    db.commit()
    assert client.get("/api/admin/maps", headers=as_admin).json() == []
    response = client.delete(f"/api/admin/maps/{plan.id}", headers=as_admin)
    assert (response.status_code, code(response)) == (404, "MAP_NOT_FOUND")
    body = {"positions": []}
    response = client.put(f"/api/admin/maps/{plan.id}/positions", json=body, headers=as_admin)
    assert (response.status_code, code(response)) == (404, "MAP_NOT_FOUND")
