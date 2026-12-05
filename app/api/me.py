# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

import uuid
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth.access import CurrentCaller, DbSession
from app.auth.gotrue import GoTrueClient, get_gotrue
from app.errors import error_responses
from app.models import Building, Role
from app.models.enums import MemberRole, MemberStatus, Theme
from app.services import deletion, notifications
from app.services.spots import building_spots, spot_numbers, spots_held_by
from app.timeslots import Now

router = APIRouter(tags=["me"])


class BookingLimitsOut(BaseModel):
    """The building's booking limits (design 7.1), so the app's default windows fit them."""

    max_booking_minutes: int
    max_days_ahead: int
    max_future_bookings: int


class MembershipOut(BaseModel):
    building_id: uuid.UUID
    building_name: str
    role: MemberRole
    status: MemberStatus
    spots: list[str]
    limits: BookingLimitsOut


class MeOut(BaseModel):
    user_id: uuid.UUID
    full_name: str | None
    phone: str | None
    email: str
    is_system_admin: bool
    # "aal2" once the caller passed two-factor login in this session.
    aal: str
    memberships: list[MembershipOut]
    theme: Theme


class ThemeIn(BaseModel):
    theme: Theme


def stored_theme(value: str | None) -> Theme:
    """The saved theme, or the default for a value this version doesn't know."""
    try:
        return Theme(value)
    except ValueError:
        return Theme.TOY


def membership_out(db: Session, role: Role, building: Building) -> MembershipOut:
    spots = spots_held_by(building_spots(db, building.id), role.user_id)
    settings = building.building_settings()
    return MembershipOut(
        building_id=building.id,
        building_name=building.name,
        role=role.role,
        status=role.status,
        spots=spot_numbers(spots),
        limits=BookingLimitsOut(
            max_booking_minutes=settings.max_booking_minutes,
            max_days_ahead=settings.max_days_ahead,
            max_future_bookings=settings.max_future_bookings,
        ),
    )


@router.get("/me", response_model=MeOut, responses=error_responses(401))
def me(caller: CurrentCaller, db: DbSession) -> MeOut:
    """The caller's own profile and memberships. Allowed in every status, so the app can
    show the "waiting for approval" screen. A departed resident's membership is hidden."""
    rows = db.execute(
        sa.select(Role, Building)
        .join(Building, Building.id == Role.building_id)
        .where(Role.user_id == caller.user_id, Role.status != MemberStatus.LEFT)
        .order_by(Building.name)
    ).all()
    memberships = [membership_out(db, role, building) for role, building in rows]
    profile = caller.profile
    return MeOut(
        user_id=profile.user_id,
        full_name=profile.full_name,
        phone=profile.phone,
        email=profile.email,
        is_system_admin=profile.is_system_admin,
        aal=caller.principal.aal,
        memberships=memberships,
        theme=stored_theme(profile.theme),
    )


@router.put("/me/theme", status_code=204, responses=error_responses(401, 422))
def set_theme(body: ThemeIn, caller: CurrentCaller, db: DbSession) -> None:
    """Save my design theme (design 11.3). Allowed in every status. The web app also
    keeps it in a cookie, so its first page load already has the right theme."""
    caller.profile.theme = body.theme.value
    db.commit()


@router.delete("/me", status_code=204, responses=error_responses(401, 403, 409, 503))
def delete_me(
    caller: CurrentCaller,
    db: DbSession,
    gotrue: Annotated[GoTrueClient, Depends(get_gotrue)],
    now: Now,
) -> None:
    """Delete my account (design 6.6): leave every building, then delete the profile here
    and the user in Supabase Auth. Allowed in every status. Past bookings stay, unlinked."""
    deletion.delete_account(
        db, caller.user_id, has_mfa=caller.principal.has_mfa, gotrue=gotrue, now=now
    )
    notifications.send_pending(db, now)  # cancelled bookings tell the other side
