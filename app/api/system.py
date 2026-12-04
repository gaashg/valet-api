"""The system admin's screen: global retention values and building admins (design 7.1, 7.2
item 8). The system admin sees no bookings and no residents' details, only the names of
building admins, whom they appoint."""

import uuid
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Response
from pydantic import BaseModel, Field, create_model

from app.auth.access import DbSession, SystemAdmin
from app.errors import ApiError, error_responses
from app.models import RETENTION_KEYS, Building, BuildingSettings, Profile, Role, Spot
from app.models.enums import MemberRole, MemberStatus
from app.services import members
from app.services.accounts import MAX_EMAIL_LENGTH, clean_email, find_profile
from app.services.settings import set_system_values, system_values

router = APIRouter(prefix="/system", tags=["system"])

SYSTEM_ERRORS = error_responses(401, 403)

_FIELDS = BuildingSettings.model_fields

# Each retention value: -1 (not set, every building uses its own) or within the bounds of
# the building setting.
SystemSettingsOut = create_model(  # type: ignore[call-overload]
    "SystemSettingsOut", **{key: (int, ...) for key in RETENTION_KEYS}
)
SystemSettingsIn = create_model(  # type: ignore[call-overload]
    "SystemSettingsIn",
    **{
        key: (Literal[-1] | Annotated[int, *_FIELDS[key].metadata] | None, None)
        for key in RETENTION_KEYS
    },
)


class SystemSettingsView(BaseModel):
    values: SystemSettingsOut  # type: ignore[valid-type]
    # A building's own value applies where the global one is -1; these are the defaults.
    building_defaults: SystemSettingsOut  # type: ignore[valid-type]


def _settings_view(db: DbSession) -> SystemSettingsView:
    defaults = BuildingSettings()
    return SystemSettingsView(
        values=SystemSettingsOut(**system_values(db)),
        building_defaults=SystemSettingsOut(**{k: getattr(defaults, k) for k in RETENTION_KEYS}),
    )


@router.get("/settings", response_model=SystemSettingsView, responses=SYSTEM_ERRORS)
def get_settings(_: SystemAdmin, db: DbSession) -> SystemSettingsView:
    return _settings_view(db)


@router.put(
    "/settings", response_model=SystemSettingsView, responses=error_responses(401, 403, 422)
)
def put_settings(
    body: SystemSettingsIn,  # type: ignore[valid-type]
    admin: SystemAdmin,
    db: DbSession,
) -> SystemSettingsView:
    """Set global values. Only the keys sent change; -1 clears one."""
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if changes:
        set_system_values(db, admin.profile.user_id, changes)
        db.commit()
    return _settings_view(db)


class AdminOut(BaseModel):
    user_id: uuid.UUID
    full_name: str | None
    status: MemberStatus


class SystemBuildingOut(BaseModel):
    id: uuid.UUID
    name: str
    active_members: int
    spots: int
    admins: list[AdminOut]


def _building_out(db: DbSession, building: Building) -> SystemBuildingOut:
    active = db.scalar(
        sa.select(sa.func.count()).where(
            Role.building_id == building.id, Role.status == MemberStatus.ACTIVE
        )
    )
    spots = db.scalar(sa.select(sa.func.count()).where(Spot.building_id == building.id))
    admins = db.execute(
        sa.select(Role.user_id, Role.status, Profile.full_name)
        .join(Profile, Profile.user_id == Role.user_id)
        .where(Role.building_id == building.id, Role.role == MemberRole.BUILDING_ADMIN)
        .order_by(Profile.full_name)
    ).all()
    return SystemBuildingOut(
        id=building.id,
        name=building.name,
        active_members=active or 0,
        spots=spots or 0,
        admins=[AdminOut(user_id=u, full_name=n, status=s) for u, s, n in admins],
    )


@router.get("/buildings", response_model=list[SystemBuildingOut], responses=SYSTEM_ERRORS)
def list_buildings(_: SystemAdmin, db: DbSession) -> list[SystemBuildingOut]:
    buildings = db.scalars(sa.select(Building).order_by(Building.name))
    return [_building_out(db, building) for building in buildings]


def _building(db: DbSession, building_id: uuid.UUID) -> Building:
    building = db.get(Building, building_id)
    if building is None:
        raise ApiError(404, "BUILDING_NOT_FOUND")
    return building


class AppointIn(BaseModel):
    email: str = Field(max_length=MAX_EMAIL_LENGTH)


@router.post(
    "/buildings/{building_id}/admins",
    response_model=SystemBuildingOut,
    responses=error_responses(401, 403, 404, 422),
)
def appoint_admin(
    building_id: uuid.UUID, body: AppointIn, admin: SystemAdmin, db: DbSession
) -> SystemBuildingOut:
    """Make an existing account a building admin. They join the building if they are not
    in it yet, and need two-factor login to act as admin."""
    building = _building(db, building_id)
    email = clean_email(body.email)
    profile = find_profile(db, email) if email else None
    if profile is None:
        raise ApiError(404, "ACCOUNT_NOT_FOUND")
    members.appoint_admin(db, building.id, profile.user_id, actor_id=admin.profile.user_id)
    db.commit()
    return _building_out(db, building)


@router.post(
    "/buildings/{building_id}/admins/{user_id}/remove",
    status_code=204,
    response_class=Response,
    responses=error_responses(401, 403, 404),
)
def remove_admin(
    building_id: uuid.UUID, user_id: uuid.UUID, admin: SystemAdmin, db: DbSession
) -> None:
    """The building admin becomes a resident of the building again."""
    building = _building(db, building_id)
    members.remove_admin(db, building.id, user_id, actor_id=admin.profile.user_id)
    db.commit()
