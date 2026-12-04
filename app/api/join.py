# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Joining a building: with the building code (pending), or with an invite (active)."""

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from app.api.me import MembershipOut, membership_out
from app.auth.access import CurrentCaller, DbSession
from app.errors import ApiError, error_responses
from app.models import Building
from app.services import members, notifications
from app.services.members import MAX_SPOTS_PER_REQUEST, Contact
from app.services.spots import building_spots, spot_numbers
from app.timeslots import Now

router = APIRouter(tags=["join"])

JoinCode = Field(min_length=1, max_length=32)
InviteToken = Field(min_length=16, max_length=64)


class BuildingPreviewOut(BaseModel):
    building_name: str
    spots: list[str]


class JoinCodeIn(BaseModel):
    join_code: str = JoinCode


class JoinIn(Contact):
    join_code: str = JoinCode
    # Spot numbers from the list, or empty for "I have no parking spot".
    spots: list[str] = Field(default_factory=list, max_length=MAX_SPOTS_PER_REQUEST)


class InviteTokenIn(BaseModel):
    token: str = InviteToken


class AcceptInviteIn(Contact):
    token: str = InviteToken


@router.post("/join/check", response_model=BuildingPreviewOut, responses=error_responses(400, 401))
def check_join_code(body: JoinCodeIn, caller: CurrentCaller, db: DbSession) -> BuildingPreviewOut:
    """The building's name and spot numbers, for the "choose your spot" list."""
    building = members.find_building(db, body.join_code)
    active = [spot for spot in building_spots(db, building.id) if spot.is_active]
    return BuildingPreviewOut(building_name=building.name, spots=spot_numbers(active))


@router.post(
    "/join",
    status_code=201,
    response_model=MembershipOut,
    responses=error_responses(400, 401, 409),
)
def join_building(body: JoinIn, caller: CurrentCaller, db: DbSession, now: Now) -> MembershipOut:
    """Join with the building code. The membership waits for the admin's approval."""
    role, building = members.join(db, caller.profile, body.join_code, body.spots, body)
    try:
        db.commit()
    except IntegrityError:  # the same user joined twice at once
        db.rollback()
        db.info.pop(notifications.OUTBOX, None)
        raise ApiError(409, "ALREADY_MEMBER") from None
    notifications.send_pending(db, now)
    return membership_out(db, role, building)


@router.post("/invites/check", response_model=BuildingPreviewOut, responses=error_responses(400))
def check_invite(body: InviteTokenIn, db: DbSession) -> BuildingPreviewOut:
    """Before signup: which building and spots the invite is for. Needs no login."""
    invite = members.find_open_invite(db, body.token)
    building = db.get_one(Building, invite.building_id)
    spots = members.invite_spots(building_spots(db, building.id), invite)
    return BuildingPreviewOut(building_name=building.name, spots=spot_numbers(spots))


@router.post(
    "/invites/accept",
    response_model=MembershipOut,
    responses=error_responses(400, 401, 403, 409),
)
def accept_invite(
    body: AcceptInviteIn, caller: CurrentCaller, db: DbSession, now: Now
) -> MembershipOut:
    """Join through an invite: active at once, with the invite's spots. With a "replace"
    invite, the spots' previous residents leave, and the people affected are told."""
    role, building = members.accept_invite(db, caller.profile, body.token, body, now)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError(409, "ALREADY_MEMBER") from None
    out = membership_out(db, role, building)
    notifications.send_pending(db, now)
    return out
