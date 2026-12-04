# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

from enum import StrEnum


class Theme(StrEnum):
    """Design themes (design 11.3). The web app offers only those it has built."""

    TOY = "toy"
    TICKET = "ticket"
    SEVENTIES = "seventies"
    METER = "meter"


class MemberRole(StrEnum):
    RESIDENT = "resident"
    BUILDING_ADMIN = "building_admin"


class MemberStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    SUSPENDED = "suspended"
    LEFT = "left"


class NotificationChannel(StrEnum):
    PUSH = "push"
    TELEGRAM = "telegram"


class BookingStatus(StrEnum):
    CONFIRMED = "confirmed"  # booked, not started yet
    ACTIVE = "active"  # started
    OVERSTAY = "overstay"  # ended, not vacated, past the grace period
    COMPLETED = "completed"
    CANCELLED = "cancelled"


# Bookings in these states hold their spot. The exclusion constraint applies only to them.
BLOCKING_BOOKING_STATUSES = (
    BookingStatus.CONFIRMED,
    BookingStatus.ACTIVE,
    BookingStatus.OVERSTAY,
)


class CancelReason(StrEnum):
    """Why a booking was cancelled: a short code, never free text (design 7.2, 7.5)."""

    BOOKER = "booker"  # the booker cancelled before the start; no reason asked
    OWNER_NEEDS_SPOT = "owner_needs_spot"
    MAINTENANCE = "maintenance"  # work in the car park
    TENANT_CHANGE = "tenant_change"
    OTHER = "other"


class BookingActor(StrEnum):
    """Who marked "parked here" or "vacated" (פיניתי) on a booking."""

    BOOKER = "booker"
    GUEST = "guest"
    OWNER = "owner"
    ADMIN = "admin"
    SYSTEM = "system"


class RequestKind(StrEnum):
    PARKING = "parking"  # "need X spots between y and z" (module 8)
    OCCUPIED = "occupied"  # "I'm home and my spot is taken" (module 7)


class RequestStatus(StrEnum):
    OPEN = "open"
    FILLED = "filled"
    PARTIAL = "partial"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    RESOLVED = "resolved"


class InviteKind(StrEnum):
    REPLACE = "replace"  # new tenant or buyer: current residents of the spots leave
    ADD = "add"  # family member or partner
