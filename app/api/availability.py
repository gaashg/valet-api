# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""An owner's availability: windows and recurring rules (design 7.5, 8.1, 9.1).

Only residents assigned to a spot change its availability. Every change answers with
the caller's spots as they are now, so the screen redraws from one source.
"""

import uuid
from datetime import date, datetime, time
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import AfterValidator, AwareDatetime, BaseModel, Field

from app.api.reasons import ChosenReason
from app.auth.access import ActiveMember, DbSession
from app.errors import error_responses
from app.services import availability as service
from app.services import notifications, parking_requests
from app.timeslots import Interval, Now

router = APIRouter(prefix="/availability", tags=["availability"])


def _wall_clock(value: time) -> time:
    """A rule's hours are local wall-clock times, so a time zone makes no sense here."""
    if value.tzinfo is not None:
        raise ValueError("local time only")
    return value


LocalTime = Annotated[time, AfterValidator(_wall_clock)]
Weekday = Annotated[int, Field(ge=1, le=7)]


class PeriodIn(BaseModel):
    spot_id: uuid.UUID
    start: AwareDatetime
    end: AwareDatetime


class RuleIn(BaseModel):
    spot_id: uuid.UUID
    weekdays: list[Weekday] = Field(min_length=1, max_length=7)  # 1 = Monday ... 7 = Sunday
    start_time: LocalTime
    end_time: LocalTime  # at or before start_time: ends the next day
    valid_from: date | None = None  # default: today
    valid_until: date | None = None  # default: no end


class SkipIn(BaseModel):
    date: date
    reason: ChosenReason | None = None  # needed only if that day has bookings


class WindowOut(BaseModel):
    start: datetime
    end: datetime
    rule_id: uuid.UUID | None  # set while the whole window comes from one rule


class RuleOut(BaseModel):
    id: uuid.UUID
    weekdays: list[int]
    start_time: time
    end_time: time
    valid_from: date
    valid_until: date | None
    skip_dates: list[date]


class SpotAvailabilityOut(BaseModel):
    spot_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    is_active: bool
    windows: list[WindowOut]
    rules: list[RuleOut]


class AvailabilityOut(BaseModel):
    spots: list[SpotAvailabilityOut]
    kept_bookings: int = 0  # after deleting a rule: bookings left in place
    cancelled_bookings: int = 0  # after taking back booked time, with a reason


def _mine(
    db: DbSession, member: ActiveMember, now: datetime, kept: int = 0, cancelled: int = 0
) -> AvailabilityOut:
    spots = service.my_availability(db, member.building.id, member.user_id, now)
    return AvailabilityOut(
        spots=[
            SpotAvailabilityOut(
                spot_id=s.spot.id,
                number=s.spot.number,
                floor=s.spot.floor,
                entrance=s.spot.entrance,
                is_active=s.spot.is_active,
                windows=[
                    WindowOut(start=i.start, end=i.end, rule_id=w.rule_id)
                    for w in s.windows
                    for i in [Interval.of(w.period)]
                ],
                rules=[
                    RuleOut(
                        id=r.id,
                        weekdays=r.weekdays,
                        start_time=r.start_time,
                        end_time=r.end_time,
                        valid_from=r.valid_from,
                        valid_until=r.valid_until,
                        skip_dates=r.skip_dates,
                    )
                    for r in s.rules
                ],
            )
            for s in spots
        ],
        kept_bookings=kept,
        cancelled_bookings=cancelled,
    )


@router.get("", response_model=AvailabilityOut, responses=error_responses(401, 403))
def my_availability(member: ActiveMember, db: DbSession, now: Now) -> AvailabilityOut:
    """The caller's spots, with current and future windows and the recurring rules."""
    return _mine(db, member, now)


@router.post("", response_model=AvailabilityOut, responses=error_responses(401, 403, 404, 409, 422))
def publish(body: PeriodIn, member: ActiveMember, db: DbSession, now: Now) -> AvailabilityOut:
    """Publish free time. Rounded out to 10 minutes and merged with touching windows.

    "Free now" is a start of now: a start in the past begins at the current slot.
    """
    spot, period = service.publish(
        db, member.building, member.user_id, body.spot_id, body.start, body.end, now
    )
    # Design 8.1 item 4: an open request this window covers. After the commit, so a
    # failure here never undoes the publish.
    parking_requests.notify_found(db, member.building, spot, period, now)
    notifications.send_pending(db, now)
    return _mine(db, member, now)


@router.delete(
    "", response_model=AvailabilityOut, responses=error_responses(401, 403, 404, 409, 422)
)
def withdraw(
    member: ActiveMember,
    db: DbSession,
    now: Now,
    spot_id: Annotated[uuid.UUID, Query()],
    start: Annotated[AwareDatetime, Query()],
    end: Annotated[AwareDatetime, Query()],
    reason: Annotated[ChosenReason | None, Query()] = None,
) -> AvailabilityOut:
    """Shorten or cancel free time.

    A booked part needs a reason (else 409 HAS_BOOKINGS): its bookings are cancelled
    whole. A booking that has started can't be cancelled (409 BOOKING_STARTED).
    """
    cancelled = service.withdraw(
        db, member.building, member.user_id, spot_id, start, end, now, reason
    )
    notifications.send_pending(db, now)
    return _mine(db, member, now, cancelled=cancelled)


@router.post(
    "/rules",
    response_model=AvailabilityOut,
    responses=error_responses(401, 403, 404, 409, 422, 429),
)
def add_rule(body: RuleIn, member: ActiveMember, db: DbSession, now: Now) -> AvailabilityOut:
    """A recurring rule. Its windows appear at once, up to the booking horizon."""
    data = service.RuleInput(
        spot_id=body.spot_id,
        weekdays=body.weekdays,
        start_time=body.start_time.replace(second=0, microsecond=0),
        end_time=body.end_time.replace(second=0, microsecond=0),
        valid_from=body.valid_from,
        valid_until=body.valid_until,
    )
    service.add_rule(db, member.building, member.user_id, data, now)
    return _mine(db, member, now)


@router.post(
    "/rules/{rule_id}/skip",
    response_model=AvailabilityOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def skip_date(
    rule_id: uuid.UUID, body: SkipIn, member: ActiveMember, db: DbSession, now: Now
) -> AvailabilityOut:
    """Skip one date of a rule. Bookings on that date need a reason, as in withdraw."""
    cancelled = service.skip_date(
        db, member.building, member.user_id, rule_id, body.date, now, body.reason
    )
    notifications.send_pending(db, now)
    return _mine(db, member, now, cancelled=cancelled)


@router.delete(
    "/rules/{rule_id}", response_model=AvailabilityOut, responses=error_responses(401, 403, 404)
)
def delete_rule(
    rule_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now
) -> AvailabilityOut:
    """Delete a rule and its future free time. Booked time stays, under its bookings."""
    kept = service.delete_rule(db, member.building, member.user_id, rule_id, now)
    return _mine(db, member, now, kept)
