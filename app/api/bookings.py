# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Bookings (design 7.6, 8.2, 8.3, 9.1, 9.2).

A booking never carries a name or a car plate. Each side sees the other's first name,
and a phone while the booking is open (upcoming, running or overstaying).
"""

import uuid
from datetime import date, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Query
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from app.api.guests import PlanOut, Storage, plans_out
from app.api.idempotency import ClientKey
from app.api.reasons import ChosenReason
from app.auth.access import ActiveMember, BuildingAdmin, DbSession
from app.errors import error_responses
from app.models import Booking, GuestPass, Profile, Spot
from app.models.enums import BookingStatus
from app.services import bookings as service
from app.services import notifications
from app.services import plans as plan_service
from app.timeslots import Interval, Now

router = APIRouter(prefix="/bookings", tags=["bookings"])
spots_router = APIRouter(prefix="/spots", tags=["bookings"])
admin_router = APIRouter(prefix="/admin/bookings", tags=["admin"])


class BookIn(BaseModel):
    start: AwareDatetime
    end: AwareDatetime
    quantity: int = Field(default=1, ge=1, le=service.MAX_QUANTITY)
    # The spots picked in search, best first. Others free for the whole time fill in.
    spot_ids: list[uuid.UUID] = Field(default_factory=list, max_length=service.MAX_QUANTITY)
    for_guest: bool = False

    @model_validator(mode="after")
    def _fits_quantity(self) -> "BookIn":
        if len(set(self.spot_ids)) != len(self.spot_ids):
            raise ValueError("spot_ids repeat")
        if len(self.spot_ids) > self.quantity:
            raise ValueError("more spots than the quantity")
        return self


class CancelIn(BaseModel):
    reason: ChosenReason | None = None  # needed when an owner or an admin cancels


class AdminCancelIn(BaseModel):
    reason: ChosenReason


class ExtendIn(BaseModel):
    end: AwareDatetime  # the new end, rounded up to 10 minutes


class ContactOut(BaseModel):
    first_name: str | None
    phone: str | None  # international format; only while the booking is open


class BookingOut(BaseModel):
    id: uuid.UUID
    spot_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    start: datetime
    end: datetime
    status: BookingStatus
    for_guest: bool
    cancel_reason: str | None


class MyBookingOut(BookingOut):
    owners: list[ContactOut]  # the spot's residents, while the booking is open
    extend_until: datetime | None  # the latest new end "להאריך" can choose now
    # The guest link that shows this booking, while it works (design 7.10).
    guest_pass_id: uuid.UUID | None = None
    guest_claimed_at: datetime | None = None  # the guest marked "חניתי כאן"
    thanked: bool = False  # the booker said "תודה" to the owners (design 11.1.5)


class MyBookingsOut(BaseModel):
    bookings: list[MyBookingOut]  # the last 30 days and the future, oldest first


class BookOut(BaseModel):
    requested: int
    start: datetime
    end: datetime
    bookings: list[MyBookingOut]  # fewer than requested is still a success
    limited: bool  # the future-bookings limit allowed fewer than requested


class SpotBookingOut(BookingOut):
    booker: ContactOut | None  # None once the booker's account is gone


class SpotBookingsOut(BaseModel):
    bookings: list[SpotBookingOut]


class AdminBookingOut(BaseModel):
    """No name, phone or user id (design review DR-13)."""

    id: uuid.UUID
    start: datetime
    end: datetime
    status: BookingStatus  # confirmed can be cancelled; active and overstay have started
    for_guest: bool


class AdminBookingsOut(BaseModel):
    bookings: list[AdminBookingOut]


def _fields(booking: Booking, spot: Spot) -> dict:
    period = Interval.of(booking.period)
    return {
        "id": booking.id,
        "spot_id": spot.id,
        "number": spot.number,
        "floor": spot.floor,
        "entrance": spot.entrance,
        "start": period.start,
        "end": period.end,
        "status": booking.status,
        "for_guest": booking.for_guest,
        "cancel_reason": booking.cancel_reason,
    }


def _contact(profile: Profile, booking: Booking) -> ContactOut:
    return ContactOut(
        first_name=service.first_name(profile),
        phone=profile.phone if service.is_open(booking) else None,
    )


def _live_passes(db: DbSession, bookings: list[Booking], now: datetime) -> set[uuid.UUID]:
    """Of these bookings' guest links, the ones not revoked or expired."""
    ids = {b.guest_pass_id for b in bookings if b.guest_pass_id is not None}
    if not ids:
        return set()
    return set(
        db.scalars(
            sa.select(GuestPass.id).where(
                GuestPass.id.in_(ids), GuestPass.revoked_at.is_(None), GuestPass.expires_at > now
            )
        )
    )


