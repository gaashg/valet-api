# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A person's own data: changing the name or phone, and "download my data" (design
review DR-12, design 6.6).

The export holds what the system keeps about the caller, and nothing about anyone else:
no other person's name, phone or id. Notifications and audit entries are given as kind
(or action) and time only, since their texts name other people.
"""

import uuid
from datetime import UTC, date, datetime, time
from typing import Annotated, Any

import sqlalchemy as sa
from pydantic import AfterValidator, BaseModel
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import (
    AuditLog,
    Availability,
    AvailabilityRule,
    Booking,
    Building,
    BuildingRequest,
    Notification,
    Profile,
    Role,
    Spot,
)
from app.models.enums import MemberRole, MemberStatus
from app.services import audit, notifications
from app.services.members import member_spots
from app.services.spots import building_spots, spot_numbers

# --- changing the name or phone --------------------------------------------------------


def record_consent(profile: Profile, *, version: int, adult: bool, now: datetime) -> None:
    """Record that the person agreed to privacy policy ``version`` (design review DR-16).
    The caller commits.

    The age is confirmed once, then kept. The version never goes down, so an old tab
    that agrees late doesn't undo a newer agreement.
    """
    if profile.adult_confirmed_at is None:
        if not adult:
            raise ApiError(422, "ADULT_REQUIRED")
        profile.adult_confirmed_at = now
    if profile.privacy_version is None or version >= profile.privacy_version:
        profile.privacy_version = version
        profile.privacy_accepted_at = now


def update_profile(
    db: Session, profile: Profile, *, full_name: str | None, phone: str | None, now: datetime
) -> list[str]:
    """Change what was given; ``None`` keeps the stored value. The caller commits.

    The audit entry names the fields, never the values. A name change tells the admins of
    each building where the person is active: they approved the person under the old name.
    """
    old_name = profile.full_name
    changed = []
    if full_name is not None and full_name != profile.full_name:
        profile.full_name = full_name
        changed.append("full_name")
    if phone is not None and phone != profile.phone:
        profile.phone = phone
        changed.append("phone")
    if not changed:
        return changed
    audit.record(
        db,
        action="profile.update",
        entity="profile",
        entity_id=profile.user_id,
        actor_id=profile.user_id,
        change={"fields": changed},
    )
    if "full_name" in changed and old_name:
        _tell_admins(db, profile.user_id, old_name, profile.full_name or "", now)
    return changed


def _tell_admins(db: Session, user_id: uuid.UUID, old: str, new: str, now: datetime) -> None:
    active = sa.select(Role.building_id).where(
        Role.user_id == user_id, Role.status == MemberStatus.ACTIVE
    )
    admins = db.execute(
        sa.select(Role.user_id, Role.building_id).where(
            Role.building_id.in_(active),
            Role.role == MemberRole.BUILDING_ADMIN,
            Role.status == MemberStatus.ACTIVE,
            Role.user_id != user_id,
        )
    ).all()
    for admin_id, building_id in admins:
        content = {"old": old, "name": new}
        notifications.notify(
            db, admin_id, "member_renamed", content, building_id=building_id, now=now
        )


# --- download my data -------------------------------------------------------------------


# Every time in UTC, whatever zone the database session gives.
Utc = Annotated[datetime, AfterValidator(lambda moment: moment.astimezone(UTC))]


class ExportProfile(BaseModel):
    full_name: str | None
    phone: str | None
    email: str
    theme: str
    preferred_channel: str
    channels: list[str]
    notification_prefs: dict[str, bool]
    push_devices: int
    telegram_connected: bool
    is_system_admin: bool
    privacy_version: int | None
    privacy_accepted_at: Utc | None
    adult_confirmed_at: Utc | None
    created_at: Utc


class ExportMembership(BaseModel):
    building: str
    role: MemberRole
    status: MemberStatus
    spots: list[str]
    joined_at: Utc
    status_changed_at: Utc


class ExportBooking(BaseModel):
    building: str
    spot: str
    start: Utc
    end: Utc
    status: str
    for_guest: bool
    created_at: Utc


class ExportWindow(BaseModel):
    building: str
    spot: str
    start: Utc
    end: Utc
    from_rule: bool
    created_at: Utc


class ExportRule(BaseModel):
    building: str
    spot: str
    weekdays: list[int]  # ISO: 1 = Monday ... 7 = Sunday
    start_time: time
    end_time: time
    valid_from: date
    valid_until: date | None
    created_at: Utc


class ExportRequest(BaseModel):
    building: str
    kind: str
    status: str
    quantity: int | None
    start: Utc | None
    end: Utc | None
    for_guests: bool
    note: str | None
    created_at: Utc


class ExportEntry(BaseModel):
    """A notification's kind, or an audit entry's action, and when."""

    what: str
    at: Utc


class DataExport(BaseModel):
    exported_at: Utc
    profile: ExportProfile
    memberships: list[ExportMembership]
    bookings: list[ExportBooking]
    windows: list[ExportWindow]
    rules: list[ExportRule]
    requests: list[ExportRequest]
    notifications: list[ExportEntry]
    audit: list[ExportEntry]


def export(db: Session, profile: Profile, now: datetime) -> DataExport:
    user_id = profile.user_id
    rows = db.execute(
        sa.select(Role, Building)
        .join(Building, Building.id == Role.building_id)
        .where(Role.user_id == user_id)
        .order_by(Building.name)
    ).all()
    names = {building.id: building.name for _, building in rows}
    memberships = [
        ExportMembership(
            building=building.name,
            role=role.role,
            status=role.status,
            spots=spot_numbers(member_spots(building_spots(db, building.id), role)),
            joined_at=role.created_at,
            status_changed_at=role.status_changed_at,
        )
        for role, building in rows
    ]
    return DataExport(
        exported_at=now,
        profile=_profile(profile),
        memberships=memberships,
        bookings=_bookings(db, user_id),
        windows=_windows(db, user_id, names),
        rules=_rules(db, user_id, names),
        requests=_requests(db, user_id),
        notifications=[
            ExportEntry(what=kind, at=at)
            for kind, at in db.execute(
                sa.select(Notification.kind, Notification.created_at)
                .where(Notification.recipient_id == user_id)
                .order_by(Notification.created_at)
            )
        ],
        audit=[
            ExportEntry(what=action, at=at)
            for action, at in db.execute(
                sa.select(AuditLog.action, AuditLog.created_at)
                .where(AuditLog.actor_id == user_id)
                .order_by(AuditLog.id)
            )
        ],
    )


def _profile(profile: Profile) -> ExportProfile:
    return ExportProfile(
        full_name=profile.full_name,
        phone=profile.phone,
        email=profile.email,
        theme=profile.theme,
        preferred_channel=profile.preferred_channel,
        channels=[c.value for c in notifications.chosen_channels(profile)],
        notification_prefs=notifications.prefs_of(profile),
        push_devices=len(profile.push_subscriptions or []),
        telegram_connected=profile.telegram_chat_id is not None,
        is_system_admin=profile.is_system_admin,
        privacy_version=profile.privacy_version,
        privacy_accepted_at=profile.privacy_accepted_at,
        adult_confirmed_at=profile.adult_confirmed_at,
        created_at=profile.created_at,
    )


def _with_spot(model: Any) -> sa.Select[Any]:
    return (
        sa.select(model, Spot.number, Building.name)
        .join(Spot, Spot.id == model.spot_id)
        .join(Building, Building.id == model.building_id)
    )


def _bookings(db: Session, user_id: uuid.UUID) -> list[ExportBooking]:
    query = _with_spot(Booking).where(Booking.user_id == user_id).order_by(Booking.period)
    return [
        ExportBooking(
            building=building,
            spot=spot,
            start=booking.period.lower,
            end=booking.period.upper,
            status=booking.status,
            for_guest=booking.for_guest,
            created_at=booking.created_at,
        )
        for booking, spot, building in db.execute(query)
    ]


def _created_by(db: Session, model: Any, user_id: uuid.UUID, names: dict) -> list[Any]:
    """Rows the person created. ``created_by`` is encrypted, so it is compared here,
    on the rows of the buildings the person belongs or belonged to."""
    query = _with_spot(model).where(model.building_id.in_(list(names))).order_by(model.created_at)
    return [row for row in db.execute(query) if row[0].created_by == str(user_id)]


def _windows(db: Session, user_id: uuid.UUID, names: dict) -> list[ExportWindow]:
    return [
        ExportWindow(
            building=building,
            spot=spot,
            start=window.period.lower,
            end=window.period.upper,
            from_rule=window.rule_id is not None,
            created_at=window.created_at,
        )
        for window, spot, building in _created_by(db, Availability, user_id, names)
    ]


def _rules(db: Session, user_id: uuid.UUID, names: dict) -> list[ExportRule]:
    return [
        ExportRule(
            building=building,
            spot=spot,
            weekdays=rule.weekdays,
            start_time=rule.start_time,
            end_time=rule.end_time,
            valid_from=rule.valid_from,
            valid_until=rule.valid_until,
            created_at=rule.created_at,
        )
        for rule, spot, building in _created_by(db, AvailabilityRule, user_id, names)
    ]


def _requests(db: Session, user_id: uuid.UUID) -> list[ExportRequest]:
    query = (
        sa.select(BuildingRequest, Building.name)
        .join(Building, Building.id == BuildingRequest.building_id)
        .where(BuildingRequest.requester_id == user_id)
        .order_by(BuildingRequest.created_at)
    )
    return [
        ExportRequest(
            building=building,
            kind=request.kind,
            status=request.status,
            quantity=request.quantity,
            start=request.period.lower if request.period else None,
            end=request.period.upper if request.period else None,
            for_guests=request.for_guests,
            note=request.note,
            created_at=request.created_at,
        )
        for request, building in db.execute(query)
    ]
