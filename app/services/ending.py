# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The end of a booking (module 6, design 7.7, 8.3, 10.2): reminders and overstay.

All of these run in the tick, every 5 minutes, and each is safe to run twice: a
notification's key holds the booking and its end, so an extended booking is reminded
again before its new end, and a second tick sends nothing.

1. Before the end (the building's ``reminder_minutes_before_end``, 15 by default): a
   reminder to the booker, with "פיניתי", "להאריך" (only if the spot stays free after)
   and the owner's contact.
2. At the end, without "פיניתי": a second reminder.
3. After the grace period (``overstay_grace_minutes``, 10 by default): the booking is
   marked ``overstay``. The admin's dashboard counts it, and the spot's holders hear
   once (open issue 1).
4. While it overstays, the booker hears every 15 minutes from the end, with what the
   next booking of the spot needs: "soon" when it starts within 2 hours, "now" from 30
   minutes before it. The next booker hears once that the spot is still taken, when
   the overstay starts or their booking comes within 2 hours, whichever is later; and
   "פיניתי" tells them it is free (``notifications.notify_next_free``).
5. An overstay nobody closed is closed by the system after half a day, so it doesn't
   stay on the booker's home screen and the admin's dashboard for ever. That also
   stops the repeats.
"""

import uuid
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Booking, Building, Spot
from app.models.enums import BookingActor, BookingStatus
from app.services.bookings import extend_limit
from app.services.notifications import notify, notify_spot_overstay
from app.timeslots import Interval

RUNNING = (BookingStatus.CONFIRMED, BookingStatus.ACTIVE)
# The longest reminder lead a building can set (BuildingSettings).
MAX_LEAD = timedelta(minutes=120)
# The message at the end is not sent once it is this late: the tick was down.
ENDED_LATE = timedelta(minutes=30)
# The next booker hears about an overstay once their booking starts within this, and
# the overstaying booker is asked to leave "soon" (open issue 1).
NEXT_WARNING = timedelta(hours=2)
# From this long before the next booking, the overstaying booker is asked to leave now.
NEXT_NOW = timedelta(minutes=30)
# The overstaying booker hears again this often, counted from the end.
OVERSTAY_REPEAT = timedelta(minutes=15)
CLOSE_OVERSTAY_AFTER = timedelta(hours=12)


class _Buildings:
    """Each building once per tick."""

    def __init__(self, db: Session) -> None:
        self._db = db
        self._cache: dict[uuid.UUID, Building] = {}

    def __call__(self, building_id: uuid.UUID) -> Building:
        if building_id not in self._cache:
            self._cache[building_id] = self._db.get_one(Building, building_id)
        return self._cache[building_id]


def _content(db: Session, building: Building, booking: Booking, spot: Spot, now: datetime):
    period = Interval.of(booking.period)
    content: dict[str, Any] = {
        "spot": spot.number,
        "start": period.start.isoformat(),
        "end": period.end.isoformat(),
        "booking": str(booking.id),
    }
    if not booking.for_guest:
        content["extend"] = extend_limit(db, building, booking, now) is not None
    return content


def remind_ending(db: Session, now: datetime) -> int:
    """Design 7.7 item 1: a reminder to the booker before the end."""
    end = sa.func.upper(Booking.period)
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(
            Booking.status.in_(RUNNING),
            Booking.user_id.is_not(None),
            sa.func.lower(Booking.period) <= now,
            end > now,
            end <= now + MAX_LEAD,
        )
    ).all()
    buildings = _Buildings(db)
    sent = 0
    for booking, spot in rows:
        building = buildings(booking.building_id)
        lead = timedelta(minutes=building.building_settings().reminder_minutes_before_end)
        period = Interval.of(booking.period)
        if period.end > now + lead:  # not yet; 0 turns the reminder off
            continue
        content = _content(db, building, booking, spot, now)
        content["minutes"] = max(1, round((period.end - now).total_seconds() / 60))
        row = notify(
            db,
            booking.user_id,
            "guest_reminder" if booking.for_guest else "booking_reminder",
            content,
            building_id=booking.building_id,
            now=now,
            dedupe_key=f"reminder:{booking.id}:{period.end.isoformat()}",
        )
        if row is not None:
            booking.reminder_at = now
            sent += 1
    db.commit()
    return sent


def remind_ended(db: Session, now: datetime) -> int:
    """Design 7.7 item 2: at the end, if the booker hasn't tapped "פיניתי"."""
    end = sa.func.upper(Booking.period)
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(
            Booking.status.in_(RUNNING),
            Booking.user_id.is_not(None),
            end <= now,
            end > now - ENDED_LATE,
        )
    ).all()
    buildings = _Buildings(db)
    sent = 0
    for booking, spot in rows:
        period = Interval.of(booking.period)
        row = notify(
            db,
            booking.user_id,
            "guest_ended" if booking.for_guest else "booking_ended",
            _content(db, buildings(booking.building_id), booking, spot, now),
            building_id=booking.building_id,
            now=now,
            dedupe_key=f"ended:{booking.id}:{period.end.isoformat()}",
        )
        sent += row is not None
    db.commit()
    return sent


