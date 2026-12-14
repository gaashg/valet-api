# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Joining a building, invites and member status changes (design 7.2, 7.3, 8.7).

Lock order, to avoid deadlocks: an invite, then the building's spots, then roles.
"""

import hashlib
import re
import secrets
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated

import sqlalchemy as sa
from pydantic import AfterValidator, BaseModel, StringConstraints
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import ApiError
from app.models import AuditLog, Building, Invite, Profile, Role, Spot
from app.models.enums import InviteKind, MemberRole, MemberStatus
from app.services import audit, departure, notifications, parking_requests
from app.services.settings import effective_settings
from app.services.spots import (
    assign,
    building_spots,
    residents_of,
    spot_numbers,
    spots_held_by,
    unassign,
)

INVITE_DAYS = 7
MAX_SPOTS_PER_REQUEST = 10
JOIN_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I
JOIN_CODE_LENGTH = 8

_PHONE = re.compile(r"\+?[0-9]{9,15}")


def _clean_phone(value: str) -> str:
    phone = re.sub(r"[\s\-().]", "", value)
    if not _PHONE.fullmatch(phone):
        raise ValueError("not a phone number")
    return phone


FullName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
Phone = Annotated[str, StringConstraints(max_length=30), AfterValidator(_clean_phone)]


class Contact(BaseModel):
    """What every resident gives on joining (design 7.3, item 1)."""

    full_name: FullName
    phone: Phone


def set_contact(profile: Profile, contact: Contact) -> None:
    profile.full_name = contact.full_name
    profile.phone = contact.phone


def _set_status(role: Role, status: MemberStatus, now: datetime) -> None:
    role.status = status
    role.status_changed_at = now


def _forget_if_unattached(
    db: Session, building_id: uuid.UUID, user_id: uuid.UUID, now: datetime
) -> None:
    """After a rejection: someone with no other building loses their name and phone at
    once, and the account is deleted 30 days later (CR-13, design 6.6 item 4)."""
    other = sa.select(Role.user_id).where(Role.user_id == user_id, Role.building_id != building_id)
    if db.scalar(other.limit(1)) is not None:
        return
    profile = db.get_one(Profile, user_id)
    profile.full_name = None
    profile.phone = None
    profile.orphaned_at = now


def _lock_role(db: Session, building_id: uuid.UUID, user_id: uuid.UUID) -> Role | None:
    return db.scalar(
        sa.select(Role)
        .where(Role.building_id == building_id, Role.user_id == user_id)
        .with_for_update()
    )


def requested_spots(spots: Iterable[Spot], role: Role) -> list[Spot]:
    """The spots a pending resident asked for that still exist (open issue 4)."""
    wanted = set(role.requested_spots or [])
    return [spot for spot in spots if str(spot.id) in wanted]


def member_spots(spots: Iterable[Spot], role: Role) -> list[Spot]:
    """The spots to show for a member: the ones held, and for a pending request, the
    ones asked for."""
    spots = list(spots)
    held = spots_held_by(spots, role.user_id)
    if role.status != MemberStatus.PENDING:
        return held
    return held + [spot for spot in requested_spots(spots, role) if spot not in held]


def pick_spots(spots: Iterable[Spot], numbers: Iterable[str]) -> list[Spot]:
    """The active spots with these numbers. Any unknown number fails the whole request."""
    by_number = {spot.number: spot for spot in spots if spot.is_active}
    picked: dict[str, Spot] = {}
    for number in numbers:
        spot = by_number.get(number.strip())
        if spot is None:
            raise ApiError(400, "SPOT_NOT_FOUND")
        picked[spot.number] = spot
    return list(picked.values())


# --- join with the building code ------------------------------------------------------


def new_join_code() -> str:
    return "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LENGTH))


def find_building(db: Session, join_code: str) -> Building:
    """Codes are compared without case, so "ab12" works for "AB12"."""
    code = join_code.strip().upper()
    building = db.scalar(sa.select(Building).where(sa.func.upper(Building.join_code) == code))
    if not code or building is None:
        raise ApiError(400, "INVALID_JOIN_CODE")
    return building


def join(
    db: Session,
    profile: Profile,
    join_code: str,
    spot_numbers: list[str],
    contact: Contact,
    now: datetime,
) -> tuple[Role, Building]:
    """A new pending member. The spots they chose stay on the request, and pass to them
    only when an admin approves (open issue 4).

    A resident who left the building may join again. The building's admins are told.
    """
    building = find_building(db, join_code)
    spots = building_spots(db, building.id, for_update=True)
    chosen = pick_spots(spots, spot_numbers)
    role = _lock_role(db, building.id, profile.user_id)
    if role is not None and role.status != MemberStatus.LEFT:
        raise ApiError(409, "ALREADY_MEMBER")
    if role is None:
        role = Role(user_id=profile.user_id, building_id=building.id)
        db.add(role)
    role.role = MemberRole.RESIDENT
    _set_status(role, MemberStatus.PENDING, now)
    set_contact(profile, contact)
    profile.orphaned_at = None
    role.requested_spots = [str(spot.id) for spot in chosen] or None
    audit.record(
        db,
        action="member.join",
        entity="role",
        entity_id=profile.user_id,
        building_id=building.id,
        actor_id=profile.user_id,
        change={"spots": [spot.number for spot in chosen]},
    )
    notifications.notify_admins(db, building.id, "join_request", now)
    return role, building


# --- invites --------------------------------------------------------------------------


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def invite_link(token: str) -> str:
    """The token is in the fragment, so it never reaches a server log."""
    return f"{get_settings().app_base_url.rstrip('/')}/invite#{token}"


def _refuse_replacing_admins(
    db: Session, building_id: uuid.UUID, holders: set[uuid.UUID], inviter: uuid.UUID | None
) -> None:
    """A replace invite removes the spots' holders (CR-2). The same rule when the invite
    is made and when it is accepted, since roles may change in between:

    - another building admin, or a system admin, is never removed this way: only the
      system admin replaces a building admin;
    - the inviting admin may replace themselves (moving out), unless they are the
      building's last active admin.
    """
    others = holders - {inviter}
    if others:
        admins = db.scalar(
            sa.select(sa.func.count())
            .select_from(Role)
            .where(
                Role.building_id == building_id,
                Role.user_id.in_(others),
                Role.role == MemberRole.BUILDING_ADMIN,
            )
        )
        system = db.scalar(
            sa.select(sa.func.count())
            .select_from(Profile)
            .where(Profile.user_id.in_(others), Profile.is_system_admin)
        )
        if admins or system:
            raise ApiError(409, "SPOT_HELD_BY_ADMIN")
    if inviter is None or inviter not in holders:
        return
    admins = set(
        db.scalars(
            sa.select(Role.user_id).where(
                Role.building_id == building_id,
                Role.role == MemberRole.BUILDING_ADMIN,
                Role.status == MemberStatus.ACTIVE,
            )
        )
    )
    if inviter in admins and not admins - {inviter}:
        raise ApiError(409, "LAST_ADMIN")


def split_holders(
    spots: list[Spot], chosen: list[Spot], holders: set[uuid.UUID]
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """A "replace" invite (open issue 3): ``(leaving, staying)``. A holder whose every
    spot is in the invite leaves the building; one who holds another spot stays, and
    loses only the invite's spots."""
    chosen_ids = {spot.id for spot in chosen}
    leaving = {
        user_id
        for user_id in holders
        if {spot.id for spot in spots_held_by(spots, user_id)} <= chosen_ids
    }
    return leaving, holders - leaving


