# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building admin: the dashboard, the building code and settings (design 7.1, 7.2)."""

import uuid
from datetime import datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from fastapi import APIRouter
from pydantic import BaseModel, create_model
from sqlalchemy.dialects.postgresql import Range

from app.auth.access import BuildingAdmin, DbSession
from app.errors import ApiError, error_responses
from app.models import Booking, BuildingRequest, BuildingSettings, JoinRequest, Role, Spot
from app.models.enums import BLOCKING_BOOKING_STATUSES, BookingStatus, MemberStatus, RequestStatus
from app.services import audit, notifications
from app.services.buildings import BuildingName, save_name
from app.services.members import new_join_code
from app.services.settings import effective_settings, locked_fields, update_building_settings
from app.timeslots import Now

router = APIRouter(prefix="/admin", tags=["admin"])

ADMIN_ERRORS = error_responses(401, 403)


class DashboardOut(BaseModel):
    pending_members: int
    active_members: int
    active_spots: int
    open_requests: int
    overstays: int
    # Spots with a booking at some point today, in the building's time zone.
    booked_today: int


@router.get("/dashboard", response_model=DashboardOut, responses=ADMIN_ERRORS)
def dashboard(admin: BuildingAdmin, db: DbSession, now: Now) -> DashboardOut:
    building = admin.building
    zone = ZoneInfo(building.timezone)
    today = now.astimezone(zone).date()
    day = Range(
        datetime.combine(today, time(), zone), datetime.combine(today + timedelta(1), time(), zone)
    )
    members = dict(
        db.execute(
            sa.select(Role.status, sa.func.count())
            .where(Role.building_id == building.id)
            .group_by(Role.status)
        ).all()
    )

    def count(query: sa.Select) -> int:
        return db.scalar(sa.select(sa.func.count()).select_from(query.subquery())) or 0

    return DashboardOut(
        # Join requests from people with no account wait like pending members (issue 13).
        pending_members=members.get(MemberStatus.PENDING, 0)
        + count(sa.select(JoinRequest.id).where(JoinRequest.building_id == building.id)),
        active_members=members.get(MemberStatus.ACTIVE, 0),
        active_spots=count(
            sa.select(Spot.id).where(Spot.building_id == building.id, Spot.is_active)
        ),
        open_requests=count(
            sa.select(BuildingRequest.id).where(
                BuildingRequest.building_id == building.id,
                BuildingRequest.status == RequestStatus.OPEN,
            )
        ),
        overstays=count(
            sa.select(Booking.id).where(
                Booking.building_id == building.id, Booking.status == BookingStatus.OVERSTAY
            )
        ),
        booked_today=count(
            sa.select(Booking.spot_id)
            .where(
                Booking.building_id == building.id,
                Booking.status.in_(BLOCKING_BOOKING_STATUSES),
                Booking.period.overlaps(day),
            )
            .distinct()
        ),
    )


class BuildingOut(BaseModel):
    id: uuid.UUID
    name: str
    # False until a building admin saves the name: the admin area asks for it first.
    named: bool
    join_code: str
    timezone: str


@router.get("/building", response_model=BuildingOut, responses=ADMIN_ERRORS)
def get_building(admin: BuildingAdmin) -> BuildingOut:
    building = admin.building
    return BuildingOut(
        id=building.id,
        name=building.name,
        named=building.named_at is not None,
        join_code=building.join_code,
        timezone=building.timezone,
    )


class BuildingNameIn(BaseModel):
    name: BuildingName


@router.put("/building/name", response_model=BuildingOut, responses=error_responses(401, 403, 422))
def save_building_name(
    body: BuildingNameIn, admin: BuildingAdmin, db: DbSession, now: Now
) -> BuildingOut:
    """Name the building on first opening the admin area, or rename it later. The name
    shows in emails, notifications, the join screen and the guest page: 2 to 60
    characters, with no line breaks or direction marks (422 VALIDATION_ERROR)."""
    save_name(db, admin.building, admin.user_id, body.name, now)
    db.commit()
    return get_building(admin)


@router.post("/building/join-code", response_model=BuildingOut, responses=ADMIN_ERRORS)
def rotate_join_code(admin: BuildingAdmin, db: DbSession) -> BuildingOut:
    """A new building code. The old one stops working at once; invites are not affected."""
    building = admin.building
    building.join_code = new_join_code()
    audit.record(
        db,
        action="building.join_code",
        entity="building",
        entity_id=building.id,
        building_id=building.id,
        actor_id=admin.user_id,
    )
    db.commit()
    return get_building(admin)


class AdminSettingsOut(BaseModel):
    values: BuildingSettings  # what the building runs with, global values included
    defaults: BuildingSettings
    locked: list[str]  # set by the system admin for every building; read-only here


# Every field of BuildingSettings, optional. Only the fields sent change.
SettingsPatch = create_model(  # type: ignore[call-overload]
    "SettingsPatch",
    **{
        name: (Annotated[info.annotation | None, *info.metadata], None)
        for name, info in BuildingSettings.model_fields.items()
    },
)


def _settings_out(admin: BuildingAdmin, db: DbSession) -> AdminSettingsOut:
    return AdminSettingsOut(
        values=effective_settings(db, admin.building),
        defaults=BuildingSettings(),
        locked=locked_fields(db),
    )


@router.get("/settings", response_model=AdminSettingsOut, responses=ADMIN_ERRORS)
def get_settings(admin: BuildingAdmin, db: DbSession) -> AdminSettingsOut:
    return _settings_out(admin, db)


@router.patch(
    "/settings", response_model=AdminSettingsOut, responses=error_responses(401, 403, 409, 422)
)
def patch_settings(
    body: SettingsPatch,  # type: ignore[valid-type]
    admin: BuildingAdmin,
    db: DbSession,
    now: Now,
) -> AdminSettingsOut:
    changes = body.model_dump(exclude_unset=True)
    if any(value is None for value in changes.values()):
        raise ApiError(422, "VALIDATION_ERROR")
    update_building_settings(db, admin.building, admin.user_id, changes, now)
    db.commit()
    notifications.send_pending(db, now)
    return _settings_out(admin, db)
