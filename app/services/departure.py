# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A resident leaves the building: tenant change (design 7.3 items 7-8, 8.7).

It runs inside the action that made them leave: a "replace" invite that was accepted, or
the admin's "עזב". The caller holds every spot of the building locked (the lock order in
``app.services.locking``), so the bookings and windows below can't change meanwhile.

1. Their future bookings are cancelled, and their guest links stop working.
2. Their open parking requests close.
3. A spot they held that has no resident left loses its future windows and rules. Other
   residents' future bookings on it are cancelled, and each booker is told, with a link
   to search for another spot.
4. They are told on their own channel, or by email when they have none.

Bookings that have started are left to end as usual. Each step goes to the audit log.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import AvailabilityRule, Booking, Building, GuestPass, Spot
from app.models.enums import CancelReason
from app.services import audit, notifications, parking_requests
from app.services.availability import cancel_booking, future_bookings, withdraw_future
from app.services.spots import residents_of
from app.timeslots import Interval


@dataclass(frozen=True)
class Departure:
    bookings: int  # their own future bookings, cancelled
    links: int  # their guest links, stopped
    requests: int  # their open parking requests, closed
    spots: list[str]  # spots left without a resident, released


def _period(booking: Booking) -> dict[str, str]:
    period = Interval.of(booking.period)
    return {"start": period.start.isoformat(), "end": period.end.isoformat()}


def release_spot(
    db: Session, building: Building, spot: Spot, *, actor_id: uuid.UUID, now: datetime
) -> int:
    """The spot has no resident: its future windows and rules go, and so do the future
    bookings on it. Returns how many bookings were cancelled."""
    cancelled = future_bookings(db, Booking.spot_id == spot.id, now)
    for booking in cancelled:
        cancel_booking(booking, CancelReason.TENANT_CHANGE, now)
        if booking.user_id is not None:
            notifications.notify(
                db,
                booking.user_id,
                "tenant_change_cancelled",
                {"spot": spot.number, **_period(booking)},
                building_id=building.id,
                now=now,
            )
    db.flush()

    withdraw_future(db, spot, now)
    rules = db.execute(sa.delete(AvailabilityRule).where(AvailabilityRule.spot_id == spot.id))

    audit.record(
        db,
        action="spot.released",
        entity="spot",
        entity_id=spot.id,
        building_id=building.id,
        actor_id=actor_id,
        change={"number": spot.number, "cancelled": len(cancelled), "rules": rules.rowcount},
    )
    return len(cancelled)


def depart(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    held: list[Spot],
    *,
    actor_id: uuid.UUID,
    now: datetime,
) -> Departure:
    """Everything that follows a resident's leaving. ``held``: the spots they held, already
    unassigned. The caller records the leaving itself in the audit log."""
    own = future_bookings(
        db, sa.and_(Booking.building_id == building.id, Booking.user_id == user_id), now
    )
    for booking in own:
        cancel_booking(booking, CancelReason.TENANT_CHANGE, now)

    links = db.execute(
        sa.update(GuestPass)
        .where(
            GuestPass.building_id == building.id,
            GuestPass.created_by == user_id,
            GuestPass.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    ).rowcount

    requests = parking_requests.close_for_departure(db, building.id, user_id, now)

    released = [spot for spot in held if not residents_of(spot)]
    for spot in released:
        release_spot(db, building, spot, actor_id=actor_id, now=now)

    notifications.notify(
        db, user_id, "member_left", {"building": building.name}, building_id=building.id, now=now
    )
    return Departure(
        bookings=len(own),
        links=links,
        requests=requests,
        spots=[spot.number for spot in released],
    )
