# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Search for free spots (design 7.6, 9.1, 9.2).

Answers with spot number, floor, entrance and free hours only: never who owns a spot.
Each user has a search limit (design review DR-1). The home screen needs only the
count, from ``/search/count``, which has its own limit.
"""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import AwareDatetime, BaseModel

from app.auth.access import ActiveMember, DbSession
from app.errors import error_responses
from app.services import attempts
from app.services import availability as service
from app.timeslots import Now

router = APIRouter(prefix="/search", tags=["search"])


class FreeOut(BaseModel):
    start: datetime
    end: datetime


class SearchSpotOut(BaseModel):
    spot_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    full: bool  # free for the whole period
    free_minutes: int  # for the coverage bar
    free: list[FreeOut]


class SearchOut(BaseModel):
    start: datetime  # the period searched, rounded to 10 minutes
    end: datetime
    quantity: int
    full_count: int  # how many spots are free for the whole period
    spots: list[SearchSpotOut]  # full first, then partly free by free time


class CountOut(BaseModel):
    full_count: int  # how many spots are free for the whole period


@router.get("", response_model=SearchOut, responses=error_responses(401, 403, 422, 429))
def search(
    member: ActiveMember,
    db: DbSession,
    now: Now,
    start: Annotated[AwareDatetime, Query()],
    end: Annotated[AwareDatetime, Query()],
    quantity: Annotated[int, Query(ge=1, le=service.MAX_SEARCH_QUANTITY)] = 1,
) -> SearchOut:
    """Free time = availability minus bookings, per spot. The caller's own spots are left out."""
    key = attempts.user_key(member.user_id)
    attempts.take(db, [(attempts.SEARCH_USER, key), (attempts.SEARCH_USER_DAY, key)], now)
    period, hits = service.search(db, member.building, member.user_id, start, end, now)
    return SearchOut(
        start=period.start,
        end=period.end,
        quantity=quantity,
        full_count=sum(1 for h in hits if h.full),
        spots=[
            SearchSpotOut(
                spot_id=h.spot.id,
                number=h.spot.number,
                floor=h.spot.floor,
                entrance=h.spot.entrance,
                full=h.full,
                free_minutes=h.free_minutes,
                free=[FreeOut(start=i.start, end=i.end) for i in h.free],
            )
            for h in hits
        ],
    )


@router.get("/count", response_model=CountOut, responses=error_responses(401, 403, 422, 429))
def count(
    member: ActiveMember,
    db: DbSession,
    now: Now,
    start: Annotated[AwareDatetime, Query()],
    end: Annotated[AwareDatetime, Query()],
) -> CountOut:
    """Only how many spots are free for the whole period: "פנויות עכשיו" on the home
    screen. It has its own limit and doesn't count toward the search limit (DR-1)."""
    attempts.take(db, [(attempts.COUNT_USER, attempts.user_key(member.user_id))], now)
    _, hits = service.search(db, member.building, member.user_id, start, end, now)
    return CountOut(full_count=sum(1 for h in hits if h.full))
