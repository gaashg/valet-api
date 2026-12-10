# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Bookings: book one spot or several, cancel, vacate ("פיניתי") and extend.

Design 7.6, 8.2, 8.3 and 9.2. A published window is the owner's consent, so a booking
is confirmed at once.

Two layers keep a spot from being booked twice:

1. Every change locks the rows of the spots involved, in one statement ordered by id,
   so two bookings of one spot run one after the other and never deadlock. Changes to
   availability take the same lock. Under the lock, free time is read again.
2. The ``bookings_no_overlap`` constraint in the database. Each insert runs in its own
   savepoint, so when the constraint still rejects one (SQLSTATE 23P01), only that spot
   is given up and the next free spot is tried.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Booking, Building, GuestPass, Profile, Role, Spot
from app.models.enums import (
    BLOCKING_BOOKING_STATUSES,
    BookingActor,
    BookingStatus,
    CancelReason,
    MemberStatus,
)
from app.services import audit, notifications
from app.services.availability import (
    bookable_by,
    booking_period,
    cancel_booking,
    cut_window,
    occupancy,
    zone_of,
)
from app.services.spots import (
    active_residents_of,
    assigned_since,
    building_spots,
    natural_key,
    only_active,
    residents_of,
)
from app.strings import SOMEONE
from app.timeslots import SLOT, Interval, ceil_slot, floor_slot, local_to_utc

EXCLUSION_VIOLATION = "23P01"
MAX_QUANTITY = 20
HISTORY = timedelta(days=30)  # how far back the booking lists go
# "לבטל" in the toast after booking (design 11.1.6, open issue 19): the booker may cancel
# this soon after booking, even once it has started. The toast shows for 5 seconds, but a
# pointer or focus holds it (web CR-22), and the call may be slow.
UNDO_WINDOW = timedelta(seconds=30)


def is_exclusion_violation(error: sa.exc.IntegrityError) -> bool:
    return getattr(error.orig, "sqlstate", None) == EXCLUSION_VIOLATION


def lock_spots(db: Session, building_id: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, Spot]:
    """Lock these spots for the rest of the transaction, always in id order
    (app/services/locking.py).

    PostgreSQL locks the rows after sorting them, so two transactions that lock
    overlapping sets wait for each other instead of deadlocking. The rows are read again
    under the lock.
    """
    if not ids:
        return {}
    query = (
        sa.select(Spot)
        .where(Spot.building_id == building_id, Spot.id.in_(ids))
        .order_by(Spot.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {spot.id: spot for spot in db.scalars(query)}


def is_open(booking: Booking) -> bool:
    """Upcoming, running or overstaying: the booking holds its spot."""
    return booking.status in BLOCKING_BOOKING_STATUSES


def open_booking_count(
    db: Session, building_id: uuid.UUID, user_id: uuid.UUID, now: datetime
) -> int:
    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(Booking)
            .where(
                Booking.building_id == building_id,
                Booking.user_id == user_id,
                Booking.status.in_(BLOCKING_BOOKING_STATUSES),
                sa.func.upper(Booking.period) > now,
            )
        )
        or 0
    )


def allowance_left(db: Session, building: Building, user_id: uuid.UUID, now: datetime) -> int:
    """How many more open bookings the person may have (design 7.1). Lock their role row
    first (app/services/locking.py), so two requests are counted one after the other."""
    limit = building.building_settings().max_future_bookings
    return limit - open_booking_count(db, building.id, user_id, now)


# --- booking -------------------------------------------------------------------------


@dataclass(frozen=True)
class BookingRequest:
    start: datetime
    end: datetime
    quantity: int
    spot_ids: list[uuid.UUID]  # the spots chosen in search, in order of preference
    for_guest: bool = False
    request_id: uuid.UUID | None = None  # booked from a parking request (module 8)
    client_key: bytes | None = None  # app/api/idempotency.py


