# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Asking to join a building with no account (open issue 13, design 7.3 items 1-2).

No login. Wrong building codes count per address, and the code email counts like every
auth email, per email and per address, behind the same time floor. Someone with an
account asks from inside the app instead (``/api/join``).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from app.api.auth import Email, OneTimeCode, address_key, count_auth_email
from app.api.join import BuildingPreviewOut, JoinCode, JoinCodeIn
from app.auth.access import DbSession
from app.errors import ApiError, error_responses
from app.mail.sender import Mailer, get_mailer
from app.privacy import agreed_version
from app.services import attempts, join_requests, members, notifications
from app.services.accounts import clean_email
from app.services.members import MAX_SPOTS_PER_REQUEST, Contact
from app.services.spots import building_spots, spot_numbers
from app.timeslots import Now

router = APIRouter(prefix="/join-requests", tags=["join"])


class CodeIn(BaseModel):
    email: Email


class JoinRequestIn(Contact):
    email: Email
    code: OneTimeCode = Field(description="The 6 digits from the email")
    join_code: str = JoinCode
    # Spot numbers from the list, or empty for "I have no parking spot".
    spots: list[str] = Field(default_factory=list, max_length=MAX_SPOTS_PER_REQUEST)
    # The policy version shown, if known; the server records its own (open issue 29).
    privacy_version: int | None = Field(default=None, ge=1, le=1000)
    adult: bool


class JoinRequestOut(BaseModel):
    building_name: str


def _email(raw: str) -> str:
    email = clean_email(raw)
    if email is None:
        raise ApiError(422, "INVALID_EMAIL")
    return email


@router.post("/check", response_model=BuildingPreviewOut, responses=error_responses(400, 429))
def check_join_code(
    body: JoinCodeIn, request: Request, db: DbSession, now: Now
) -> BuildingPreviewOut:
    """The building's name and spot numbers, for the "choose your spot" list."""
    hits = [(attempts.JOIN_ADDRESS, address_key(request))]
    with attempts.counted(db, hits, now, "INVALID_JOIN_CODE"):
        building = members.find_building(db, body.join_code)
    active = [spot for spot in building_spots(db, building.id) if spot.is_active]
    out = BuildingPreviewOut(building_name=building.name, spots=spot_numbers(active))
    db.commit()
    return out


@router.post("/code", status_code=202, response_class=Response, responses=error_responses(422, 429))
def send_code(
    body: CodeIn,
    request: Request,
    db: DbSession,
    mailer: Annotated[Mailer, Depends(get_mailer)],
    now: Now,
) -> Response:
    """Email the code. An email with an account gets a link to log in instead. The answer
    is the same either way."""
    email = _email(body.email)
    count_auth_email(db, request, email, now)
    join_requests.send_code(db, mailer, email, now)
    return Response(status_code=202)


@router.post(
    "",
    status_code=201,
    response_model=JoinRequestOut,
    responses=error_responses(400, 409, 422, 429),
)
def submit(body: JoinRequestIn, request: Request, db: DbSession, now: Now) -> JoinRequestOut:
    """Send the request, with the code from the email. Sending again to the same building
    replaces the request. 400 INVALID_LINK: a wrong or old code. 409 ACCOUNT_EXISTS: the
    email has an account, so the person asks from inside the app."""
    _, building = join_requests.submit(
        db,
        email=_email(body.email),
        code=body.code,
        join_code=body.join_code,
        numbers=body.spots,
        contact=body,
        consent=join_requests.Consent(agreed_version(body.privacy_version), body.adult),
        address=address_key(request),
        now=now,
    )
    db.commit()
    notifications.send_pending(db, now)
    return JoinRequestOut(building_name=building.name)
