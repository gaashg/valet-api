# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

""" "I'm home and my spot is taken" (module 7, design 7.8, 8.4, 12.5.3).

A resident of a spot reports it taken:

- (א) A booking on the spot has started and is still open (running, or past its end
  without "פיניתי"): its booker hears first.
- (ב) The booker answers "זה לא אני", or there is no such booking: every active
  resident of the building hears, the building admin included. This is the only
  broadcast (design 7.8 item 5).

Whoever hears answers "מפנה תוך 5 דקות" or "זה לא אני". The reporter sees each answer
on the report's screen, and gets a notification for it, then marks the report solved.
A resident may report up to 5 times an hour. One open report per spot: reporting again
opens the same one.

Privacy (design 5.4): a report names a spot, so the reporter and the answers live in
``people``, encrypted, and ``requester_id`` stays empty. ``events`` holds only what
happened and when. Recipients see the spot, never who reported it.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Booking, Building, BuildingRequest, Profile, Role, Spot
from app.models.enums import (
    BookingActor,
    BookingStatus,
    MemberStatus,
    RequestKind,
    RequestStatus,
)
from app.services.bookings import first_name, lock_spots
from app.services.notifications import notify
from app.services.spots import residents_of
from app.strings import SOMEONE
from app.timeslots import Interval

REPORTS_PER_HOUR = 5
# An open report closes by itself after this: by then the reporter parked elsewhere.
REPORT_OPEN_FOR = timedelta(hours=2)
# Bookings that may be the car in the spot: started, and not vacated or cancelled.
_IN_SPOT = (BookingStatus.CONFIRMED, BookingStatus.ACTIVE, BookingStatus.OVERSTAY)


class Answer(StrEnum):
    COMING = "coming"  # "מפנה תוך 5 דקות"
    NOT_ME = "not_me"  # "זה לא אני"


class ReportRole(StrEnum):
    """How the caller relates to a report."""

    OWNER = "owner"  # a resident of the spot: sees the timeline, marks it solved
    BOOKER = "booker"  # asked first, as the booker of the spot (case א)
    RESIDENT = "resident"  # asked in the broadcast (case ב)


@dataclass
class TimelineItem:
    at: datetime
    type: str  # reported, sent_booker, answer, broadcast, resolved, expired
    name: str | None = None
    end: datetime | None = None  # sent_booker: the booking's end
    answer: Answer | None = None
    reason: str | None = None  # broadcast: no_booking or not_me
    count: int | None = None  # broadcast: how many residents were told


@dataclass
class ReportView:
    report: BuildingRequest
    spot: Spot
    role: ReportRole
    my_answer: Answer | None
    timeline: list[TimelineItem] = field(default_factory=list)  # for the owner only

    @property
    def can_answer(self) -> bool:
        return (
            self.role != ReportRole.OWNER
            and self.report.status == RequestStatus.OPEN
            and self.my_answer is None
        )


# --- people, encrypted ---------------------------------------------------------------


def requester_of(report: BuildingRequest) -> uuid.UUID | None:
    value = (report.people or {}).get("requester")
    return uuid.UUID(value) if value else None


def _answers(report: BuildingRequest) -> list[dict[str, Any]]:
    return list((report.people or {}).get("answers", []))


def _answer_of(report: BuildingRequest, user_id: uuid.UUID) -> Answer | None:
    for item in _answers(report):
        if item["user"] == str(user_id):
            return Answer(item["answer"])
    return None


def _add_answer(
    report: BuildingRequest, user_id: uuid.UUID, answer: Answer, booker: bool, now: datetime
) -> None:
    item = {
        "user": str(user_id),
        "answer": answer.value,
        "booker": booker,
        "at": now.isoformat(),
        # Its place among the events, for the timeline: times can be equal.
        "after": len(report.events or []),
    }
    # A new dict, so the encrypted column is saved.
    report.people = {**(report.people or {}), "answers": [*_answers(report), item]}


def _event(report: BuildingRequest, kind: str, now: datetime, **values: Any) -> None:
    report.events = [*(report.events or []), {"type": kind, "at": now.isoformat(), **values}]


def _broadcast_done(report: BuildingRequest) -> bool:
    return any(e["type"] == "broadcast" for e in report.events or [])


# --- reading -------------------------------------------------------------------------


def _occupied_reports(
    db: Session, building_id: uuid.UUID, *conditions: sa.ColumnElement[bool]
) -> list[BuildingRequest]:
    return list(
        db.scalars(
            sa.select(BuildingRequest)
            .where(
                BuildingRequest.building_id == building_id,
                BuildingRequest.kind == RequestKind.OCCUPIED,
                *conditions,
            )
            .order_by(BuildingRequest.created_at)
        )
    )


def _active_members(db: Session, building_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        db.scalars(
            sa.select(Role.user_id).where(
                Role.building_id == building_id, Role.status == MemberStatus.ACTIVE
            )
        )
    )


def _booking(db: Session, report: BuildingRequest) -> Booking | None:
    return db.get(Booking, report.booking_id) if report.booking_id else None


def _role(
    db: Session, report: BuildingRequest, spot: Spot, user_id: uuid.UUID
) -> ReportRole | None:
    if user_id in residents_of(spot) or user_id == requester_of(report):
        return ReportRole.OWNER
    booking = _booking(db, report)
    if booking is not None and booking.user_id == user_id:
        return ReportRole.BOOKER
    if _broadcast_done(report) and user_id in _active_members(db, report.building_id):
        return ReportRole.RESIDENT
    return None


def _first_names(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    profiles = db.scalars(sa.select(Profile).where(Profile.user_id.in_(ids)))
    return {p.user_id: first_name(p) or SOMEONE for p in profiles}


def _timeline(db: Session, report: BuildingRequest) -> list[TimelineItem]:
    """What the reporter sees (design 12.5.3): who was told, and what they answered."""
    booking = _booking(db, report)
    answers = _answers(report)
    wanted = {uuid.UUID(a["user"]) for a in answers}
    if booking is not None and booking.user_id is not None:
        wanted.add(booking.user_id)
    names = _first_names(db, wanted)
    booker_name = names.get(booking.user_id) if booking and booking.user_id else None

    def told(event: dict[str, Any]) -> TimelineItem:
        item = TimelineItem(at=datetime.fromisoformat(event["at"]), type=event["type"])
        if event["type"] == "sent_booker":
            item.name = booker_name or SOMEONE
            item.end = datetime.fromisoformat(event["end"])
        elif event["type"] == "broadcast":
            item.reason = event["reason"]
            item.count = event["count"]
        return item

    def answered(answer: dict[str, Any]) -> TimelineItem:
        return TimelineItem(
            at=datetime.fromisoformat(answer["at"]),
            type="answer",
            name=names.get(uuid.UUID(answer["user"]), SOMEONE),
            answer=Answer(answer["answer"]),
        )

    # A resident's "not me" in the broadcast is only for them: it says nothing.
    shown = [a for a in answers if a["booker"] or a["answer"] != Answer.NOT_ME]
    events = report.events or []
    items = []
    for index, event in enumerate(events):
        # An answer comes before what it caused (the broadcast after "not me").
        items += [answered(a) for a in shown if a["after"] == index]
        items.append(told(event))
    items += [answered(a) for a in shown if a["after"] >= len(events)]
    return items


def _view(db: Session, report: BuildingRequest, spot: Spot, role: ReportRole) -> ReportView:
    if role == ReportRole.OWNER:
        return ReportView(report, spot, role, None, _timeline(db, report))
    return ReportView(report, spot, role, None)


def view(db: Session, building: Building, user_id: uuid.UUID, report_id: uuid.UUID) -> ReportView:
    report = db.scalar(
        sa.select(BuildingRequest).where(
            BuildingRequest.id == report_id,
            BuildingRequest.building_id == building.id,
            BuildingRequest.kind == RequestKind.OCCUPIED,
        )
    )
    spot = db.get(Spot, report.spot_id) if report and report.spot_id else None
    role = _role(db, report, spot, user_id) if report and spot else None
    if role is None:
        raise ApiError(404, "REPORT_NOT_FOUND")  # don't confirm it exists
    result = _view(db, report, spot, role)
    result.my_answer = _answer_of(report, user_id)
    return result


def open_reports(db: Session, building: Building, user_id: uuid.UUID) -> list[ReportView]:
    """For home: the caller's open reports, and open ones that ask the caller."""
    found = []
    for report in _occupied_reports(db, building.id, BuildingRequest.status == RequestStatus.OPEN):
        spot = db.get(Spot, report.spot_id) if report.spot_id else None
        role = _role(db, report, spot, user_id) if spot else None
        if role is None:
            continue
        item = _view(db, report, spot, role)
        item.my_answer = _answer_of(report, user_id)
        if role == ReportRole.OWNER or item.can_answer:
            found.append(item)
    return found