@dataclass(frozen=True)
class Booked:
    period: Interval
    bookings: list[Booking]
    limited: bool  # the allowance cut the quantity (CR-16)


def _made_with(db: Session, client_key: bytes) -> list[tuple[Booking, str]]:
    """The bookings an earlier request with this key made, with their spot numbers."""
    rows = db.execute(
        sa.select(Booking, Spot.number)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(Booking.client_key == client_key)
    )
    return [(booking, number) for booking, number in rows]


def _repeat(
    earlier: list[tuple[Booking, str]], chosen: list[uuid.UUID], *, limited: bool
) -> Booked:
    """The first answer again: the chosen spots first, then the others by number."""
    order = {spot_id: n for n, spot_id in enumerate(chosen)}
    earlier.sort(key=lambda row: (order.get(row[0].spot_id, len(order)), natural_key(row[1])))
    return Booked(Interval.of(earlier[0][0].period), [booking for booking, _ in earlier], limited)


def book(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    request: BookingRequest,
    now: datetime,
    *,
    commit: bool = True,
) -> Booked:
    """Design 8.2: book as many spots as possible, up to the quantity.

    The chosen spots come first. A chosen spot that someone else took first is skipped,
    and another spot that is free for the whole period is taken instead, in search
    order. Fewer than asked is a success: the answer says how many were booked. The
    quantity is capped at what the future-bookings limit still allows (design 7.6 item
    3); only nothing left at all is LIMIT_REACHED.
    ``commit=False`` leaves the commit to a caller that changes more in the transaction.
    """
    period = booking_period(building, request.start, request.end, now)
    if not 1 <= request.quantity <= MAX_QUANTITY or len(request.spot_ids) > request.quantity:
        raise ApiError(422, "VALIDATION_ERROR")
    spots = {spot.id: spot for spot in building_spots(db, building.id)}
    chosen = list(dict.fromkeys(request.spot_ids))
    if any(spot_id not in spots for spot_id in chosen):
        raise ApiError(404, "SPOT_NOT_FOUND")

    # A first look without locks, only to know which spots to lock.
    first_look = occupancy(db, building.id, period)
    others = sorted(
        (
            spot
            for spot in spots.values()
            if spot.id not in chosen
            and bookable_by(spot, user_id)
            and first_look.is_free(spot.id, period)
        ),
        key=lambda spot: natural_key(spot.number),
    )
    ranked = [*chosen, *(spot.id for spot in others)]
    locked = lock_spots(db, building.id, ranked)
    # Then the caller's membership row (app/services/locking.py), so two requests of one
    # person are counted one after the other and can't pass the limit together. Its
    # status is read again under the lock: the person may have left while this waited.
    status = db.scalar(
        sa.select(Role.status)
        .where(Role.building_id == building.id, Role.user_id == user_id)
        .with_for_update()
    )
    if status != MemberStatus.ACTIVE:
        raise ApiError(403, "NOT_ACTIVE_MEMBER")
    # A repeat of a booking whose answer was lost (web CR-4). Looked up under the lock,
    # so a repeat that ran alongside the first sees what the first made.
    if request.client_key is not None and (earlier := _made_with(db, request.client_key)):
        left = allowance_left(db, building, user_id, now)
        return _repeat(earlier, chosen, limited=len(earlier) < request.quantity and left <= 0)
    allowed = allowance_left(db, building, user_id, now)
    if allowed <= 0:
        raise ApiError(429, "LIMIT_REACHED")
    quantity = min(request.quantity, allowed)
    taken = occupancy(db, building.id, period, ranked)  # read again, under the lock

    initial = BookingStatus.ACTIVE if period.start <= now else BookingStatus.CONFIRMED
    booked: list[Booking] = []
    for spot_id in ranked:
        if len(booked) == quantity:
            break
        spot = locked.get(spot_id)
        if spot is None or not bookable_by(spot, user_id) or not taken.is_free(spot_id, period):
            continue
        booking = Booking(
            building_id=building.id,
            spot_id=spot_id,
            user_id=user_id,
            period=period.as_range(),
            status=initial,
            for_guest=request.for_guest,
            request_id=request.request_id,
            client_key=request.client_key,
            created_at=now,  # the app's clock, for UNDO_WINDOW
        )
        try:
            with db.begin_nested():
                db.add(booking)
                db.flush()
        except sa.exc.IntegrityError as error:
            if not is_exclusion_violation(error):
                raise
            continue  # the savepoint is gone; the bookings before it are kept
        booked.append(booking)

    if not booked:  # the request's session is rolled back when it closes
        published = any(
            spot_id in locked
            and bookable_by(locked[spot_id], user_id)
            and taken.is_published(spot_id, period)
            for spot_id in chosen
        )
        if chosen and not published:
            raise ApiError(422, "OUTSIDE_AVAILABILITY")
        raise ApiError(409, "SPOT_TAKEN")
    for booking in booked:
        notifications.notify_spot_booked(db, booking, locked[booking.spot_id], now)
    if commit:
        db.commit()
    return Booked(period, booked, limited=quantity < request.quantity)


