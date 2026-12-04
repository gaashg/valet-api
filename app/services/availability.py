# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Availability: windows an owner publishes, and recurring rules (design 7.5, 8.1).

A spot's windows are stored merged: no two rows of one spot overlap or touch. Every
change locks the spot row first, the same lock a booking takes (design 9.2), so windows
never change under a booking that is being made.

Free time is never stored. Search computes it as availability minus bookings
(design 5.3, 9.2).
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Availability, AvailabilityRule, Booking, Building, Spot
from app.models.enums import BLOCKING_BOOKING_STATUSES, BookingStatus, CancelReason
from app.services import notifications
from app.services.spots import building_spots, get_spot, natural_key, residents_of
from app.timeslots import (
    DAY,
    DEFAULT_TIMEZONE,
    Interval,
    clip,
    daily_window,
    floor_slot,
    local_today,
    nominal_length,
    subtract,
    total,
    union,
)

MIN_WINDOW = timedelta(minutes=30)  # design 7.5, item 3
# How far ahead an owner may publish: the most "days ahead" a building can allow (7.1).
PUBLISH_MAX_DAYS = 90
MAX_RULES_PER_SPOT = 10
MAX_SEARCH_QUANTITY = 20


def zone_of(building: Building) -> ZoneInfo:
    return ZoneInfo(building.timezone or DEFAULT_TIMEZONE)


def bookable_by(spot: Spot, user_id: uuid.UUID) -> bool:
    """Residents book other residents' active spots, never their own."""
    return spot.is_active and user_id not in residents_of(spot)


def held_spot(db: Session, building_id: uuid.UUID, user_id: uuid.UUID, spot_id: uuid.UUID) -> Spot:
    """A spot the caller is assigned to, locked for the rest of the transaction."""
    spot = get_spot(db, building_id, spot_id, for_update=True)
    if user_id not in residents_of(spot):
        raise ApiError(403, "NOT_YOUR_SPOT")
    return spot


def _require_active(spot: Spot) -> None:
    if not spot.is_active:
        raise ApiError(409, "SPOT_INACTIVE")


def _future_period(start: datetime, end: datetime, now: datetime) -> Interval:
    """The request's period, rounded out to slots, starting no earlier than this slot."""
    if end <= start:
        raise ApiError(422, "INVALID_RANGE")
    period = Interval(start, end).rounded_out()
    if period.end <= now:
        raise ApiError(422, "IN_THE_PAST")
    return Interval(max(period.start, floor_slot(now)), period.end)


def booking_period(building: Building, start: datetime, end: datetime, now: datetime) -> Interval:
    """A period to search or book: future slots, within the building's limits (7.1)."""
    settings = building.effective_settings()
    period = _future_period(start, end, now)
    if period.length > timedelta(minutes=settings.max_booking_minutes):
        raise ApiError(422, "BOOKING_TOO_LONG")
    if period.end > floor_slot(now) + timedelta(days=settings.max_days_ahead):
        raise ApiError(422, "TOO_FAR_AHEAD")
    return period


def _bookings_in(db: Session, spot_id: uuid.UUID, period: Interval) -> list[Booking]:
    """The spot's bookings that hold time in ``period``."""
    return list(
        db.scalars(
            sa.select(Booking).where(
                Booking.spot_id == spot_id,
                Booking.status.in_(BLOCKING_BOOKING_STATUSES),
                Booking.period.overlaps(period.as_range()),
            )
        )
    )


def booked_periods(db: Session, spot_id: uuid.UUID, period: Interval) -> list[Interval]:
    return [Interval.of(b.period) for b in _bookings_in(db, spot_id, period)]


def cancel_booking(booking: Booking, reason: CancelReason, now: datetime) -> None:
    """Its time is free again at once: only open bookings hold a spot."""
    booking.status = BookingStatus.CANCELLED
    booking.cancelled_at = now
    booking.cancel_reason = reason.value


def not_started(now: datetime) -> sa.ColumnElement[bool]:
    """Bookings that can still be cancelled. A booking that has started is left to end:
    cancelling it answers BOOKING_STARTED. The tick may not have marked a due one yet."""
    return sa.and_(Booking.status == BookingStatus.CONFIRMED, sa.func.lower(Booking.period) > now)


def future_bookings(db: Session, condition: sa.ColumnElement[bool], now: datetime) -> list[Booking]:
    """The bookings that match and haven't started, locked, in a fixed order."""
    return list(
        db.scalars(
            sa.select(Booking)
            .where(condition, not_started(now))
            .order_by(Booking.id)
            .with_for_update()
        )
    )


