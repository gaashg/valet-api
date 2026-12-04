# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

""" "My spot is taken" (module 7, design 7.8, 8.4, screen 12.5.3).

A resident of the spot reports and follows the report. The booker, or in the broadcast
any active resident, answers. Recipients never see who reported.
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.auth.access import ActiveMember, DbSession
from app.errors import error_responses
from app.models.enums import RequestStatus
from app.services import notifications
from app.services import occupied as service
from app.services.occupied import Answer, ReportRole
from app.timeslots import Now

router = APIRouter(prefix="/occupied", tags=["occupied"])


class TimelineItemOut(BaseModel):
    at: datetime
    type: Literal["reported", "sent_booker", "answer", "broadcast", "resolved", "expired"]
    name: str | None = None  # the first name of whoever was told or answered
    end: datetime | None = None  # sent_booker: when the booking ends or ended
    answer: Answer | None = None
    reason: Literal["no_booking", "not_me"] | None = None  # broadcast: why
    count: int | None = None  # broadcast: how many residents were told


class ReportOut(BaseModel):
    id: uuid.UUID
    spot_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    status: RequestStatus  # open, resolved or expired
    reported_at: datetime
    role: ReportRole  # owner: the spot's resident; booker or resident: asked to move
    timeline: list[TimelineItemOut]  # for the owner only; empty for others
    my_answer: Answer | None
    can_answer: bool


class ReportsOut(BaseModel):
    reports: list[ReportOut]  # open: the caller's, and those that wait for the caller


class ReportIn(BaseModel):
    spot_id: uuid.UUID


class AnswerIn(BaseModel):
    answer: Answer


def _out(item: service.ReportView) -> ReportOut:
    return ReportOut(
        id=item.report.id,
        spot_id=item.spot.id,
        number=item.spot.number,
        floor=item.spot.floor,
        entrance=item.spot.entrance,
        status=item.report.status,
        reported_at=item.report.created_at,
        role=item.role,
        timeline=[TimelineItemOut(**vars(t)) for t in item.timeline],
        my_answer=item.my_answer,
        can_answer=item.can_answer,
    )


@router.post("", response_model=ReportOut, responses=error_responses(401, 403, 404, 429))
def report(body: ReportIn, member: ActiveMember, db: DbSession, now: Now) -> ReportOut:
    """Report the caller's spot taken. If it is already reported, the open report."""
    item = service.report(db, member.building, member.user_id, body.spot_id, now)
    notifications.send_pending(db, now)
    return _out(item)


@router.get("", response_model=ReportsOut, responses=error_responses(401, 403))
def open_reports(member: ActiveMember, db: DbSession) -> ReportsOut:
    """For home."""
    items = service.open_reports(db, member.building, member.user_id)
    return ReportsOut(reports=[_out(item) for item in items])


@router.get("/{report_id}", response_model=ReportOut, responses=error_responses(401, 403, 404))
def get_report(report_id: uuid.UUID, member: ActiveMember, db: DbSession) -> ReportOut:
    return _out(service.view(db, member.building, member.user_id, report_id))


@router.post(
    "/{report_id}/answer",
    response_model=ReportOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def answer(
    report_id: uuid.UUID, body: AnswerIn, member: ActiveMember, db: DbSession, now: Now
) -> ReportOut:
    """ "מפנה תוך 5 דקות" or "זה לא אני", by the booker or a resident who was asked."""
    item = service.answer(db, member.building, member.user_id, report_id, body.answer, now)
    notifications.send_pending(db, now)
    return _out(item)


@router.post(
    "/{report_id}/resolve", response_model=ReportOut, responses=error_responses(401, 403, 404, 409)
)
def resolve(report_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now) -> ReportOut:
    """ "נפתר", by a resident of the spot."""
    return _out(service.resolve(db, member.building, member.user_id, report_id, now))