# --- changes to one booking ----------------------------------------------------------


def _locked_booking(
    db: Session, building_id: uuid.UUID, booking_id: uuid.UUID
) -> tuple[Booking, Spot]:
    """The booking and its spot, with the spot locked and the booking read again."""
    booking = db.scalar(
        sa.select(Booking).where(Booking.id == booking_id, Booking.building_id == building_id)
    )
    if booking is None:
        raise ApiError(404, "BOOKING_NOT_FOUND")
    spot = lock_spots(db, building_id, [booking.spot_id])[booking.spot_id]
    db.refresh(booking)
    return booking, spot


def _as_booker(
    db: Session, building_id: uuid.UUID, user_id: uuid.UUID, booking_id: uuid.UUID
) -> tuple[Booking, Spot]:
    booking, spot = _locked_booking(db, building_id, booking_id)
    if booking.user_id != user_id:
        if user_id in residents_of(spot):
            raise ApiError(403, "NOT_YOUR_BOOKING")
        raise ApiError(404, "BOOKING_NOT_FOUND")  # don't confirm it exists
    if not is_open(booking):
        raise ApiError(409, "BOOKING_CLOSED")
    return booking, spot


def cancel(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    booking_id: uuid.UUID,
    reason: CancelReason | None,
    now: datetime,
    *,
    as_admin: bool = False,
) -> Booking:
    """Cancel a booking that hasn't started (design 7.6 item 6, 7.5 item 5, 7.2 item 5).

    - The booker cancels freely. No reason is asked. Within UNDO_WINDOW of booking, the
      booker may cancel one that has started too (the undo toast), and the spot's
      residents who heard of the booking hear it is off.
    - An owner of the spot must give a reason. The booking's time is also taken out of
      the owner's availability, since the owner needs the spot.
    - A building admin must give a reason, and the action goes to the audit log.

    A booking that has started ends with "פיניתי" instead.
    """
    booking, spot = _locked_booking(db, building.id, booking_id)
    is_booker = booking.user_id == user_id and not as_admin
    is_owner = user_id in residents_of(spot) and not as_admin
    if not (is_booker or is_owner or as_admin):
        raise ApiError(404, "BOOKING_NOT_FOUND")
    if not is_open(booking):
        raise ApiError(409, "BOOKING_CLOSED")
    period = Interval.of(booking.period)
    undo = is_booker and now - booking.created_at <= UNDO_WINDOW
    if period.start <= now and not undo:
        raise ApiError(409, "BOOKING_STARTED")

    if is_booker:
        cancel_booking(booking, CancelReason.BOOKER, now)
        if undo:
            notifications.notify_booking_undone(db, booking, spot, now)
    else:
        if reason is None:
            raise ApiError(422, "REASON_REQUIRED")
        cancel_booking(booking, reason, now)
        if is_owner:
            cut_window(db, spot, period)
        notifications.notify_cancelled(db, booking, spot, now, by_admin=as_admin)
        audit.record(
            db,
            action="booking.cancel",
            entity="booking",
            entity_id=booking.id,
            building_id=building.id,
            actor_id=user_id,
            change={"by": "admin" if as_admin else "owner", "reason": reason.value},
        )
    db.commit()
    return booking