def _mine(item: service.MyBooking, live: set[uuid.UUID]) -> MyBookingOut:
    booking = item.booking
    return MyBookingOut(
        **_fields(booking, item.spot),
        owners=[_contact(p, booking) for p in item.owners],
        extend_until=item.extend_until,
        guest_pass_id=booking.guest_pass_id if booking.guest_pass_id in live else None,
        guest_claimed_at=booking.claimed_at if booking.for_guest else None,
        thanked=booking.thanked_at is not None,
    )


def _one(db: DbSession, member: ActiveMember, booking: Booking, now: datetime) -> MyBookingOut:
    """One of the caller's bookings, as the list shows it."""
    spot = db.get_one(Spot, booking.spot_id)
    item = service.describe(db, member.building, booking, spot, now)
    return _mine(item, _live_passes(db, [booking], now))


def _plain(db: DbSession, booking: Booking) -> BookingOut:
    return BookingOut(**_fields(booking, db.get_one(Spot, booking.spot_id)))


@router.post("", response_model=BookOut, responses=error_responses(401, 403, 404, 409, 422, 429))
def book(body: BookIn, member: ActiveMember, db: DbSession, now: Now, key: ClientKey) -> BookOut:
    """Book up to ``quantity`` spots for one period, at once (design 8.2).

    Fewer than asked is a success: compare ``bookings`` with ``requested``. ``limited``
    says the future-bookings limit allowed fewer; with nothing left at all the answer is
    429 LIMIT_REACHED. None booked answers 409 SPOT_TAKEN, or 422 OUTSIDE_AVAILABILITY
    when the chosen spots were never published for that time. A repeat with the same
    ``Idempotency-Key`` answers with what the first one booked.
    """
    request = service.BookingRequest(
        start=body.start,
        end=body.end,
        quantity=body.quantity,
        spot_ids=body.spot_ids,
        for_guest=body.for_guest,
        client_key=key,
    )
    result = service.book(db, member.building, member.user_id, request, now)
    notifications.send_pending(db, now)
    return BookOut(
        requested=body.quantity,
        start=result.period.start,
        end=result.period.end,
        bookings=[_one(db, member, booking, now) for booking in result.bookings],
        limited=result.limited,
    )


@router.get("", response_model=MyBookingsOut, responses=error_responses(401, 403))
def my_bookings(member: ActiveMember, db: DbSession, now: Now) -> MyBookingsOut:
    """The caller's bookings: upcoming, running and past (screen 8)."""
    items = service.my_bookings(db, member.building, member.user_id, now)
    live = _live_passes(db, [item.booking for item in items], now)
    return MyBookingsOut(bookings=[_mine(item, live) for item in items])


@router.get("/plans", response_model=list[PlanOut], responses=error_responses(401, 403, 404, 422))
def booking_plans(
    booking_id: Annotated[list[uuid.UUID], Query(min_length=1, max_length=service.MAX_QUANTITY)],
    member: ActiveMember,
    db: DbSession,
    storage: Storage,
) -> list[PlanOut]:
    """The plan of each floor with one of my open bookings, their spots marked with the
    number (design 7.6 item 5). Other spots are outlines only. 404 BOOKING_NOT_FOUND if
    any id isn't my booking. Empty when the spots aren't marked on a plan."""
    found = plan_service.my_booking_plans(db, member.building, member.user_id, booking_id)
    return plans_out(found, storage)