def _cancel_for_owner(
    db: Session,
    spot: Spot,
    periods: list[Interval],
    reason: CancelReason | None,
    now: datetime,
) -> int:
    """Design 7.5, item 5: the owner takes back booked time, with a reason.

    Every booking that holds time in ``periods`` is cancelled whole. Bookings that have
    started are never cancelled this way. The bookers are told (design 10.2). Returns how
    many were cancelled.
    """
    found = {b.id: b for period in periods for b in _bookings_in(db, spot.id, period)}
    booked = list(found.values())
    if not booked:
        return 0
    if reason is None:
        raise ApiError(409, "HAS_BOOKINGS")
    if any(Interval.of(b.period).start <= now for b in booked):
        raise ApiError(409, "BOOKING_STARTED")
    for booking in booked:
        cancel_booking(booking, reason, now)
        notifications.notify_cancelled(db, booking, spot, now, by_admin=False)
    return len(booked)


# --- windows -------------------------------------------------------------------------


def add_window(
    db: Session,
    spot: Spot,
    period: Interval,
    created_by: str,
    rule_id: uuid.UUID | None = None,
) -> None:
    """Merge ``period`` into the spot's windows from the same source. The spot row must
    be locked.

    A source is one rule, or one person's one-off time. Windows from different sources
    are kept apart, and may overlap or touch: everything that reads them takes their
    union. So deleting a rule or skipping its date takes away exactly that rule's time,
    and a person's one-off time can still be told apart on a shared spot.
    """
    same_rule = (
        Availability.rule_id.is_(None) if rule_id is None else Availability.rule_id == rule_id
    )
    near = [
        window
        for window in db.scalars(
            sa.select(Availability).where(
                Availability.spot_id == spot.id,
                same_rule,
                sa.or_(
                    Availability.period.overlaps(period.as_range()),
                    Availability.period.adjacent_to(period.as_range()),
                ),
            )
        )
        # created_by is encrypted, so one-off time is matched to its person here.
        if rule_id is not None or window.created_by == created_by
    ]
    if len(near) == 1:
        existing = Interval.of(near[0].period)
        if existing.start <= period.start and period.end <= existing.end:
            return  # already published
    # Everything here overlaps or touches ``period``, so the union is one window.
    (merged,) = union([period, *(Interval.of(w.period) for w in near)])
    for window in near:
        db.delete(window)
    db.add(
        Availability(
            building_id=spot.building_id,
            spot_id=spot.id,
            period=merged.as_range(),
            rule_id=rule_id,
            created_by=created_by,
        )
    )
    db.flush()


def withdraw_future(db: Session, spot: Spot, now: datetime) -> None:
    """Take every future window off the spot, of every source. Time under an open booking
    stays published (a booking that has started keeps its time), as when a rule is
    deleted. The spot row must be locked."""
    earliest = floor_slot(now)
    windows = db.scalars(
        sa.select(Availability).where(
            Availability.spot_id == spot.id, sa.func.upper(Availability.period) > earliest
        )
    ).all()
    future = [
        Interval(max(Interval.of(w.period).start, earliest), Interval.of(w.period).end)
        for w in windows
    ]
    for period in future:
        for part in subtract([period], booked_periods(db, spot.id, period)):
            cut_window(db, spot, part)


def cut_window(
    db: Session, spot: Spot, period: Interval, *, rule_id: uuid.UUID | None = None
) -> None:
    """Remove ``period`` from the spot's windows. The spot row must be locked.

    By default from every source: the owner says the spot isn't free then. With
    ``rule_id``, only from that rule's windows, when the rule itself goes or skips a day.
    """
    query = sa.select(Availability).where(
        Availability.spot_id == spot.id,
        Availability.period.overlaps(period.as_range()),
    )
    if rule_id is not None:
        query = query.where(Availability.rule_id == rule_id)
    windows = db.scalars(query).all()
    for window in windows:
        rest = subtract([Interval.of(window.period)], [period])
        db.delete(window)
        for part in rest:
            db.add(
                Availability(
                    building_id=window.building_id,
                    spot_id=window.spot_id,
                    period=part.as_range(),
                    rule_id=window.rule_id,
                    created_by=window.created_by,
                )
            )
    db.flush()


