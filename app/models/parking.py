# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Spots, availability, bookings, building requests and guest passes (design 5.1-5.3)."""

import uuid
from datetime import date, datetime, time
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, TSTZRANGE, ExcludeConstraint, Range
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, now_column, str_enum, uuid_pk
from app.db.types import EncryptedJSON, EncryptedText
from app.models.enums import (
    BLOCKING_BOOKING_STATUSES,
    BookingActor,
    BookingStatus,
    RequestKind,
    RequestStatus,
)

BOOKING_EXCLUSION_NAME = "bookings_no_overlap"
_BLOCKING_SQL = ", ".join(f"'{s.value}'" for s in BLOCKING_BOOKING_STATUSES)


class Spot(Base):
    __tablename__ = "spots"
    __table_args__ = (sa.UniqueConstraint("building_id", "number"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    number: Mapped[str] = mapped_column(sa.String(16))
    floor: Mapped[str | None] = mapped_column(sa.String(16))
    # Which garage entrance the spot is reached from, when there is more than one.
    entrance: Mapped[str | None] = mapped_column(sa.String(32))
    # The residents assigned to this spot, one entry each: the user id as text, or
    # {"user": id, "since": ISO time} with when they were assigned (CR-23). Read it only
    # through app/services/spots.py. Encrypted: it links people to spots (design 5.4).
    # The server decrypts a building's spots when needed.
    assigned_residents: Mapped[list[str | dict[str, str]] | None] = mapped_column(
        "assigned_residents_enc", EncryptedJSON("spots.assigned_residents")
    )
    notes: Mapped[str | None] = mapped_column(sa.Text)
    is_active: Mapped[bool] = mapped_column(server_default=sa.true())
    map_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("parking_maps.id", ondelete="SET NULL")
    )
    # Polygon as [[x, y], ...], each coordinate a fraction (0-1) of the image size.
    map_polygon: Mapped[list[Any] | None]
    created_at: Mapped[datetime] = now_column()


class AvailabilityRule(Base):
    """A recurring availability template. The daily job expands it 14 days ahead."""

    __tablename__ = "availability_rules"

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE"), index=True
    )
    spot_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("spots.id", ondelete="CASCADE"))
    created_by: Mapped[str] = mapped_column(
        "created_by_enc", EncryptedText("availability_rules.created_by")
    )
    # ISO weekdays in the building's time zone: 1 = Monday ... 7 = Sunday.
    weekdays: Mapped[list[int]] = mapped_column(ARRAY(sa.SmallInteger))
    start_time: Mapped[time] = mapped_column(sa.Time)
    end_time: Mapped[time] = mapped_column(sa.Time)
    valid_from: Mapped[date] = mapped_column(sa.Date)
    valid_until: Mapped[date | None] = mapped_column(sa.Date)
    skip_dates: Mapped[list[date]] = mapped_column(
        ARRAY(sa.Date), server_default=sa.text("'{}'::date[]")
    )
    expanded_until: Mapped[date | None] = mapped_column(sa.Date)
    created_at: Mapped[datetime] = now_column()


class Availability(Base):
    """A window in which an owner published the spot as free.

    Windows from one source (one rule, or one person's one-off time) are merged on
    write. Windows from different sources may overlap, and readers take their union.
    """

    __tablename__ = "availability"
    __table_args__ = (
        sa.Index("ix_availability_spot_period", "spot_id", "period", postgresql_using="gist"),
        sa.Index(
            "ix_availability_building_period", "building_id", "period", postgresql_using="gist"
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    spot_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("spots.id", ondelete="CASCADE"))
    period: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("availability_rules.id", ondelete="SET NULL")
    )
    created_by: Mapped[str] = mapped_column(
        "created_by_enc", EncryptedText("availability.created_by")
    )
    created_at: Mapped[datetime] = now_column()


