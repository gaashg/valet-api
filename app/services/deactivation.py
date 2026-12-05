# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The building admin edits a spot, and turns it off or on (design 7.2 item 2; CR-17).

An inactive spot can't be published or booked. Turning a spot off:

1. Refuses with ``409 SPOT_HAS_BOOKINGS`` while bookings that haven't started exist,
   unless the admin confirmed with ``cancel_bookings``. The screen knows the count first
   (``future_bookings`` in the spot list).
2. With the confirmation, cancels them with the reason ``maintenance``, and tells each
   booker. A booking that has started is left to end: it can't be cancelled.
3. Keeps the spot's windows and rules as they are. An inactive spot's windows can't be
   used: search, booking, extending, offers and parking requests all check
   ``is_active``, and the tick doesn't expand an inactive spot's rules. Withdrawing them
   would lose what the owner withdrew from a rule's day (CR-17, reviewer-response-2).
4. Tells the spot's residents, so they don't find out only when publishing fails.

Turning it on continues each rule from where it stopped, adding only the days that came
into the horizon while the spot was off, and tells the residents.
"""

import uuid
from collections.abc import Iterable
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import AvailabilityRule, Booking, Building, Spot
from app.models.enums import CancelReason
from app.services import audit, notifications
from app.services.availability import (
    cancel_booking,
    expand_rule,
    future_bookings,
    not_started,
)
from app.services.spots import SpotFields, active_residents_of, apply_fields, get_spot


def future_booking_counts(
    db: Session, spot_ids: Iterable[uuid.UUID], now: datetime
) -> dict[uuid.UUID, int]:
    """How many bookings on each spot haven't started: what turning it off would cancel."""
    ids = list(spot_ids)
    if not ids:
        return {}
    rows = db.execute(
        sa.select(Booking.spot_id, sa.func.count())
        .where(Booking.spot_id.in_(ids), not_started(now))
        .group_by(Booking.spot_id)
    ).all()
    return {spot_id: count for spot_id, count in rows}


def _rules(db: Session, spot: Spot) -> list[AvailabilityRule]:
    return list(
        db.scalars(
            sa.select(AvailabilityRule)
            .where(AvailabilityRule.spot_id == spot.id)
            .order_by(AvailabilityRule.id)
        )
    )


def _tell_residents(db: Session, spot: Spot, kind: str, now: datetime) -> None:
    for user_id in active_residents_of(db, spot):
        notifications.notify(
            db, user_id, kind, {"spot": spot.number}, building_id=spot.building_id, now=now
        )


def _turn_off(db: Session, spot: Spot, *, cancel_bookings: bool, now: datetime) -> int:
    """Returns how many bookings were cancelled."""
    pending = future_bookings(db, Booking.spot_id == spot.id, now)
    if pending and not cancel_bookings:
        raise ApiError(409, "SPOT_HAS_BOOKINGS")
    for booking in pending:
        cancel_booking(booking, CancelReason.MAINTENANCE, now)
        # The residents get one notice about the spot, not one per booking.
        notifications.notify_cancelled(db, booking, spot, now, by_admin=False)
    db.flush()
    _tell_residents(db, spot, "spot_deactivated", now)
    return len(pending)


def _turn_on(db: Session, building: Building, spot: Spot, now: datetime) -> None:
    for rule in _rules(db, spot):
        # From the rule's expanded_until: days expanded before stay as the owner left them.
        expand_rule(db, rule, spot, building, now)
    _tell_residents(db, spot, "spot_reactivated", now)


def edit_spot(
    db: Session,
    building: Building,
    admin_id: uuid.UUID,
    spot_id: uuid.UUID,
    fields: SpotFields,
    *,
    cancel_bookings: bool,
    now: datetime,
) -> Spot:
    spot = get_spot(db, building.id, spot_id, for_update=True)
    was_active = spot.is_active
    changed = apply_fields(db, spot, fields)
    if not changed:
        return spot
    change: dict[str, object] = {"fields": changed}
    if was_active and not spot.is_active:
        change["cancelled"] = _turn_off(db, spot, cancel_bookings=cancel_bookings, now=now)
    elif spot.is_active and not was_active:
        _turn_on(db, building, spot, now)
    audit.record(
        db,
        action="spot.edit",
        entity="spot",
        entity_id=spot.id,
        building_id=building.id,
        actor_id=admin_id,
        change=change,
    )
    return spot