def _pass_spots(
    db: Session,
    building: Building,
    chosen: list[Spot],
    staying: set[uuid.UUID],
    *,
    actor_id: uuid.UUID,
    now: datetime,
) -> None:
    """Holders who keep another spot lose the invite's spots, and are told which passed.
    A spot left with no resident loses its windows, rules and future bookings, as when its
    only resident leaves. Runs after the leavers' departure, which released the spots
    that only leavers held."""
    touched = [spot for spot in chosen if residents_of(spot) & staying]
    for user_id in sorted(staying):
        lost = [spot for spot in touched if user_id in residents_of(spot)]
        for spot in lost:
            unassign(spot, user_id)
            notifications.notify(
                db, user_id, "spot_passed", {"spot": spot.number}, building_id=building.id, now=now
            )
        audit.record(
            db,
            action="member.spots_passed",
            entity="role",
            entity_id=user_id,
            building_id=building.id,
            actor_id=actor_id,
            change={"spots": spot_numbers(lost)},
        )
    for spot in touched:
        if not residents_of(spot):
            departure.release_spot(db, building, spot, actor_id=actor_id, now=now)


def create_invite(
    db: Session,
    building: Building,
    admin_id: uuid.UUID,
    kind: InviteKind,
    spot_numbers: list[str],
    now: datetime,
) -> tuple[Invite, str]:
    """A one-time link, valid for a week. Returns the invite and the token (shown once)."""
    spots = building_spots(db, building.id)
    chosen = pick_spots(spots, spot_numbers)
    if len(chosen) > effective_settings(db, building).max_spots_per_invite:
        raise ApiError(400, "INVITE_TOO_MANY_SPOTS")
    if kind == InviteKind.REPLACE:
        if not chosen:
            raise ApiError(400, "REPLACE_NEEDS_SPOT")
        leaving, _ = split_holders(spots, chosen, set().union(*map(residents_of, chosen)))
        _refuse_replacing_admins(db, building.id, leaving, admin_id)
    token = secrets.token_urlsafe(16)  # 128 bits
    invite = Invite(
        building_id=building.id,
        spot_ids=[spot.id for spot in chosen],
        kind=kind,
        token_hash=hash_token(token),
        expires_at=now + timedelta(days=INVITE_DAYS),
        invited_by=admin_id,
    )
    db.add(invite)
    db.flush()
    audit.record(
        db,
        action="invite.create",
        entity="invite",
        entity_id=invite.id,
        building_id=building.id,
        actor_id=admin_id,
        change={"kind": kind.value, "spots": [spot.number for spot in chosen]},
    )
    return invite, token