# --- actions -------------------------------------------------------------------------


def _in_spot(db: Session, spot: Spot, reporter: uuid.UUID, now: datetime) -> Booking | None:
    """The booking whose car should be in the spot: the earliest that started and is open."""
    return db.scalar(
        sa.select(Booking)
        .where(
            Booking.spot_id == spot.id,
            Booking.status.in_(_IN_SPOT),
            Booking.user_id.is_not(None),
            Booking.user_id != reporter,
            sa.func.lower(Booking.period) <= now,
        )
        .order_by(sa.func.lower(Booking.period))
        .limit(1)
    )


def _broadcast(
    db: Session,
    report: BuildingRequest,
    spot: Spot,
    reason: str,
    skip: set[uuid.UUID],
    now: datetime,
) -> None:
    recipients = _active_members(db, report.building_id) - residents_of(spot) - skip
    for user_id in sorted(recipients):
        notify(
            db,
            user_id,
            "spot_occupied_all",
            {"spot": spot.number, "report": str(report.id)},
            building_id=report.building_id,
            now=now,
        )
    _event(report, "broadcast", now, reason=reason, count=len(recipients))


def report(
    db: Session, building: Building, user_id: uuid.UUID, spot_id: uuid.UUID, now: datetime
) -> ReportView:
    spot = lock_spots(db, building.id, [spot_id]).get(spot_id)
    if spot is None or user_id not in residents_of(spot):
        raise ApiError(404, "SPOT_NOT_FOUND")
    # One open report per spot, also when two residents of it tap at once (the lock).
    [existing] = _occupied_reports(
        db,
        building.id,
        BuildingRequest.spot_id == spot.id,
        BuildingRequest.status == RequestStatus.OPEN,
    )[-1:] or [None]
    if existing is not None:
        db.commit()
        return _view(db, existing, spot, ReportRole.OWNER)
    recent = _occupied_reports(
        db, building.id, BuildingRequest.created_at > now - timedelta(hours=1)
    )
    if sum(requester_of(r) == user_id for r in recent) >= REPORTS_PER_HOUR:
        raise ApiError(429, "TOO_MANY_REPORTS")

    booking = _in_spot(db, spot, user_id, now)
    new = BuildingRequest(
        id=uuid.uuid4(),
        building_id=building.id,
        kind=RequestKind.OCCUPIED,
        status=RequestStatus.OPEN,
        spot_id=spot.id,
        booking_id=booking.id if booking else None,
        people={"requester": str(user_id), "answers": []},
        events=[],
        created_at=now,
    )
    db.add(new)
    _event(new, "reported", now)
    if booking is not None:
        notify(
            db,
            booking.user_id,
            "spot_occupied",
            {"spot": spot.number, "report": str(new.id)},
            building_id=building.id,
            now=now,
        )
        _event(new, "sent_booker", now, end=Interval.of(booking.period).end.isoformat())
    else:
        _broadcast(db, new, spot, "no_booking", {user_id}, now)
    db.commit()
    return _view(db, new, spot, ReportRole.OWNER)


