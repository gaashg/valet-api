# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The system admin's screen: global retention values and building admins (design 7.1, 7.2
item 8). The system admin sees no bookings and no residents' details, only the names of
building admins, whom they appoint."""

import uuid
from datetime import datetime, timedelta
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, Field, create_model

from app import config
from app.auth.access import DbSession, SystemAdmin, require_fresh_mfa
from app.errors import ApiError, error_responses
from app.models import (
    RETENTION_KEYS,
    Building,
    BuildingSettings,
    Notification,
    Profile,
    Role,
    SecurityEvent,
    Spot,
    SystemOnlySettings,
)
from app.models.enums import MemberRole, MemberStatus
from app.services import database_size, mail_budget, members, retention
from app.services.accounts import MAX_EMAIL_LENGTH, clean_email, find_profile
from app.services.notifications import DEVICE_CHANNELS
from app.services.settings import set_system_values, system_values
from app.timeslots import Now

router = APIRouter(prefix="/system", tags=["system"])

SYSTEM_ERRORS = error_responses(401, 403)

_FIELDS = BuildingSettings.model_fields | SystemOnlySettings.model_fields

# Each retention value: -1 (not set, every building uses its own) or within the bounds of
# the building setting. The audit log's has no building value: -1 means the default.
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
    defaults = BuildingSettings().model_dump() | SystemOnlySettings().model_dump()
    return SystemSettingsView(
        values=SystemSettingsOut(**system_values(db)),
        building_defaults=SystemSettingsOut(**{k: defaults[k] for k in RETENTION_KEYS}),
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
    building_id: uuid.UUID, body: AppointIn, admin: SystemAdmin, db: DbSession, now: Now
) -> SystemBuildingOut:
    """Make an existing account a building admin. They join the building if they are not
    in it yet, and need two-factor login to act as admin.

    Needs a two-factor code from the last 5 minutes (open issue 21): 403 MFA_FRESH_REQUIRED,
    before the email is looked up.
    """
    require_fresh_mfa(admin.principal)
    building = _building(db, building_id)
    email = clean_email(body.email)
    profile = find_profile(db, email) if email else None
    if profile is None:
        raise ApiError(404, "ACCOUNT_NOT_FOUND")
    members.appoint_admin(db, building.id, profile.user_id, actor_id=admin.profile.user_id, now=now)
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


# --- usage against the free tiers, and faults (design 7.2 item 8, 13, screen 22) ---------

MB = 1024 * 1024
STORAGE_LIMIT = 1024 * MB  # Supabase free: 1 GB of file storage
ACTIVE_USERS_LIMIT = 50_000  # Supabase free: monthly active users
EMAILS_PER_DAY_LIMIT = 500  # Gmail: recipients a day
FAULT_DAYS = 7


class TableSizeOut(BaseModel):
    name: str  # "bookings", or "<schema>.<table>" outside public
    bytes: int


class UsageOut(BaseModel):
    database_bytes: int
    database_limit_bytes: int
    # From here the tick tells the system admins, once a day (DR-14).
    database_alert_bytes: int
    # The largest tables in every schema, with indexes; None when the catalog wasn't read.
    largest_tables: list[TableSizeOut] | None
    # None where the database has no Supabase schemas (local development).
    storage_bytes: int | None
    storage_limit_bytes: int
    # Signed in over the last 30 days, where the role may read auth.users. Otherwise every
    # account: in production too, since app_rw may not (ops/db-roles.sql, part 2).
    active_users: int
    active_users_limit: int
    # Emails counted in the last 24 hours (CR-21): sign-in emails, notifications and
    # invites, all through the one Gmail account.
    emails_today: int
    emails_limit: int
    last_tick: datetime | None  # every 5 minutes; much older means the scheduler stopped
    last_ok_tick: datetime | None  # the last tick with every job passing
    notifications_failed: int  # over the last 7 days: no channel took them
    notifications_retrying: int


def _optional_count(db: DbSession, sql: str, **params: object) -> int | None:
    """A query on a Supabase schema, which a plain PostgreSQL doesn't have."""
    try:
        with db.begin_nested():
            return int(db.scalar(sa.text(sql), params) or 0)
    except sa.exc.DBAPIError:
        return None


@router.get("/usage", response_model=UsageOut, responses=SYSTEM_ERRORS)
def usage(_: SystemAdmin, db: DbSession, now: Now) -> UsageOut:
    """Usage against the free tiers. Vercel's is in its own dashboard (design 13)."""
    database = database_size.database_bytes(db)
    largest = database_size.largest_tables(db)
    storage = _optional_count(
        db,
        "SELECT sum((metadata->>'size')::bigint) FROM storage.objects WHERE bucket_id = :bucket",
        bucket=config.get_settings().storage_bucket,
    )
    active = _optional_count(
        db,
        "SELECT count(*) FROM auth.users WHERE last_sign_in_at > :since",
        since=now - timedelta(days=30),
    )
    if active is None:
        active = int(db.scalar(sa.select(sa.func.count()).select_from(Profile)) or 0)

    def notifications(*conditions: sa.ColumnElement[bool]) -> int:
        query = sa.select(sa.func.count()).select_from(Notification).where(*conditions)
        return int(db.scalar(query) or 0)

    def outcome(key: str) -> sa.ColumnElement[str]:
        return sa.func.coalesce(Notification.delivery[key].astext, "")

    keys = [channel.value for channel in DEVICE_CHANNELS] + ["email"]
    sent = sa.or_(*(outcome(key) == "sent" for key in keys))
    # "too_large" isn't retried, but nothing reached the device: the admin should see it.
    failed = sa.or_(*(outcome(key).in_(("failed", "too_large")) for key in keys))
    recent = Notification.created_at > now - timedelta(days=FAULT_DAYS)
    return UsageOut(
        database_bytes=database,
        database_limit_bytes=database_size.LIMIT,
        database_alert_bytes=database_size.alert_bytes(),
        largest_tables=None
        if largest is None
        else [TableSizeOut(name=t.name, bytes=t.bytes) for t in largest],
        storage_bytes=storage,
        storage_limit_bytes=STORAGE_LIMIT,
        active_users=active,
        active_users_limit=ACTIVE_USERS_LIMIT,
        emails_today=mail_budget.counted(db, now),
        emails_limit=EMAILS_PER_DAY_LIMIT,
        last_tick=retention.last_tick(db),
        last_ok_tick=retention.last_tick(db, retention.HEALTHY_KEY),
        notifications_failed=notifications(
            recent, outcome("state") == "done", failed, sa.not_(sent)
        ),
        notifications_retrying=notifications(recent, outcome("state") == "retry"),
    )


class SecurityEventOut(BaseModel):
    kind: str
    created_at: datetime
    building_id: uuid.UUID | None
    user_id: uuid.UUID | None
    # Never personal: a route template, an error code; for a failed tick job, the job,
    # the exception class and the code line (DR-8).
    detail: dict[str, str | int | None] | None


@router.get("/security-events", response_model=list[SecurityEventOut], responses=SYSTEM_ERRORS)
def security_event_list(
    _: SystemAdmin,
    db: DbSession,
    kind: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[SecurityEventOut]:
    """The newest security events first, of one kind if given (DR-8)."""
    query = sa.select(SecurityEvent).order_by(SecurityEvent.id.desc()).limit(limit)
    if kind is not None:
        query = query.where(SecurityEvent.kind == kind)
    return [
        SecurityEventOut(
            kind=e.kind,
            created_at=e.created_at,
            building_id=e.building_id,
            user_id=e.user_id,
            detail=e.detail,
        )
        for e in db.scalars(query)
    ]