def find_open_invite(db: Session, token: str, now: datetime, *, for_update: bool = False) -> Invite:
    query = sa.select(Invite).where(Invite.token_hash == hash_token(token))
    if for_update:
        query = query.with_for_update()
    invite = db.scalar(query)
    if invite is None or invite.used_at is not None or invite.expires_at <= now:
        raise ApiError(400, "INVITE_INVALID")
    return invite


def invite_spots(spots: Iterable[Spot], invite: Invite) -> list[Spot]:
    """The invite's spots that still exist and are active. Empty once it is used."""
    wanted = set(invite.spot_ids or [])
    return [spot for spot in spots if spot.id in wanted and spot.is_active]


def used_invite_spots(db: Session, invites: Iterable[Invite]) -> dict[uuid.UUID, list[str]]:
    """The spot numbers each used invite gave, from its encrypted ``invite.accept`` entry."""
    ids = {str(invite.id): invite.id for invite in invites if invite.used_at is not None}
    if not ids:
        return {}
    entries = db.scalars(
        sa.select(AuditLog).where(
            AuditLog.action == "invite.accept",
            AuditLog.entity == "invite",
            AuditLog.entity_id.in_(ids),
        )
    )
    return {ids[e.entity_id]: list((e.change or {}).get("spots", [])) for e in entries}


