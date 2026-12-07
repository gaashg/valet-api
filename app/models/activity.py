# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Notifications, the audit log, rate-limit hits and security events (design 5.1, 6.2,
10; design review DR-8)."""

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, now_column, uuid_pk
from app.db.types import EncryptedJSON


class Notification(Base):
    """The notification center, and the delivery result for each channel.

    Content is encrypted: it holds names, spot numbers and times. ``dedupe_key`` makes a
    scheduler tick that runs twice send only once.
    """

    __tablename__ = "notifications"
    __table_args__ = (sa.Index("ix_notifications_recipient_created", "recipient_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    recipient_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="CASCADE")
    )
    building_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(sa.String(64))
    content: Mapped[dict[str, Any]] = mapped_column(
        "content_enc", EncryptedJSON("notifications.content")
    )
    read_at: Mapped[datetime | None]
    # The outcome per channel, never the content: Delivery in app/services/notifications.py.
    delivery: Mapped[dict[str, Any]] = mapped_column(server_default=sa.text("'{}'::jsonb"))
    dedupe_key: Mapped[str | None] = mapped_column(sa.String(200), unique=True)
    # Held until then, for example a request waiting for the recipient's request hours.
    deliver_after: Mapped[datetime | None]
    created_at: Mapped[datetime] = now_column()


class AuditLog(Base):
    """Written only by the server. No foreign keys, so entries outlive what they describe."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    building_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    actor_id: Mapped[uuid.UUID | None]
    action: Mapped[str] = mapped_column(sa.String(64))
    entity: Mapped[str] = mapped_column(sa.String(64))
    entity_id: Mapped[str | None] = mapped_column(sa.String(64))
    change: Mapped[dict[str, Any] | None] = mapped_column(
        "change_enc", EncryptedJSON("audit_log.change")
    )
    created_at: Mapped[datetime] = now_column()


class RateHit(Base):
    """One counted attempt: a failed login or code, or an auth email (app/services/attempts.py).

    ``key`` is a keyed hash of the email, the user id or the address, never the value
    itself. Rows older than a day are purged daily.
    """

    __tablename__ = "rate_hits"
    __table_args__ = (sa.Index("ix_rate_hits_bucket_key_at", "bucket", "key", "at"),)

    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    bucket: Mapped[str] = mapped_column(sa.String(32))
    key: Mapped[bytes] = mapped_column(sa.LargeBinary)
    at: Mapped[datetime]


class SecurityEvent(Base):
    """A failed login, a refused request, a password change, a tick failure (DR-8).

    ``detail`` is small and never personal: a route template, an error code, an exception
    class and a code line. No addresses, emails, tokens or messages. ``user_id`` and
    ``building_id`` have no foreign keys, so an event outlives what it names, like the
    audit log. ``dedupe_key`` keeps a repeated 403 or 429 to one row per 10 minutes.
    Kept 90 days (``app/services/retention.py``).
    """

    __tablename__ = "security_events"
    __table_args__ = (sa.Index("ix_security_events_kind_created", "kind", "created_at"),)

    id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(always=True), primary_key=True)
    kind: Mapped[str] = mapped_column(sa.String(32))
    building_id: Mapped[uuid.UUID | None]
    user_id: Mapped[uuid.UUID | None]
    detail: Mapped[dict[str, Any] | None]
    dedupe_key: Mapped[str | None] = mapped_column(sa.String(200), unique=True)
    created_at: Mapped[datetime] = now_column()


class DeletionJournal(Base):
    """An account that was deleted, so a restored backup can delete it again (DR-6).

    Only the internal id and times: no name, building or reason. The system admin also
    gets each id in Telegram, which outlives a lost database; ``notified_at`` stays empty
    until that line is sent, so the table is also the retry queue. ``failed_at`` is the
    first failed send, so the security event for it is written once. Kept 9 weeks, longer
    than the oldest backup (``app/services/deletion_journal.py``).
    """

    __tablename__ = "deletion_journal"

    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    deleted_at: Mapped[datetime]
    notified_at: Mapped[datetime | None]
    failed_at: Mapped[datetime | None]