def _locked(db: Session, building: Building, report_id: uuid.UUID) -> BuildingRequest | None:
    return db.scalar(
        sa.select(BuildingRequest)
        .where(
            BuildingRequest.id == report_id,
            BuildingRequest.building_id == building.id,
            BuildingRequest.kind == RequestKind.OCCUPIED,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def answer(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    given: Answer,
    now: datetime,
) -> ReportView:
    """ "מפנה תוך 5 דקות" or "זה לא אני". Answering twice keeps the first answer."""
    report = _locked(db, building, report_id)
    spot = db.get(Spot, report.spot_id) if report and report.spot_id else None
    role = _role(db, report, spot, user_id) if report and spot else None
    if role is None or role == ReportRole.OWNER:
        raise ApiError(404, "REPORT_NOT_FOUND")
    if report.status != RequestStatus.OPEN:
        raise ApiError(409, "REPORT_CLOSED")
    if _answer_of(report, user_id) is None:
        is_booker = role == ReportRole.BOOKER
        _add_answer(report, user_id, given, is_booker, now)
        requester = requester_of(report)
        name = _first_names(db, {user_id}).get(user_id, SOMEONE)
        content = {"spot": spot.number, "report": str(report.id), "name": name}
        if given == Answer.COMING and requester is not None:
            notify(db, requester, "occupied_coming", content, building_id=building.id, now=now)
        if given == Answer.NOT_ME and is_booker and not _broadcast_done(report):
            if requester is not None:
                notify(db, requester, "occupied_not_me", content, building_id=building.id, now=now)
            _broadcast(db, report, spot, "not_me", {user_id} | ({requester} - {None}), now)
    db.commit()
    result = _view(db, report, spot, role)
    result.my_answer = _answer_of(report, user_id)
    return result


def resolve(
    db: Session, building: Building, user_id: uuid.UUID, report_id: uuid.UUID, now: datetime
) -> ReportView:
    """ "נפתר": the spot is free. A booking that should have ended is closed with it."""
    report = _locked(db, building, report_id)
    spot = db.get(Spot, report.spot_id) if report and report.spot_id else None
    if spot is None or _role(db, report, spot, user_id) != ReportRole.OWNER:
        raise ApiError(404, "REPORT_NOT_FOUND")
    if report.status == RequestStatus.OPEN:
        report.status = RequestStatus.RESOLVED
        _event(report, "resolved", now)
        booking = _booking(db, report)
        # A booking that ended: the car was the booker's, and it is gone now.
        ended = booking is not None and Interval.of(booking.period).end <= now
        if ended and booking.status in _IN_SPOT:
            booking.status = BookingStatus.COMPLETED
            booking.vacated_by = BookingActor.OWNER
            booking.vacated_at = now
    elif report.status != RequestStatus.RESOLVED:
        raise ApiError(409, "REPORT_CLOSED")
    db.commit()
    return _view(db, report, spot, ReportRole.OWNER)


def expire_reports(db: Session, now: datetime) -> int:
    """In the tick: open reports older than ``REPORT_OPEN_FOR`` close by themselves."""
    reports = db.scalars(
        sa.select(BuildingRequest).where(
            BuildingRequest.kind == RequestKind.OCCUPIED,
            BuildingRequest.status == RequestStatus.OPEN,
            BuildingRequest.created_at <= now - REPORT_OPEN_FOR,
        )
    ).all()
    for item in reports:
        item.status = RequestStatus.EXPIRED
        _event(item, "expired", now)
    db.commit()
    return len(reports)
