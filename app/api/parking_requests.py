# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Parking requests (module 8, design 7.9, 8.5; screens 12 and 24).

A resident asks the building for spots that search did not find. Owners whose spot is
free answer "החנייה שלי פנויה", which books it for the requester at once.
"""

import uuid
from datetime import datetime

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from app.api.idempotency import ClientKey
from app.auth.access import ActiveMember, DbSession
from app.errors import error_responses
from app.models import Spot
from app.models.enums import RequestStatus
from app.services import notifications
from app.services import parking_requests as service
from app.services.parking_requests import RequestRole
from app.timeslots import Interval, Now

router = APIRouter(prefix="/requests", tags=["requests"])


class RequestIn(BaseModel):
    start: AwareDatetime
    end: AwareDatetime
    quantity: int = Field(ge=1, le=service.MAX_QUANTITY)
    note: str | None = Field(default=None, max_length=service.NOTE_LENGTH)
    for_guests: bool = False

    @model_validator(mode="after")
    def _ordered(self) -> "RequestIn":
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class OfferIn(BaseModel):
    spot_id: uuid.UUID | None = None  # needed only by someone with two free spots


class BookPublishedIn(BaseModel):
    spot_ids: list[uuid.UUID] = Field(min_length=1, max_length=service.MAX_QUANTITY)


class RequestSpotOut(BaseModel):
    spot_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None


class FoundSpotOut(RequestSpotOut):
    booking_id: uuid.UUID


class RequestOut(BaseModel):
    id: uuid.UUID
    status: RequestStatus  # open, filled, partial, expired or cancelled
    role: RequestRole
    name: str  # the requester's first name
    quantity: int
    start: datetime
    end: datetime
    note: str | None
    for_guests: bool
    created_at: datetime
    found: int  # spots booked through the request so far
    # The requester only:
    bookings: list[FoundSpotOut]  # the spots found
    sent_to: int  # how many residents were asked
    published: list[RequestSpotOut]  # published since, free for the whole time: book now
    # A recipient only:
    my_spots: list[RequestSpotOut]  # the caller's spots that could be given
    offered: bool  # the caller gave a spot already
    can_offer: bool


class RequestsOut(BaseModel):
    mine: list[RequestOut]  # the caller's open requests
    incoming: list[RequestOut]  # open requests the caller can answer, nearest first
    muted_today: bool  # "לא לקבל בקשות היום"


def _spot(spot: Spot) -> RequestSpotOut:
    return RequestSpotOut(
        spot_id=spot.id, number=spot.number, floor=spot.floor, entrance=spot.entrance
    )


def _out(item: service.RequestView) -> RequestOut:
    request = item.request
    period = Interval.of(request.period)
    return RequestOut(
        id=request.id,
        status=request.status,
        role=item.role,
        name=item.name or "",
        quantity=request.quantity or 0,
        start=period.start,
        end=period.end,
        note=request.note,
        for_guests=request.for_guests,
        created_at=request.created_at,
        found=item.found_count,
        bookings=[
            FoundSpotOut(**_spot(spot).model_dump(), booking_id=booking.id)
            for booking, spot in item.found
        ],
        sent_to=item.sent_to,
        published=[_spot(spot) for spot in item.published],
        my_spots=[_spot(spot) for spot in item.my_spots],
        offered=item.offered,
        can_offer=item.can_offer,
    )


@router.post("", response_model=RequestOut, responses=error_responses(401, 403, 409, 422, 429))
def create(
    body: RequestIn, member: ActiveMember, db: DbSession, now: Now, key: ClientKey
) -> RequestOut:
    """Ask the building. Refused while published spots can fill it (``SPOTS_AVAILABLE``):
    book those first, and ask only for the rest. A repeat with the same
    ``Idempotency-Key`` answers with the first request."""
    form = service.RequestForm(
        start=body.start,
        end=body.end,
        quantity=body.quantity,
        note=body.note,
        for_guests=body.for_guests,
        client_key=key,
    )
    item = service.create(db, member.building, member.user_id, form, now)
    notifications.send_pending(db, now)
    return _out(item)


@router.get("", response_model=RequestsOut, responses=error_responses(401, 403))
def overview(member: ActiveMember, db: DbSession, now: Now) -> RequestsOut:
    """For home's request card and screen 24."""
    result = service.overview(db, member.building, member.caller.profile, now)
    return RequestsOut(
        mine=[_out(item) for item in result.mine],
        incoming=[_out(item) for item in result.incoming],
        muted_today=result.muted_today,
    )


@router.get("/{request_id}", response_model=RequestOut, responses=error_responses(401, 403, 404))
def get_request(request_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now) -> RequestOut:
    return _out(service.view(db, member.building, member.user_id, request_id, now))


@router.post(
    "/{request_id}/offer",
    response_model=RequestOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def offer(
    request_id: uuid.UUID,
    body: OfferIn,
    member: ActiveMember,
    db: DbSession,
    now: Now,
    key: ClientKey,
) -> RequestOut:
    """ "החנייה שלי פנויה": publish the time on the caller's spot and book it for the
    requester, in one step. ``REQUEST_CLOSED`` once it is filled ("כבר הסתדר"). A repeat
    with the same ``Idempotency-Key`` answers as the first one did, with no new booking."""
    item = service.offer(
        db, member.building, member.user_id, request_id, body.spot_id, now, client_key=key
    )
    notifications.send_pending(db, now)
    return _out(item)


@router.post(
    "/{request_id}/book",
    response_model=RequestOut,
    responses=error_responses(401, 403, 404, 409, 422, 429),
)
def book_published(
    request_id: uuid.UUID,
    body: BookPublishedIn,
    member: ActiveMember,
    db: DbSession,
    now: Now,
    key: ClientKey,
) -> RequestOut:
    """The requester books spots published after the request went out ("נמצאה חנייה").
    A repeat with the same ``Idempotency-Key`` answers with no new booking."""
    item = service.book_published(
        db, member.building, member.user_id, request_id, body.spot_ids, now, client_key=key
    )
    notifications.send_pending(db, now)
    return _out(item)


@router.post(
    "/{request_id}/cancel", response_model=RequestOut, responses=error_responses(401, 403, 404, 409)
)
def cancel(request_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now) -> RequestOut:
    """By the requester. The spots found so far stay booked."""
    return _out(service.cancel(db, member.building, member.user_id, request_id, now))