def publish(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    spot_id: uuid.UUID,
    start: datetime,
    end: datetime,
    now: datetime,
) -> tuple[Spot, Interval]:
    """Design 8.1: the owner's spot is free in this period. Anyone may book it at once."""
    spot = held_spot(db, building.id, user_id, spot_id)
    _require_active(spot)
    period = _future_period(start, end, now)
    if period.length < MIN_WINDOW:
        raise ApiError(422, "WINDOW_TOO_SHORT")
    if period.end > floor_slot(now) + timedelta(days=PUBLISH_MAX_DAYS):
        raise ApiError(422, "TOO_FAR_AHEAD")
    add_window(db, spot, period, str(user_id))
    db.commit()
    return spot, period


def withdraw(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    spot_id: uuid.UUID,
    start: datetime,
    end: datetime,
    now: datetime,
    reason: CancelReason | None = None,
) -> int:
    """Design 7.5, item 5: shorten or cancel published time.

    Free parts go freely. A booked part needs a reason, and its bookings are cancelled
    whole, and the bookers are told. Returns how many bookings were cancelled.
    """
    spot = held_spot(db, building.id, user_id, spot_id)
    period = _future_period(start, end, now)
    cancelled = _cancel_for_owner(db, spot, [period], reason, now)
    cut_window(db, spot, period)
    db.commit()
    return cancelled


# --- recurring rules -----------------------------------------------------------------


@dataclass(frozen=True)
class RuleInput:
    spot_id: uuid.UUID
    weekdays: list[int]  # ISO: 1 = Monday ... 7 = Sunday
    start_time: time
    end_time: time
    valid_from: date | None
    valid_until: date | None


def _get_rule(db: Session, building_id: uuid.UUID, rule_id: uuid.UUID) -> AvailabilityRule:
    rule = db.scalar(
        sa.select(AvailabilityRule).where(
            AvailabilityRule.id == rule_id, AvailabilityRule.building_id == building_id
        )
    )
    if rule is None:
        raise ApiError(404, "RULE_NOT_FOUND")
    return rule


def _published_by_others(
    db: Session, spot: Spot, period: Interval, rule_id: uuid.UUID
) -> list[Interval]:
    """The spot's windows in ``period`` that don't come from this rule."""
    return [
        Interval.of(p)
        for p in db.scalars(
            sa.select(Availability.period).where(
                Availability.spot_id == spot.id,
                Availability.period.overlaps(period.as_range()),
                Availability.rule_id.is_distinct_from(rule_id),
            )
        )
    ]


def horizon_of(building: Building, now: datetime) -> date:
    """The last local day rules are expanded to: as far as bookings may reach (7.1)."""
    days = building.effective_settings().max_days_ahead
    return local_today(now, zone_of(building)) + timedelta(days=days)


def expand_rule(
    db: Session, rule: AvailabilityRule, spot: Spot, building: Building, now: datetime
) -> int:
    """Turn the rule into windows up to the horizon. Returns how many were added.

    Days already expanded are not touched again, so time the owner withdrew from a
    rule's window stays withdrawn. The spot row must be locked.
    """
    zone = zone_of(building)
    last = horizon_of(building, now)
    if rule.valid_until is not None:
        last = min(last, rule.valid_until)
    # From yesterday: an overnight window that started yesterday may still be running.
    first = max(rule.valid_from, local_today(now, zone) - DAY)
    if rule.expanded_until is not None:
        first = max(first, rule.expanded_until + DAY)
    added = 0
    day = first
    earliest = floor_slot(now)
    while day <= last:
        if day.isoweekday() in rule.weekdays and day not in rule.skip_dates:
            window = daily_window(day, rule.start_time, rule.end_time, zone)
            if window is not None and window.end > earliest:
                window = Interval(max(window.start, earliest), window.end)
                add_window(db, spot, window, rule.created_by, rule.id)
                added += 1
        day += DAY
    if rule.expanded_until is None or last > rule.expanded_until:
        rule.expanded_until = last
    return added


def add_rule(
    db: Session, building: Building, user_id: uuid.UUID, data: RuleInput, now: datetime
) -> None:
    """Design 7.5, item 4: weekdays, hours and a validity period."""
    spot = held_spot(db, building.id, user_id, data.spot_id)
    _require_active(spot)
    if nominal_length(data.start_time, data.end_time) < MIN_WINDOW:
        raise ApiError(422, "WINDOW_TOO_SHORT")
    today = local_today(now, zone_of(building))
    valid_from = max(data.valid_from or today, today)
    if data.valid_until is not None and data.valid_until < valid_from:
        raise ApiError(422, "INVALID_RANGE")
    count = db.scalar(
        sa.select(sa.func.count())
        .select_from(AvailabilityRule)
        .where(AvailabilityRule.spot_id == spot.id)
    )
    if (count or 0) >= MAX_RULES_PER_SPOT:
        raise ApiError(429, "LIMIT_REACHED")
    rule = AvailabilityRule(
        building_id=building.id,
        spot_id=spot.id,
        created_by=str(user_id),
        weekdays=sorted(set(data.weekdays)),
        start_time=data.start_time,
        end_time=data.end_time,
        valid_from=valid_from,
        valid_until=data.valid_until,
        skip_dates=[],
    )
    db.add(rule)
    db.flush()
    expand_rule(db, rule, spot, building, now)
    db.commit()