def mark_overstays(db: Session, now: datetime) -> int:
    """Design 7.7 item 3: past the end and the grace period, without "פיניתי".

    One conditional UPDATE per candidate, so a "פיניתי" or an extension that commits
    while the tick runs wins: PostgreSQL re-checks the WHERE on the row it waited for
    (CR-8).
    """
    candidates = db.execute(
        sa.select(Booking.id, Booking.building_id).where(
            Booking.status.in_(RUNNING), sa.func.upper(Booking.period) <= now
        )
    ).all()
    buildings = _Buildings(db)
    marked = 0
    for booking_id, building_id in candidates:
        grace = timedelta(minutes=buildings(building_id).building_settings().overstay_grace_minutes)
        result = db.execute(
            sa.update(Booking)
            .where(
                Booking.id == booking_id,
                Booking.status.in_(RUNNING),
                sa.func.upper(Booking.period) <= now - grace,
            )
            .values(status=BookingStatus.OVERSTAY)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount:
            _tell_holders(db, booking_id, now)
        marked += result.rowcount
    db.commit()
    return marked


def _tell_holders(db: Session, booking_id: uuid.UUID, now: datetime) -> None:
    """Once, as the booking turns overstay: no dedupe key, since the key may not name
    a person, and the UPDATE above already happens once (DR-10)."""
    booking = db.get_one(Booking, booking_id)
    notify_spot_overstay(db, booking, db.get_one(Spot, booking.spot_id), now)


def _following(db: Session, overstay: Booking, now: datetime) -> Booking | None:
    """The spot's next booking by someone else, if it starts within ``NEXT_WARNING``."""
    ended = Interval.of(overstay.period).end
    following = db.scalar(
        sa.select(Booking)
        .where(
            Booking.spot_id == overstay.spot_id,
            Booking.status.in_(RUNNING),
            Booking.user_id.is_not(None),
            sa.func.lower(Booking.period) >= ended,
            sa.func.lower(Booking.period) < now + NEXT_WARNING,
            sa.func.upper(Booking.period) > now,
        )
        .order_by(sa.func.lower(Booking.period))
        .limit(1)
    )
    if following is None or following.user_id == overstay.user_id:
        return None
    return following


def remind_overstays(db: Session, now: datetime) -> int:
    """Open issue 1: the overstaying booker (for a guest, the resident who booked) hears
    every 15 minutes from the end, until "פיניתי", an extension or the 12-hour close.

    Only the current repeat is sent, so a tick that was down doesn't send a burst.
    """
    overstays = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(Booking.status == BookingStatus.OVERSTAY, Booking.user_id.is_not(None))
    ).all()
    buildings = _Buildings(db)
    sent = 0
    for booking, spot in overstays:
        period = Interval.of(booking.period)
        repeat = (now - period.end) // OVERSTAY_REPEAT
        if repeat < 1:  # the message at the end was the first
            continue
        content = _content(db, buildings(booking.building_id), booking, spot, now)
        following = _following(db, booking, now)
        if following is not None:
            starts = Interval.of(following.period).start
            content["next"] = "now" if starts - now <= NEXT_NOW else "soon"
        row = notify(
            db,
            booking.user_id,
            "guest_ended" if booking.for_guest else "booking_ended",
            content,
            building_id=booking.building_id,
            now=now,
            dedupe_key=f"overstay:{booking.id}:{period.end.isoformat()}:{repeat}",
        )
        sent += row is not None
    db.commit()
    return sent


def warn_next_bookers(db: Session, now: datetime) -> int:
    """Design 7.7 item 3: the next booking of an overstaying spot hears that it is still
    taken (open issue 1).

    Checked every tick while the overstay lasts, so a later booking hears once its
    start is near. The key names both bookings: "פיניתי" finds it, and tells the same
    people the spot is free (``notifications.notify_next_free``).
    """
    overstays = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(Booking.status == BookingStatus.OVERSTAY)
    ).all()
    sent = 0
    for overstay, spot in overstays:
        ended = Interval.of(overstay.period).end
        following = _following(db, overstay, now)
        if following is None:
            continue
        period = Interval.of(following.period)
        row = notify(
            db,
            following.user_id,
            "next_booking_at_risk",
            {
                "spot": spot.number,
                "start": period.start.isoformat(),
                "end": period.end.isoformat(),
                "ended": ended.isoformat(),
            },
            building_id=following.building_id,
            now=now,
            dedupe_key=f"at-risk:{following.id}:{overstay.id}",
        )
        sent += row is not None
    db.commit()
    return sent


def close_old_overstays(db: Session, now: datetime) -> int:
    result = db.execute(
        sa.update(Booking)
        .where(
            Booking.status == BookingStatus.OVERSTAY,
            sa.func.upper(Booking.period) <= now - CLOSE_OVERSTAY_AFTER,
        )
        .values(status=BookingStatus.COMPLETED, vacated_by=BookingActor.SYSTEM, vacated_at=now)
    )
    db.commit()
    return result.rowcount