def accept_invite(
    db: Session, profile: Profile, token: str, contact: Contact, now: datetime
) -> tuple[Role, Building]:
    """The invited resident is active at once (design 7.3, item 5).

    With a "replace" invite, everyone else assigned to the invite's spots loses them
    (open issue 3). Those left with no spot leave the building, with everything that
    follows (``app.services.departure``); those who keep another spot stay, and are told.
    The spots then have no windows, rules or future bookings left, and pass to the new
    resident.
    """
    invite = find_open_invite(db, token, now, for_update=True)
    building = db.get_one(Building, invite.building_id)
    holders_before: set[uuid.UUID] = set()
    if invite.kind == InviteKind.REPLACE:
        # The people who may leave, read before the spots are locked: their open requests
        # are locked first (app/services/locking.py).
        unlocked = invite_spots(building_spots(db, building.id), invite)
        holders_before = set().union(*map(residents_of, unlocked)) - {profile.user_id}
        parking_requests.lock_open(db, building.id, sorted(holders_before))
    spots = building_spots(db, building.id, for_update=True)
    chosen = invite_spots(spots, invite)

    role = _lock_role(db, building.id, profile.user_id)
    if role is not None and role.status == MemberStatus.SUSPENDED:
        raise ApiError(403, "NOT_ACTIVE_MEMBER")

    replaced: set[uuid.UUID] = set()
    staying: set[uuid.UUID] = set()
    if invite.kind == InviteKind.REPLACE:
        holders = set().union(*map(residents_of, chosen)) - {profile.user_id}
        if not holders <= holders_before:  # someone was assigned in between
            raise ApiError(409, "TRY_AGAIN")
        replaced, staying = split_holders(spots, chosen, holders)
        # Checked again here: someone may have become an admin since the invite was made.
        _refuse_replacing_admins(db, building.id, replaced, invite.invited_by)
        for user_id in sorted(replaced):
            _leave(
                db, building, spots, user_id, actor_id=profile.user_id, reason="replaced", now=now
            )
        _pass_spots(db, building, chosen, staying, actor_id=profile.user_id, now=now)

    if role is None:
        role = Role(user_id=profile.user_id, building_id=building.id, role=MemberRole.RESIDENT)
        db.add(role)
    elif role.status == MemberStatus.LEFT:
        role.role = MemberRole.RESIDENT
    if role.status != MemberStatus.ACTIVE:
        _set_status(role, MemberStatus.ACTIVE, now)
    role.requested_spots = None  # a pending request's spots were never approved
    set_contact(profile, contact)
    profile.orphaned_at = None
    for spot in chosen:
        assign(spot, profile.user_id, now)
    invite.used_at = now
    invite.used_by = profile.user_id
    audit.record(
        db,
        action="invite.accept",
        entity="invite",
        entity_id=invite.id,
        building_id=building.id,
        actor_id=profile.user_id,
        change={
            "spots": [spot.number for spot in chosen],
            "replaced": len(replaced),
            "kept_other_spots": len(staying),
        },
    )
    # With used_by, the ids would say who got which spot, in plain text (open issue 2).
    # The admin's list reads them from the audit entry above, which is encrypted.
    invite.spot_ids = []
    return role, building


# --- status changes by the building admin ---------------------------------------------


class MemberAction(StrEnum):
    APPROVE = "approve"
    SUSPEND = "suspend"
    LEFT = "left"
    REJECT = "reject"  # a pending request only; the role is deleted, so they may join again
    # Appoint another building admin (design 3.1). They need two-factor login to act as one.
    # Only the system admin removes or replaces a building admin.
    MAKE_ADMIN = "make_admin"


ALLOWED_FROM: dict[MemberAction, set[MemberStatus]] = {
    MemberAction.APPROVE: {MemberStatus.PENDING, MemberStatus.SUSPENDED},
    MemberAction.SUSPEND: {MemberStatus.ACTIVE},
    MemberAction.LEFT: {MemberStatus.PENDING, MemberStatus.ACTIVE, MemberStatus.SUSPENDED},
    MemberAction.REJECT: {MemberStatus.PENDING},
    MemberAction.MAKE_ADMIN: {MemberStatus.ACTIVE},
}


def _leave(
    db: Session,
    building: Building,
    spots: list[Spot],
    user_id: uuid.UUID,
    *,
    actor_id: uuid.UUID,
    reason: str,
    now: datetime,
) -> None:
    """Disconnect a resident at once (design 7.3 items 7-8). ``spots``: the building's
    spots, locked."""
    role = _lock_role(db, building.id, user_id)
    held = spots_held_by(spots, user_id)
    for spot in held:
        unassign(spot, user_id)
    if role is None or role.status == MemberStatus.LEFT:
        return
    _set_status(role, MemberStatus.LEFT, now)
    role.requested_spots = None
    result = departure.depart(db, building, user_id, held, actor_id=actor_id, now=now)
    audit.record(
        db,
        action="member.left",
        entity="role",
        entity_id=user_id,
        building_id=building.id,
        actor_id=actor_id,
        change={
            "reason": reason,
            "bookings": result.bookings,
            "links": result.links,
            "requests": result.requests,
            "spots": result.spots,
        },
    )


def leave_all(db: Session, user_id: uuid.UUID, *, reason: str, now: datetime) -> int:
    """Disconnect a person from every building, as they act themselves (account deletion).
    Returns the number of buildings."""
    building_ids = list(
        db.scalars(
            sa.select(Role.building_id)
            .where(Role.user_id == user_id, Role.status != MemberStatus.LEFT)
            .order_by(Role.building_id)
        )
    )
    for building_id in building_ids:
        # Requests, spots, then the role (app/services/locking.py).
        parking_requests.lock_open(db, building_id, [user_id])
        spots = building_spots(db, building_id, for_update=True)
        building = db.get_one(Building, building_id)
        _leave(db, building, spots, user_id, actor_id=user_id, reason=reason, now=now)
    return len(building_ids)