def skip_date(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    rule_id: uuid.UUID,
    day: date,
    now: datetime,
    reason: CancelReason | None = None,
) -> int:
    """Design 7.5, item 4: "skip this date". Its window goes away if it already exists.

    Only the rule's own window goes: time published by hand on that day stays, and so do
    the bookings inside it. Other bookings in the window are cancelled only with a
    reason, as in ``withdraw``.
    """
    rule = _get_rule(db, building.id, rule_id)
    spot = held_spot(db, building.id, user_id, rule.spot_id)
    zone = zone_of(building)
    today = local_today(now, zone)
    if day < today:
        raise ApiError(422, "IN_THE_PAST")
    cancelled = 0
    expanded = rule.expanded_until is not None and day <= rule.expanded_until
    if expanded and day.isoweekday() in rule.weekdays and day not in rule.skip_dates:
        window = daily_window(day, rule.start_time, rule.end_time, zone)
        if window is not None and window.end > now:
            window = Interval(max(window.start, floor_slot(now)), window.end)
            others = _published_by_others(db, spot, window, rule.id)
            cancelled = _cancel_for_owner(db, spot, subtract([window], others), reason, now)
            cut_window(db, spot, window, rule_id=rule.id)
    # Past dates no longer matter, so the list stays short.
    rule.skip_dates = sorted(d for d in {*rule.skip_dates, day} if d >= today)
    db.commit()
    return cancelled


def delete_rule(
    db: Session, building: Building, user_id: uuid.UUID, rule_id: uuid.UUID, now: datetime
) -> int:
    """Stop the rule and withdraw the free part of its future windows.

    Booked time stays published under its bookings; cancelling a booking is a separate,
    explicit step. Time from other sources, such as one-off time on the same hours,
    stays. Returns how many bookings were left in place.
    """
    rule = _get_rule(db, building.id, rule_id)
    spot = held_spot(db, building.id, user_id, rule.spot_id)
    earliest = floor_slot(now)
    windows = db.scalars(
        sa.select(Availability).where(
            Availability.rule_id == rule.id, sa.func.upper(Availability.period) > earliest
        )
    ).all()
    future = [
        Interval(max(Interval.of(w.period).start, earliest), Interval.of(w.period).end)
        for w in windows
    ]
    kept = 0
    for period in future:
        booked = booked_periods(db, spot.id, period)
        kept += len(booked)
        for part in subtract([period], booked):
            cut_window(db, spot, part, rule_id=rule.id)
    db.delete(rule)  # what is left of its windows becomes one-off time (SET NULL)
    db.commit()
    return kept


def expand_due_rules(db: Session, now: datetime) -> int:
    """The tick's job (design 10.3): expand every rule that hasn't reached its horizon.

    Cheap enough to run on every tick, and safe to run twice. Each rule gets its own
    short transaction.
    """
    rows = db.execute(
        sa.select(AvailabilityRule.id, AvailabilityRule.expanded_until, Building)
        .join(Building, Building.id == AvailabilityRule.building_id)
        .join(Spot, Spot.id == AvailabilityRule.spot_id)
        .where(Spot.is_active)
    ).all()
    db.rollback()  # release the snapshot; each rule below locks its own spot
    expanded = 0
    for rule_id, expanded_until, building in rows:
        if expanded_until is not None and expanded_until >= horizon_of(building, now):
            continue
        rule = db.get(AvailabilityRule, rule_id)
        if rule is None:
            continue
        spot = get_spot(db, building.id, rule.spot_id, for_update=True)
        db.refresh(rule)  # read again under the lock: the owner may have changed it
        if spot.is_active:
            expand_rule(db, rule, spot, building, now)
            expanded += 1
        db.commit()
    return expanded


# --- reading -------------------------------------------------------------------------


@dataclass(frozen=True)
class ShownWindow:
    period: Interval
    rule_id: uuid.UUID | None  # set while the whole window comes from one rule


@dataclass
class SpotAvailability:
    spot: Spot
    windows: list[ShownWindow]
    rules: list[AvailabilityRule]