def day_bookings(
    db: Session, building: Building, admin_id: uuid.UUID, spot_id: uuid.UUID, day: date
) -> list[Booking]:
    """The admin's look at one spot on one local day: its bookings that haven't ended
    (open issue 22, design 7.2 item 5), to find the one to cancel.

    One spot and one day, and each look goes to the audit log, so settling a dispute
    doesn't show the building's pattern (design review DR-13). The route gives no
    name, phone or user id.
    """
    spot = db.scalar(sa.select(Spot).where(Spot.building_id == building.id, Spot.id == spot_id))
    if spot is None:
        raise ApiError(404, "SPOT_NOT_FOUND")
    zone = zone_of(building)
    window = Interval(
        local_to_utc(day, time(0), zone), local_to_utc(day + timedelta(days=1), time(0), zone)
    )
    found = db.scalars(
        sa.select(Booking)
        .where(
            Booking.spot_id == spot.id,
            Booking.status.in_(BLOCKING_BOOKING_STATUSES),
            Booking.period.overlaps(window.as_range()),
        )
        .order_by(sa.func.lower(Booking.period))
    ).all()
    audit.record(
        db,
        action="booking.list",
        entity="spot",
        entity_id=spot.id,
        building_id=building.id,
        actor_id=admin_id,
        change={"number": spot.number, "date": day.isoformat()},
    )
    db.commit()
    return list(found)


def vacate(
    db: Session, building: Building, user_id: uuid.UUID, booking_id: uuid.UUID, now: datetime
) -> Booking:
    """ "פיניתי" (design 8.3, item 2): the booking ends now, and the spot is free at once.

    The rest of the period goes back to the owner's availability by itself, since free
    time is availability minus open bookings. The kept period ends at the next slot
    boundary, for the history.
    """
    booking, spot = _as_booker(db, building.id, user_id, booking_id)
    if Interval.of(booking.period).start > now:
        raise ApiError(409, "NOT_STARTED")
    end_now(db, booking, spot, BookingActor.BOOKER, now)
    db.commit()
    return booking