@router.post(
    "/{booking_id}/cancel",
    response_model=BookingOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def cancel(
    booking_id: uuid.UUID, body: CancelIn, member: ActiveMember, db: DbSession, now: Now
) -> BookingOut:
    """Cancel before the start. The booker cancels freely, and within 30 seconds of
    booking may cancel one that has started too (the undo toast).

    An owner of the spot must give a reason, and the booking's time also leaves the
    owner's availability.
    """
    booking = service.cancel(db, member.building, member.user_id, booking_id, body.reason, now)
    notifications.send_pending(db, now)
    return _plain(db, booking)


@router.post(
    "/{booking_id}/vacate",
    response_model=MyBookingOut,
    responses=error_responses(401, 403, 404, 409),
)
def vacate(booking_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now) -> MyBookingOut:
    """ "פיניתי": end a running booking now. The spot is free again at once."""
    booking = service.vacate(db, member.building, member.user_id, booking_id, now)
    notifications.send_pending(db, now)
    return _one(db, member, booking, now)


@router.post(
    "/{booking_id}/thanks",
    response_model=MyBookingOut,
    responses=error_responses(401, 403, 404, 409),
)
def thank(booking_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now) -> MyBookingOut:
    """ "תודה" to whoever held the spot when the booking started, once per booking, from
    its start on (design 11.1.5). A repeat answers the same and sends nothing more."""
    booking = service.thank(db, member.building, member.user_id, booking_id, now)
    notifications.send_pending(db, now)
    return _one(db, member, booking, now)


@router.post(
    "/{booking_id}/extend",
    response_model=MyBookingOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def extend(
    booking_id: uuid.UUID, body: ExtendIn, member: ActiveMember, db: DbSession, now: Now
) -> MyBookingOut:
    """Move the end later, if the owner published that time and no one booked it."""
    booking = service.extend(db, member.building, member.user_id, booking_id, body.end, now)
    return _one(db, member, booking, now)


@spots_router.get("/bookings", response_model=SpotBookingsOut, responses=error_responses(401, 403))
def spot_bookings(member: ActiveMember, db: DbSession, now: Now) -> SpotBookingsOut:
    """Bookings on the caller's spots, with the booker's first name (design 7.6 item 7)."""
    items = service.spot_bookings(db, member.building, member.user_id, now)
    return SpotBookingsOut(
        bookings=[
            SpotBookingOut(
                **_fields(item.booking, item.spot),
                booker=_contact(item.booker, item.booking) if item.booker else None,
            )
            for item in items
        ]
    )


@admin_router.get(
    "", response_model=AdminBookingsOut, responses=error_responses(401, 403, 404, 422)
)
def admin_bookings(
    spot: uuid.UUID,
    day: Annotated[date, Query(alias="date")],
    admin: BuildingAdmin,
    db: DbSession,
) -> AdminBookingsOut:
    """One spot's bookings on one day (Israel time) that haven't ended, to find the one
    to cancel (open issue 22). Each call goes to the audit log."""
    found = service.day_bookings(db, admin.building, admin.user_id, spot, day)
    return AdminBookingsOut(
        bookings=[
            AdminBookingOut(
                id=booking.id,
                start=Interval.of(booking.period).start,
                end=Interval.of(booking.period).end,
                status=booking.status,
                for_guest=booking.for_guest,
            )
            for booking in found
        ]
    )


@admin_router.post(
    "/{booking_id}/cancel",
    response_model=BookingOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def admin_cancel(
    booking_id: uuid.UUID, body: AdminCancelIn, admin: BuildingAdmin, db: DbSession, now: Now
) -> BookingOut:
    """Design 7.2 item 5: the building admin cancels any booking that hasn't started."""
    booking = service.cancel(
        db, admin.building, admin.user_id, booking_id, body.reason, now, as_admin=True
    )
    notifications.send_pending(db, now)
    return _plain(db, booking)
