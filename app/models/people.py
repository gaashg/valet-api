# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Profiles, building membership and registration invites (design 5.1, 6.4, 7.3)."""

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, now_column, str_enum, uuid_pk
from app.db.types import EncryptedJSON, EncryptedText
from app.models.enums import InviteKind, MemberRole, MemberStatus, NotificationChannel


class Profile(Base):
    """One row per Supabase Auth user. ``user_id`` is the auth user id.

    There is no foreign key to ``auth.users``: the server owns this schema, and Supabase
    owns ``auth``. Deleting a user deletes the profile in the same server operation.
    """

    __tablename__ = "profiles"

    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # Empty until the resident joins a building or accepts an invite (design 7.3).
    full_name: Mapped[str | None] = mapped_column(
        "full_name_enc", EncryptedText("profiles.full_name")
    )
    phone: Mapped[str | None] = mapped_column("phone_enc", EncryptedText("profiles.phone"))
    email: Mapped[str] = mapped_column("email_enc", EncryptedText("profiles.email"))
    # Keyed HMAC of the normalized email, for lookup at login (app.security.email_hash).
    email_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, unique=True)
    is_system_admin: Mapped[bool] = mapped_column(server_default=sa.false())
    preferred_channel: Mapped[NotificationChannel] = mapped_column(
        str_enum(NotificationChannel), server_default=NotificationChannel.PUSH.value
    )
    # A list with one Web Push subscription per device.
    push_subscriptions: Mapped[list[dict[str, Any]] | None] = mapped_column(
        "push_subscriptions_enc", EncryptedJSON("profiles.push_subscriptions")
    )
    telegram_chat_id: Mapped[str | None] = mapped_column(
        "telegram_chat_id_enc", EncryptedText("profiles.telegram_chat_id")
    )
    # SHA-256 of the one-time token in the bot's start link, and when it expires.
    telegram_link_hash: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    telegram_link_expires_at: Mapped[datetime | None]
    # When the email address last changed: the person may change it again 7 days later
    # (decision 30). And SHA-256 of the one-time link a building admin makes for someone
    # who lost the address, with when it expires.
    email_changed_at: Mapped[datetime | None]
    email_link_hash: Mapped[bytes | None] = mapped_column(sa.LargeBinary, unique=True, index=True)
    email_link_expires_at: Mapped[datetime | None]
    # SHA-256 of the "not me" link the old address gets after a change, good for 7 days
    # from it; and when the account was blocked through it. A blocked account can't log
    # in and gets no notifications until a building admin's one-time link opens it
    # (decision 31).
    not_me_hash: Mapped[bytes | None] = mapped_column(sa.LargeBinary, unique=True, index=True)
    blocked_at: Mapped[datetime | None]
    # Until when a verified reset link lets this person set a new password, once
    # (POST /api/auth/password). A session alone can't change it (ASVS 6.2.3).
    password_reset_until: Mapped[datetime | None]
    # When the account lost its last role in any building, or when the daily job first
    # found it with none. Accounts with no role are deleted 30 days later (CR-13).
    orphaned_at: Mapped[datetime | None]
    # When the person last logged out of every device (web CR-9). Access tokens issued
    # at or before it are refused, though they haven't expired yet.
    sessions_ended_at: Mapped[datetime | None]
    # Request hours, "no requests today", "your spot was booked" (on), "guest vacated" (off).
    notification_prefs: Mapped[dict[str, Any]] = mapped_column(
        server_default=sa.text("'{}'::jsonb")
    )
    theme: Mapped[str] = mapped_column(sa.String(32), server_default="toy")
    # The privacy policy version the person agreed to and when, and when they confirmed
    # they're 18 or older (design review DR-16). Not personal: a number and two times.
    privacy_version: Mapped[int | None]
    privacy_accepted_at: Mapped[datetime | None]
    adult_confirmed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = now_column()
    updated_at: Mapped[datetime] = mapped_column(
        server_default=sa.func.now(), onupdate=sa.func.now()
    )


class Role(Base):
    """Membership of a user in a building. The system admin is a profile flag, not a role."""

    __tablename__ = "roles"
    __table_args__ = (sa.UniqueConstraint("user_id", "building_id"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="CASCADE")
    )
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[MemberRole] = mapped_column(
        str_enum(MemberRole), server_default=MemberRole.RESIDENT.value
    )
    status: Mapped[MemberStatus] = mapped_column(
        str_enum(MemberStatus), server_default=MemberStatus.PENDING.value
    )
    # The spot ids (as strings) a pending resident asked for. They pass to the resident
    # only when an admin approves (open issue 4). Encrypted: it links a person to a spot.
    requested_spots: Mapped[list[str] | None] = mapped_column(
        "requested_spots_enc", EncryptedJSON("roles.requested_spots")
    )
    created_at: Mapped[datetime] = now_column()
    status_changed_at: Mapped[datetime] = now_column()


class JoinRequest(Base):
    """A request to join a building from someone with no account yet (open issue 13).

    The email was proven with a code before the row was written. Approval creates the
    account, with this row's id as the user id, and deletes the row. Rejection deletes it,
    and so does the daily job 30 days after it was sent. One request per email in each
    building: sending again replaces it.
    """

    __tablename__ = "join_requests"
    __table_args__ = (sa.UniqueConstraint("building_id", "email_hash"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    email: Mapped[str] = mapped_column("email_enc", EncryptedText("join_requests.email"))
    # The same keyed hash as profiles.email_hash, to find a person's requests.
    email_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, index=True)
    full_name: Mapped[str] = mapped_column(
        "full_name_enc", EncryptedText("join_requests.full_name")
    )
    phone: Mapped[str] = mapped_column("phone_enc", EncryptedText("join_requests.phone"))
    # Spot ids as strings, as on roles.requested_spots.
    requested_spots: Mapped[list[str] | None] = mapped_column(
        "requested_spots_enc", EncryptedJSON("join_requests.requested_spots")
    )
    privacy_version: Mapped[int]
    privacy_accepted_at: Mapped[datetime]
    adult_confirmed_at: Mapped[datetime]
    # When it was sent, or sent again. The 30 days count from here.
    created_at: Mapped[datetime] = now_column()


class Invite(Base):
    """A one-time registration link for a new tenant or a family member (module 2).

    Only the token's hash is stored. The spot ids are plain (decision 2026-12-03, open
    issue 2).
    """

    __tablename__ = "invites"

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE"), index=True
    )
    spot_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(sa.Uuid), server_default=sa.text("'{}'::uuid[]")
    )
    # Replaced by spot_ids in migration 0003, no longer written. Dropped in a later release.
    legacy_spots_enc: Mapped[bytes | None] = mapped_column(
        "spots_enc", sa.LargeBinary, deferred=True
    )
    kind: Mapped[InviteKind] = mapped_column(str_enum(InviteKind))
    token_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, unique=True)
    expires_at: Mapped[datetime]
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="SET NULL")
    )
    used_at: Mapped[datetime | None]
    used_by: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = now_column()
