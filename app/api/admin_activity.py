# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building admin: messages to residents, and the building's audit log (design 7.2 items
6-7, screens 18 and 23)."""

import uuid
from datetime import datetime
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import APIRouter, Query
from pydantic import BaseModel, StringConstraints

from app.auth.access import BuildingAdmin, DbSession, require_fresh_mfa
from app.errors import error_responses
from app.models import AuditLog, Profile
from app.services import building_messages, notifications
from app.timeslots import Now

router = APIRouter(prefix="/admin", tags=["admin"])

# Sending to the whole building waits for the first ones only. The tick sends the rest.
SEND_NOW = 20
AUDIT_PAGE = 50


class MessageIn(BaseModel):
    user_id: uuid.UUID | None = None  # None: every active resident but the sender
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=building_messages.MAX_LENGTH
        ),
    ]


class MessageSentOut(BaseModel):
    sent_to: int


@router.post(
    "/messages",
    response_model=MessageSentOut,
    responses=error_responses(401, 403, 404, 422, 429),
)
def send_message(body: MessageIn, admin: BuildingAdmin, db: DbSession, now: Now) -> MessageSentOut:
    """A message to one resident or to the whole building, on each one's own channel.

    To the whole building, it needs a two-factor code from the last 5 minutes (open issue
    21): 403 MFA_FRESH_REQUIRED.
    """
    if body.user_id is None:
        require_fresh_mfa(admin.caller.principal)
    count = building_messages.send(db, admin.building, admin.user_id, body.text, body.user_id, now)
    db.commit()
    notifications.send_pending(db, now, limit=SEND_NOW)
    return MessageSentOut(sent_to=count)


# What the log shows of each entry's details. Everything else stays in the database.
DETAIL_KEYS = (
    "reason",
    "by",
    "kind",
    "spots",
    "number",
    "floor",
    "fields",
    "created",
    "updated",
    "replaced",
    "count",
    "to",
    "bookings",
    "links",
    "requests",
    "cancelled",
    "rules",
    "date",
    "building_name",
)
# Lists of user ids in the details, shown as names.
PEOPLE_KEYS = ("added", "removed")


class AuditEntryOut(BaseModel):
    id: int
    at: datetime
    action: str  # e.g. "member.left"; the web shows a label for each
    actor: str | None  # the name of who did it; None for the system, or a deleted account
    by_system: bool  # done by the server itself (the tick, the setup commands)
    subject: str | None  # the resident acted on, when the entry is about one
    details: dict[str, Any]


class AuditPageOut(BaseModel):
    items: list[AuditEntryOut]
    next_before: int | None  # pass as ?before= for older entries


def _as_uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


@router.get("/audit", response_model=AuditPageOut, responses=error_responses(401, 403, 422))
def audit_log(
    admin: BuildingAdmin,
    db: DbSession,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=AUDIT_PAGE)] = AUDIT_PAGE,
) -> AuditPageOut:
    """The building's audit log, newest first, read only (design 6.1)."""
    query = sa.select(AuditLog).where(AuditLog.building_id == admin.building.id)
    if before is not None:
        query = query.where(AuditLog.id < before)
    entries = list(db.scalars(query.order_by(AuditLog.id.desc()).limit(limit + 1)))
    more = len(entries) > limit
    entries = entries[:limit]

    wanted: set[uuid.UUID] = set()
    for entry in entries:
        if entry.actor_id:
            wanted.add(entry.actor_id)
        if entry.entity == "role" and (subject := _as_uuid(entry.entity_id)):
            wanted.add(subject)
        for key in PEOPLE_KEYS:
            wanted.update(u for u in map(_as_uuid, (entry.change or {}).get(key, [])) if u)
    names = {
        p.user_id: p.full_name
        for p in db.scalars(sa.select(Profile).where(Profile.user_id.in_(wanted)))
    }

    def name(user_id: uuid.UUID | None) -> str | None:
        return names.get(user_id) if user_id else None

    items = []
    for entry in entries:
        change = entry.change or {}
        details = {key: change[key] for key in DETAIL_KEYS if key in change}
        for key in PEOPLE_KEYS:
            if key in change:
                details[key] = [name(_as_uuid(u)) or "" for u in change[key]]
        subject = _as_uuid(entry.entity_id) if entry.entity == "role" else None
        items.append(
            AuditEntryOut(
                id=entry.id,
                at=entry.created_at,
                action=entry.action,
                actor=name(entry.actor_id),
                by_system=entry.actor_id is None,
                subject=name(subject),
                details=details,
            )
        )
    return AuditPageOut(items=items, next_before=entries[-1].id if more else None)