def change_status(
    db: Session,
    building_id: uuid.UUID,
    admin_id: uuid.UUID,
    user_id: uuid.UUID,
    act: MemberAction,
    now: datetime,
) -> None:
    """A building admin acts on a resident. Another admin is replaced only by the system
    admin (design 3.1). An approved resident is told, in the app and by email. One who
    left is told on their own channel (design 7.3 item 8)."""
    if user_id == admin_id:
        raise ApiError(400, "CANNOT_CHANGE_SELF")
    if act == MemberAction.LEFT:  # requests, spots, then the role (app/services/locking.py)
        parking_requests.lock_open(db, building_id, [user_id])
    spots = building_spots(db, building_id, for_update=True)
    role = _lock_role(db, building_id, user_id)
    if role is None:
        raise ApiError(404, "MEMBER_NOT_FOUND")
    if role.role == MemberRole.BUILDING_ADMIN:
        raise ApiError(403, "FORBIDDEN")
    if role.status not in ALLOWED_FROM[act]:
        raise ApiError(409, "INVALID_STATUS_CHANGE")

    if act == MemberAction.LEFT:
        building = db.get_one(Building, building_id)
        _leave(db, building, spots, user_id, actor_id=admin_id, reason="admin", now=now)
        return
    change: dict[str, object] | None = None
    if act == MemberAction.REJECT:
        for spot in spots_held_by(spots, user_id):  # requests made before migration 0015
            unassign(spot, user_id)
        db.delete(role)
        _forget_if_unattached(db, building_id, user_id, now)
    elif act == MemberAction.MAKE_ADMIN:
        role.role = MemberRole.BUILDING_ADMIN
    else:
        new = MemberStatus.ACTIVE if act == MemberAction.APPROVE else MemberStatus.SUSPENDED
        was_pending = role.status == MemberStatus.PENDING
        _set_status(role, new, now)
        if was_pending and new == MemberStatus.ACTIVE:  # not when a suspension ends
            # The spots asked for pass now (open issue 4). Spots deleted since are skipped.
            granted = requested_spots(spots, role)
            for spot in granted:
                assign(spot, user_id, now)
            role.requested_spots = None
            change = {"spots": spot_numbers(granted)}
            building = db.get_one(Building, building_id)
            content = {"building": building.name}
            notifications.notify(
                db, user_id, "member_approved", content, building_id=building_id, now=now
            )
    audit.record(
        db,
        action=f"member.{act.value}",
        entity="role",
        entity_id=user_id,
        building_id=building_id,
        actor_id=admin_id,
        change=change,
    )


# --- building admins, by the system admin (design 7.2 item 8) ------------------------------


def appoint_admin(
    db: Session,
    building_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None,
    now: datetime,
) -> Role:
    """Make the user an active building admin, joining them to the building if needed."""
    role = _lock_role(db, building_id, user_id)
    if role is None:
        role = Role(user_id=user_id, building_id=building_id)
        db.add(role)
    role.role = MemberRole.BUILDING_ADMIN
    if role.status != MemberStatus.ACTIVE:
        _set_status(role, MemberStatus.ACTIVE, now)
    db.flush()
    audit.record(
        db,
        action="member.make_admin",
        entity="role",
        entity_id=user_id,
        building_id=building_id,
        actor_id=actor_id,
    )
    return role


def remove_admin(
    db: Session, building_id: uuid.UUID, user_id: uuid.UUID, *, actor_id: uuid.UUID
) -> None:
    """The admin stays in the building as a resident."""
    role = _lock_role(db, building_id, user_id)
    if role is None or role.role != MemberRole.BUILDING_ADMIN:
        raise ApiError(404, "MEMBER_NOT_FOUND")
    role.role = MemberRole.RESIDENT
    audit.record(
        db,
        action="member.remove_admin",
        entity="role",
        entity_id=user_id,
        building_id=building_id,
        actor_id=actor_id,
    )
