# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Messages from the building admin to residents (design 7.2 item 7, 10.2, screen 23).

A message goes to one active resident or to every active resident, on each one's own
channel, and by email to those who have none. It has no buttons. The audit log records
that a message was sent, and to how many people, but not its text.
"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import AuditLog, Building, Role
from app.models.enums import MemberStatus
from app.services import audit, notifications

MAX_LENGTH = 500
# Messages to the whole building, per building, in 24 hours. Each one may become an
# email to every resident without push or Telegram, and Gmail sends 500 a day.
MAX_BROADCASTS_PER_DAY = 3
# Messages to one resident, from every admin of the building, in 24 hours (CR-21).
MAX_DIRECT_PER_DAY = 10


def _sent_today(db: Session, building: Building, entity: str, entity_id: uuid.UUID) -> int:
    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.building_id == building.id,
                AuditLog.action == "message.send",
                AuditLog.entity == entity,
                AuditLog.entity_id == str(entity_id),
                # The audit time is the database's, so the window is too.
                AuditLog.created_at > sa.func.now() - sa.text("interval '24 hours'"),
            )
        )
        or 0
    )


def send(
    db: Session,
    building: Building,
    sender_id: uuid.UUID,
    text: str,
    user_id: uuid.UUID | None,
    now: datetime,
) -> int:
    """Queue the message in the current transaction. Returns how many will get it."""
    if not text.strip() or len(text) > MAX_LENGTH:  # the API checks it too; others call this
        raise ApiError(422, "VALIDATION_ERROR")
    active = sa.select(Role.user_id).where(
        Role.building_id == building.id, Role.status == MemberStatus.ACTIVE
    )
    if user_id is None:
        if _sent_today(db, building, "building", building.id) >= MAX_BROADCASTS_PER_DAY:
            raise ApiError(429, "TOO_MANY_MESSAGES")
        recipients = list(db.scalars(active.where(Role.user_id != sender_id)))
    else:
        if db.scalar(active.where(Role.user_id == user_id)) is None:
            raise ApiError(404, "MEMBER_NOT_FOUND")
        if _sent_today(db, building, "role", user_id) >= MAX_DIRECT_PER_DAY:
            raise ApiError(429, "TOO_MANY_MESSAGES")
        recipients = [user_id]
    for recipient in recipients:
        notifications.notify(
            db, recipient, "building_message", {"text": text}, building_id=building.id, now=now
        )
    audit.record(
        db,
        action="message.send",
        entity="building" if user_id is None else "role",
        entity_id=building.id if user_id is None else user_id,
        building_id=building.id,
        actor_id=sender_id,
        change={"to": "all" if user_id is None else "one", "count": len(recipients)},
    )
    return len(recipients)