def thank(
    db: Session, building: Building, user_id: uuid.UUID, booking_id: uuid.UUID, now: datetime
) -> Booking:
    """ "תודה" (design 11.1.5, web CR-33 row 4): the booker thanks the spot's owners once
    the booking started, ended or not. Once per booking: a second tap sends nothing more.
    Only the booking is locked (locking order step 6): nothing here frees or takes a spot.
    """
    booking = db.scalar(
        sa.select(Booking)
        .where(Booking.id == booking_id, Booking.building_id == building.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if booking is None:
        raise ApiError(404, "BOOKING_NOT_FOUND")
    spot = db.get_one(Spot, booking.spot_id)
    if booking.user_id != user_id:
        if user_id in residents_of(spot):
            raise ApiError(403, "NOT_YOUR_BOOKING")
        raise ApiError(404, "BOOKING_NOT_FOUND")  # don't confirm it exists
    if booking.status == BookingStatus.CANCELLED or Interval.of(booking.period).start > now:
        raise ApiError(409, "CANT_THANK")
    if booking.thanked_at is None:
        booking.thanked_at = now
        name = first_name(db.get(Profile, user_id)) or SOMEONE
        notifications.notify_spot_thanks(db, booking, spot, name, now)
    db.commit()
    return booking


def end_now(db: Session, booking: Booking, spot: Spot, actor: BookingActor, now: datetime) -> None:
    """End a running booking now, for "פיניתי" by the booker or a guest. No commit."""
    period = Interval.of(booking.period)
    overstayed = booking.status == BookingStatus.OVERSTAY
    booking.status = BookingStatus.COMPLETED
    booking.vacated_by = actor
    booking.vacated_at = now
    if now < period.end:
        end = max(ceil_slot(now), period.start + SLOT)
        booking.period = Interval(period.start, end).as_range()
    notifications.notify_spot_vacated(db, booking, spot, now)
    if overstayed:
        notifications.notify_next_free(db, booking, spot, now)


def extend(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    booking_id: uuid.UUID,
    end: datetime,
    now: datetime,
) -> Booking:
    """ "להאריך" (design 7.7): only if the spot is free after the booking.

    The added time must be published by the owner and not booked by anyone, and the
    whole booking stays within the building's limits.
    """
    booking, spot = _as_booker(db, building.id, user_id, booking_id)
    period = Interval.of(booking.period)
    new_end = ceil_slot(end)
    if new_end <= period.end:
        raise ApiError(422, "INVALID_RANGE")
    if new_end <= now:
        raise ApiError(422, "IN_THE_PAST")
    settings = building.building_settings()
    if new_end - period.start > timedelta(minutes=settings.max_booking_minutes):
        raise ApiError(422, "BOOKING_TOO_LONG")
    if new_end > floor_slot(now) + timedelta(days=settings.max_days_ahead):
        raise ApiError(422, "TOO_FAR_AHEAD")
    if not spot.is_active:
        raise ApiError(409, "SPOT_INACTIVE")
    extra = Interval(period.end, new_end)
    taken = occupancy(db, building.id, extra, [spot.id])
    if not taken.is_published(spot.id, extra):
        raise ApiError(422, "OUTSIDE_AVAILABILITY")
    if not taken.is_free(spot.id, extra):
        raise ApiError(409, "SPOT_TAKEN")
    booking.period = Interval(period.start, new_end).as_range()
    if booking.status == BookingStatus.OVERSTAY:
        booking.status = BookingStatus.ACTIVE  # running again, until the new end
    if booking.guest_pass_id is not None:  # the guest link lasts as long as its bookings
        expires = new_end + timedelta(minutes=settings.guest_pass_minutes_after_end)
        db.execute(
            sa.update(GuestPass)
            .where(GuestPass.id == booking.guest_pass_id, GuestPass.expires_at < expires)
            .values(expires_at=expires)
        )
    try:
        db.flush()
    except sa.exc.IntegrityError as error:
        db.rollback()
        if is_exclusion_violation(error):
            raise ApiError(409, "SPOT_TAKEN") from None
        raise
    db.commit()
    return booking


def extend_limit(
    db: Session, building: Building, booking: Booking, now: datetime
) -> datetime | None:
    """How far the booking can be extended right now, or None (design 7.7, 10.2).

    The free time right after the booking, up to the building's limits.
    """
    if not is_open(booking):
        return None
    period = Interval.of(booking.period)
    settings = building.building_settings()
    limit = min(
        period.start + timedelta(minutes=settings.max_booking_minutes),
        floor_slot(now) + timedelta(days=settings.max_days_ahead),
    )
    if limit <= period.end:
        return None
    after = Interval(period.end, limit)
    free = occupancy(db, building.id, after, [booking.spot_id]).free(booking.spot_id, after)
    if not free or free[0].start != period.end or free[0].end <= now:
        return None
    return free[0].end


# --- reading -------------------------------------------------------------------------


def first_name(profile: Profile | None) -> str | None:
    """Only the first name is shown to the other side (design 7.6 item 5, 7.10 item 3)."""
    words = (profile.full_name or "").split() if profile else []
    return words[0] if words else None


@dataclass
class MyBooking:
    booking: Booking
    spot: Spot
    owners: list[Profile]  # only while the booking is open
    extend_until: datetime | None


def _owners(spot: Spot, booking: Booking, profiles: dict[uuid.UUID, Profile]) -> list[Profile]:
    """The owners the booker sees. ``profiles`` holds only active residents, so a
    pending or suspended resident's name and phone never show."""
    if not is_open(booking):
        return []
    return [profiles[r] for r in sorted(residents_of(spot)) if r in profiles]


def describe(
    db: Session, building: Building, booking: Booking, spot: Spot, now: datetime
) -> MyBooking:
    """One booking as its booker sees it."""
    profiles = _profiles(db, active_residents_of(db, spot)) if is_open(booking) else {}
    return MyBooking(
        booking, spot, _owners(spot, booking, profiles), extend_limit(db, building, booking, now)
    )


def my_bookings(
    db: Session, building: Building, user_id: uuid.UUID, now: datetime
) -> list[MyBooking]:
    """The caller's bookings of the last 30 days and the future, oldest first (screen 8)."""
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(
            Booking.building_id == building.id,
            Booking.user_id == user_id,
            sa.func.upper(Booking.period) > now - HISTORY,
        )
        .order_by(sa.func.lower(Booking.period), Spot.id)
    ).all()
    owner_ids = {r for booking, spot in rows if is_open(booking) for r in residents_of(spot)}
    profiles = _profiles(db, only_active(db, building.id, owner_ids))
    return [
        MyBooking(
            booking,
            spot,
            _owners(spot, booking, profiles),
            extend_limit(db, building, booking, now),
        )
        for booking, spot in rows
    ]


@dataclass
class SpotBooking:
    booking: Booking
    spot: Spot
    booker: Profile | None


def spot_bookings(
    db: Session, building: Building, user_id: uuid.UUID, now: datetime
) -> list[SpotBooking]:
    """Bookings on the caller's spots, of the last 30 days and the future (design 7.6 item 7).

    On each spot, only bookings of the caller's own time there: a new holder doesn't see
    who booked the spot from the one before (CR-23). A booking counts if it ends after
    the caller got the spot and wasn't cancelled before that. A replace invite cancels
    the old holder's future bookings and assigns the new one at the same moment, so
    those stay hidden too. An entry without a time (assigned before CR-23) keeps the
    full 30 days.
    """
    oldest = now - HISTORY
    mine = []
    for spot in building_spots(db, building.id):
        if user_id not in residents_of(spot):
            continue
        since = assigned_since(spot, user_id)
        if since is None:
            rule = sa.func.upper(Booking.period) > oldest
        else:
            rule = sa.and_(
                sa.func.upper(Booking.period) > max(oldest, since),
                sa.or_(Booking.cancelled_at.is_(None), Booking.cancelled_at > since),
            )
        mine.append(sa.and_(Booking.spot_id == spot.id, rule))
    if not mine:
        return []
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(sa.or_(*mine))
        .order_by(sa.func.lower(Booking.period), Spot.id)
    ).all()
    profiles = _profiles(db, {b.user_id for b, _ in rows if b.user_id is not None})
    return [
        SpotBooking(booking, spot, profiles.get(booking.user_id) if booking.user_id else None)
        for booking, spot in rows
    ]


def _profiles(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, Profile]:
    if not ids:
        return {}
    return {p.user_id: p for p in db.scalars(sa.select(Profile).where(Profile.user_id.in_(ids)))}


# --- the tick ------------------------------------------------------------------------


def start_due_bookings(db: Session, now: datetime) -> int:
    """Mark bookings whose time has come as started. Safe to run twice."""
    result = db.execute(
        sa.update(Booking)
        .where(Booking.status == BookingStatus.CONFIRMED, sa.func.lower(Booking.period) <= now)
        .values(status=BookingStatus.ACTIVE)
    )
    db.commit()
    return result.rowcount