class Booking(Base):
    """Who parks where and when. No names and no car plates (design 6.1).

    ``bookings_no_overlap`` is the only rule in the database (design 5.2): two blocking
    bookings of one spot can never overlap, even when two residents book in the same
    second. Periods are half-open, so 10:00-12:00 and 12:00-14:00 do not overlap.
    """

    __tablename__ = "bookings"
    __table_args__ = (
        ExcludeConstraint(
            (sa.column("spot_id"), "="),
            (sa.column("period"), "&&"),
            name=BOOKING_EXCLUSION_NAME,
            using="gist",
            where=sa.text(f"status IN ({_BLOCKING_SQL})"),
        ),
        sa.Index("ix_bookings_building_period", "building_id", "period", postgresql_using="gist"),
        sa.Index(
            "ix_bookings_client_key",
            "client_key",
            postgresql_where=sa.text("client_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    # No cascade: spots with bookings are deactivated, not deleted.
    spot_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("spots.id"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="SET NULL"), index=True
    )
    period: Mapped[Range[datetime]] = mapped_column(TSTZRANGE)
    status: Mapped[BookingStatus] = mapped_column(
        str_enum(BookingStatus), server_default=BookingStatus.CONFIRMED.value
    )
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        # building_requests also points here, so this key is added after both tables exist.
        sa.ForeignKey("building_requests.id", ondelete="SET NULL", use_alter=True)
    )
    reminder_at: Mapped[datetime | None]
    for_guest: Mapped[bool] = mapped_column(server_default=sa.false())
    guest_pass_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("guest_passes.id", ondelete="SET NULL")
    )
    # Hash of the device token that marked "parked here" from the guest page.
    claimed_device_hash: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    claimed_by: Mapped[BookingActor | None] = mapped_column(str_enum(BookingActor))
    claimed_at: Mapped[datetime | None]
    vacated_by: Mapped[BookingActor | None] = mapped_column(str_enum(BookingActor))
    vacated_at: Mapped[datetime | None]
    cancelled_at: Mapped[datetime | None]
    # The booker's "תודה" to the spot's owners (design 11.1.5): once per booking.
    thanked_at: Mapped[datetime | None]
    # A short code such as "owner_cancelled" or "tenant_change", not free text.
    cancel_reason: Mapped[str | None] = mapped_column(sa.String(64))
    # The hash of the caller's Idempotency-Key (app/api/idempotency.py): a retry of the
    # booking, or of the offer that made it, answers with this row (web CR-4).
    client_key: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    created_at: Mapped[datetime] = now_column()
    updated_at: Mapped[datetime] = mapped_column(
        server_default=sa.func.now(), onupdate=sa.func.now()
    )


class BuildingRequest(Base):
    """A parking request (module 8) or an "my spot is taken" report (module 7).

    The server checks that each kind has its fields. ``events`` is a timeline of what
    happened (offers, bookings, expiry) and holds no user ids: people are in ``people``.
    """

    __tablename__ = "building_requests"
    __table_args__ = (
        sa.Index(
            "ix_building_requests_client_key",
            "client_key",
            postgresql_where=sa.text("client_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE"), index=True
    )
    requester_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="SET NULL")
    )
    kind: Mapped[RequestKind] = mapped_column(str_enum(RequestKind))
    status: Mapped[RequestStatus] = mapped_column(
        str_enum(RequestStatus), server_default=RequestStatus.OPEN.value
    )
    note: Mapped[str | None] = mapped_column(sa.Text)
    # Parking request: how many spots, when, and whether they are for guests.
    quantity: Mapped[int | None] = mapped_column(sa.SmallInteger)
    period: Mapped[Range[datetime] | None] = mapped_column(TSTZRANGE)
    for_guests: Mapped[bool] = mapped_column(server_default=sa.false())
    # Occupied report: the requester's spot and the booking that should have ended.
    spot_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("spots.id", ondelete="SET NULL")
    )
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("bookings.id", ondelete="SET NULL")
    )
    events: Mapped[list[Any]] = mapped_column(server_default=sa.text("'[]'::jsonb"))
    # Occupied report: the reporter and the answers, {"requester": id, "answers": [...]}.
    # Encrypted, since they link people to the spot; requester_id stays empty on these rows.
    people: Mapped[dict[str, Any] | None] = mapped_column(
        "people_enc", EncryptedJSON("building_requests.people")
    )
    # The hash of the requester's Idempotency-Key: sending again answers with this row.
    client_key: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    created_at: Mapped[datetime] = now_column()
    updated_at: Mapped[datetime] = mapped_column(
        server_default=sa.func.now(), onupdate=sa.func.now()
    )


class GuestPass(Base):
    """A link a resident shares with guests (module 9). Only the token's hash is stored.

    The bookings in the pass point here through ``bookings.guest_pass_id``.
    """

    __tablename__ = "guest_passes"

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="SET NULL")
    )
    token_hash: Mapped[bytes] = mapped_column(sa.LargeBinary, unique=True)
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    first_opened_at: Mapped[datetime | None]
    open_count: Mapped[int] = mapped_column(server_default=sa.text("0"))
    created_at: Mapped[datetime] = now_column()