def _shown(rows: list[Availability]) -> list[ShownWindow]:
    """One window per stretch of published time, whatever its sources."""
    periods = [(Interval.of(w.period), w.rule_id) for w in rows]
    shown = []
    for piece in union(period for period, _ in periods):
        inside = {rule for period, rule in periods if piece.start <= period.start < piece.end}
        shown.append(ShownWindow(piece, inside.pop() if len(inside) == 1 else None))
    return shown


def my_availability(
    db: Session, building_id: uuid.UUID, user_id: uuid.UUID, now: datetime
) -> list[SpotAvailability]:
    """The caller's spots, with their current and future windows and their rules."""
    spots = sorted(
        (s for s in building_spots(db, building_id) if user_id in residents_of(s)),
        key=lambda s: natural_key(s.number),
    )
    ids = [s.id for s in spots]
    windows: dict[uuid.UUID, list[Availability]] = defaultdict(list)
    for window in db.scalars(
        sa.select(Availability)
        .where(Availability.spot_id.in_(ids), sa.func.upper(Availability.period) > now)
        .order_by(sa.func.lower(Availability.period))
    ):
        windows[window.spot_id].append(window)
    rules: dict[uuid.UUID, list[AvailabilityRule]] = defaultdict(list)
    for rule in db.scalars(
        sa.select(AvailabilityRule)
        .where(AvailabilityRule.spot_id.in_(ids))
        .order_by(AvailabilityRule.created_at, AvailabilityRule.id)
    ):
        rules[rule.spot_id].append(rule)
    return [SpotAvailability(s, _shown(windows[s.id]), rules[s.id]) for s in spots]


@dataclass
class Occupancy:
    """Published windows and open bookings per spot, in one period (design 9.2)."""

    windows: dict[uuid.UUID, list[Interval]]
    booked: dict[uuid.UUID, list[Interval]]

    def free(self, spot_id: uuid.UUID, period: Interval) -> list[Interval]:
        """Free time = availability minus bookings, inside ``period``."""
        return clip(subtract(self.windows[spot_id], self.booked[spot_id]), period)

    def is_free(self, spot_id: uuid.UUID, period: Interval) -> bool:
        return self.free(spot_id, period) == [period]

    def is_published(self, spot_id: uuid.UUID, period: Interval) -> bool:
        return clip(self.windows[spot_id], period) == [period]


def occupancy(
    db: Session,
    building_id: uuid.UUID,
    period: Interval,
    spot_ids: list[uuid.UUID] | None = None,
) -> Occupancy:
    """Two queries for the whole building, or for ``spot_ids`` only."""
    wanted = period.as_range()
    windows_query = sa.select(Availability.spot_id, Availability.period).where(
        Availability.building_id == building_id, Availability.period.overlaps(wanted)
    )
    bookings_query = sa.select(Booking.spot_id, Booking.period).where(
        Booking.building_id == building_id,
        Booking.status.in_(BLOCKING_BOOKING_STATUSES),
        Booking.period.overlaps(wanted),
    )
    if spot_ids is not None:
        windows_query = windows_query.where(Availability.spot_id.in_(spot_ids))
        bookings_query = bookings_query.where(Booking.spot_id.in_(spot_ids))
    windows: dict[uuid.UUID, list[Interval]] = defaultdict(list)
    for spot_id, window in db.execute(windows_query):
        windows[spot_id].append(Interval.of(window))
    booked: dict[uuid.UUID, list[Interval]] = defaultdict(list)
    for spot_id, booking in db.execute(bookings_query):
        booked[spot_id].append(Interval.of(booking))
    return Occupancy(windows, booked)


@dataclass
class SearchHit:
    spot: Spot
    free: list[Interval]
    free_minutes: int
    full: bool


def search(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
    now: datetime,
) -> tuple[Interval, list[SearchHit]]:
    """Design 7.6 and 9.2: free time = availability minus bookings, per spot.

    Spots free for the whole period come first, then partly free ones by how much is
    free. The caller's own spots and inactive spots are left out.
    """
    period = booking_period(building, start, end, now)
    taken = occupancy(db, building.id, period)
    hits: list[SearchHit] = []
    for spot in building_spots(db, building.id):
        if not bookable_by(spot, user_id):
            continue
        free = taken.free(spot.id, period)
        if not free:
            continue
        minutes = int(total(free).total_seconds() // 60)
        hits.append(SearchHit(spot, free, minutes, free == [period]))
    hits.sort(key=lambda h: (not h.full, -h.free_minutes, natural_key(h.spot.number)))
    return period, hits
