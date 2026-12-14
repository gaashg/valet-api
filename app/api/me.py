# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

import uuid
from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import privacy
from app.auth import cookies
from app.auth.access import ConsentedCaller, CurrentCaller, DbSession, require_mfa_if_admin
from app.auth.gotrue import GoTrueClient, get_gotrue
from app.auth.tokens import MFA_SECONDS
from app.errors import error_responses
from app.models import Building, Role
from app.models.enums import MemberRole, MemberStatus, Theme
from app.services import (
    attempts,
    deletion,
    email_change,
    notifications,
    personal_data,
    security_events,
)
from app.services.members import FullName, Phone, member_spots
from app.services.personal_data import DataExport
from app.services.spots import building_spots, spot_numbers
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
    # aal2, but the last code is over 2 hours old: admin routes answer 403 MFA_STALE until
    # the app checks a new one (open issue 21).
    mfa_stale: bool
    memberships: list[MembershipOut]
    theme: Theme
    # The privacy policy version agreed to, None if never, and the current one: while
    # the first is older, the web app asks again, and other routes answer 403
    # CONSENT_REQUIRED (design review DR-16, open issue 29). The age is asked only once.
    privacy_version: int | None
    privacy_current: int
    adult_confirmed: bool
    # Within 7 days of an email address change, when the person may change it again
    # (decision 30); None when they may now.
    email_change_locked_until: datetime | None


class ThemeIn(BaseModel):
    theme: Theme


class ConsentIn(BaseModel):
    """The "18 or older" box (required the first time), and the policy version shown,
    if known. The server records its own current version."""

    privacy_version: int | None = Field(default=None, ge=1, le=1000)
    adult: bool


class ProfileIn(BaseModel):
    """What to change; a field left out keeps its value."""

    full_name: FullName | None = None
    phone: Phone | None = None


def stored_theme(value: str | None) -> Theme:
    """The saved theme, or the default for a value this version doesn't know."""
    try:
        return Theme(value)
    except ValueError:
        return Theme.TOY


def membership_out(db: Session, role: Role, building: Building) -> MembershipOut:
    spots = member_spots(building_spots(db, building.id), role)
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
def me(caller: CurrentCaller, db: DbSession, now: Now) -> MeOut:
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
        mfa_stale=caller.principal.has_mfa and not caller.principal.mfa_within(MFA_SECONDS),
        memberships=memberships,
        theme=stored_theme(profile.theme),
        privacy_version=profile.privacy_version,
        privacy_current=privacy.PRIVACY_VERSION,
        adult_confirmed=profile.adult_confirmed_at is not None,
        email_change_locked_until=email_change.locked_until(profile, now),
    )


@router.put("/me/theme", status_code=204, responses=error_responses(401, 422))
def set_theme(body: ThemeIn, caller: ConsentedCaller, db: DbSession) -> None:
    """Save my design theme (design 11.3). Allowed in every status, once the privacy
    policy is agreed to. The web app also
    keeps it in a cookie, so its first page load already has the right theme."""
    caller.profile.theme = body.theme.value
    db.commit()


@router.put("/me/consent", status_code=204, responses=error_responses(401, 409, 422))
def consent(body: ConsentIn, caller: CurrentCaller, db: DbSession, now: Now) -> None:
    """Agree to the privacy policy (design review DR-16): signup step 3, and again after
    a material change. Allowed in every status. 422 ADULT_REQUIRED if the person never
    confirmed being 18 or older and doesn't now; 409 PRIVACY_CHANGED if the screen showed
    an older version."""
    version = privacy.agreed_version(body.privacy_version)
    personal_data.record_consent(caller.profile, version=version, adult=body.adult, now=now)
    db.commit()


@router.patch("/me", status_code=204, responses=error_responses(401, 422))
def update_me(body: ProfileIn, caller: ConsentedCaller, db: DbSession, now: Now) -> None:
    """Change my name or phone (design review DR-12). Allowed in every status, once the
    privacy policy is agreed to. A name change tells the admins of each building where I'm
    active."""
    personal_data.update_profile(
        db, caller.profile, full_name=body.full_name, phone=body.phone, now=now
    )
    db.commit()
    notifications.send_pending(db, now)


@router.get("/me/export", response_model=DataExport, responses=error_responses(401, 403, 429))
def export_me(caller: CurrentCaller, db: DbSession, now: Now) -> DataExport:
    """Download my data (design review DR-12, design 6.6): what the system keeps about me,
    as JSON. Three a day. Each one is a security event, and I'm told on my channels, so
    someone who didn't ask for it notices."""
    require_mfa_if_admin(caller)
    attempts.take(db, [(attempts.EXPORT_USER, attempts.user_key(caller.user_id))], now)
    data = personal_data.export(db, caller.profile, now)
    security_events.record(db, security_events.DATA_EXPORT, now, user_id=caller.user_id)
    notifications.notify(db, caller.user_id, "data_exported", {}, building_id=None, now=now)
    db.commit()
    notifications.send_pending(db, now)
    return data


@router.delete("/me", status_code=204, responses=error_responses(401, 403, 409, 503))
def delete_me(
    caller: CurrentCaller,
    request: Request,
    response: Response,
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
    if cookies.wants_cookies(request):
        cookies.clear_session(response)
