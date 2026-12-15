# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Changing an account's email address (decision 30): from the settings, with a building
admin's one-time link, and the admin's route that makes the link.

The rules are in app/services/email_change.py.
"""

import logging
import uuid
from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from app.api.auth import address_key
from app.auth import cookies
from app.auth.access import BuildingAdmin, ConsentedCaller, DbSession, require_fresh_mfa
from app.auth.gotrue import AuthServiceError, AuthServiceUnavailable, GoTrueClient, get_gotrue
from app.errors import ApiError, error_responses
from app.mail.sender import Mailer, get_mailer
from app.models import Profile, Role
from app.models.enums import MemberStatus
from app.services import attempts, email_change, notifications
from app.services.accounts import MAX_EMAIL_LENGTH
from app.timeslots import Now

log = logging.getLogger(__name__)

router = APIRouter(tags=["email change"])

Email = Annotated[str, Field(max_length=MAX_EMAIL_LENGTH)]
Code = Annotated[str, Field(min_length=6, max_length=10, pattern=r"^\d+$")]
Token = Annotated[str, Field(min_length=20, max_length=100)]
GoTrue = Annotated[GoTrueClient, Depends(get_gotrue)]
MailerDep = Annotated[Mailer, Depends(get_mailer)]


class NewEmailIn(BaseModel):
    email: Email


class ChangeIn(BaseModel):
    email: Email
    old_code: Code = Field(description="The code sent to the current address")
    new_code: Code = Field(description="The code sent to the new address")


class LinkIn(BaseModel):
    token: Token


class LinkEmailIn(LinkIn):
    email: Email


class LinkChangeIn(LinkEmailIn):
    code: Code = Field(description="The code sent to the new address")


class EmailLinkOut(BaseModel):
    url: str
    expires_at: datetime


def _count_mail(db: DbSession, request: Request, emails: list[str], now: datetime) -> None:
    """Every code email counts against its address's limits, and the caller's address."""
    hits: list[tuple[attempts.Limit, str]] = [(attempts.MAIL_ADDRESS, address_key(request))]
    for email in emails:
        key = attempts.email_key(email)
        hits += [(attempts.MAIL_EMAIL, key), (attempts.MAIL_EMAIL_DAY, key)]
    attempts.take(db, hits, now)


# --- from the settings -----------------------------------------------------------------


@router.post(
    "/me/email/codes",
    status_code=202,
    response_class=Response,
    responses=error_responses(401, 403, 409, 422, 429),
)
def send_codes(
    body: NewEmailIn,
    caller: ConsentedCaller,
    request: Request,
    db: DbSession,
    mailer: MailerDep,
    now: Now,
) -> Response:
    """Email a code to the current address and one to the new one. 409
    EMAIL_CHANGE_LOCKED within 7 days of a change. Whether the new address has an
    account is told only after its code."""
    profile = caller.profile
    email_change.check_unlocked(profile, now)
    email = email_change.new_address(body.email, profile)
    _count_mail(db, request, [profile.email, email], now)
    email_change.send_codes(db, mailer, profile, email, old=True, now=now)
    return Response(status_code=202)


@router.post(
    "/me/email",
    status_code=204,
    response_class=Response,
    responses=error_responses(400, 401, 403, 409, 422, 429, 503),
)
def change_email(
    body: ChangeIn,
    caller: ConsentedCaller,
    request: Request,
    db: DbSession,
    gotrue: GoTrue,
    mailer: MailerDep,
    now: Now,
) -> Response:
    """Change my email address with both codes; an admin also needs a two-factor code
    from the last 5 minutes (403 MFA_FRESH_REQUIRED). Every session ends, this one too,
    and both addresses get an email. 400 INVALID_LINK for a wrong code, 409 EMAIL_TAKEN."""
    profile = caller.profile
    email_change.check_unlocked(profile, now)
    email = email_change.new_address(body.email, profile)
    if caller.is_admin:
        require_fresh_mfa(caller.principal)
    email_change.check_codes(
        db, profile, email, old_code=body.old_code, new_code=body.new_code, hits=[], now=now
    )
    changed = email_change.apply(db, gotrue, profile, email, now=now)
    try:  # the refresh tokens too; the access tokens are refused by the time already
        gotrue.logout(caller.principal.access_token, "global")
    except (AuthServiceError, AuthServiceUnavailable) as error:
        log.info("email change: logout answered %s", type(error).__name__)
    email_change.tell_both(db, mailer, changed, now)
    response = Response(status_code=204)
    if cookies.wants_cookies(request):
        cookies.clear_session(response)
    return response


# --- with a building admin's link ------------------------------------------------------

LINK_ERRORS = error_responses(400, 422, 429)


@router.post("/email-change/check", status_code=204, response_class=Response, responses=LINK_ERRORS)
def check_link(body: LinkIn, request: Request, db: DbSession, now: Now) -> Response:
    """Whether the link still works, before the page asks for anything. 400
    INVALID_LINK if it was used, replaced or is over 24 hours old."""
    email_change.profile_for_link(db, body.token, address_key(request), now)
    db.commit()
    return Response(status_code=204)


@router.post("/email-change/code", status_code=202, response_class=Response, responses=LINK_ERRORS)
def send_link_code(
    body: LinkEmailIn, request: Request, db: DbSession, mailer: MailerDep, now: Now
) -> Response:
    """Email a code to the new address. Works within 7 days of a change too."""
    profile = email_change.profile_for_link(db, body.token, address_key(request), now)
    email = email_change.new_address(body.email)
    _count_mail(db, request, [email], now)
    email_change.send_codes(db, mailer, profile, email, old=False, now=now)
    return Response(status_code=202)


@router.post(
    "/email-change",
    status_code=204,
    response_class=Response,
    responses=error_responses(400, 409, 422, 429, 503),
)
def change_by_link(
    body: LinkChangeIn,
    request: Request,
    db: DbSession,
    gotrue: GoTrue,
    mailer: MailerDep,
    now: Now,
) -> Response:
    """Change the address with the link and the new address's code. The link is used
    up; every session of the account ends, and both addresses get an email."""
    address = address_key(request)
    profile = email_change.profile_for_link(db, body.token, address, now)
    email = email_change.new_address(body.email)
    email_change.check_codes(
        db,
        profile,
        email,
        old_code=None,
        new_code=body.code,
        hits=[(attempts.EMAIL_LINK_ADDRESS, address)],
        now=now,
    )
    changed = email_change.apply(db, gotrue, profile, email, token=body.token, now=now)
    email_change.tell_both(db, mailer, changed, now)
    return Response(status_code=204)


# --- "not me", from the old address's notice (decision 31) -----------------------------


@router.post(
    "/email-change/not-me", status_code=204, response_class=Response, responses=LINK_ERRORS
)
def not_me(body: LinkIn, request: Request, db: DbSession, now: Now) -> Response:
    """Block the account: the change wasn't its holder's. Its sessions end, no one can log
    in, and nothing more is sent to it until a building admin's one-time link opens it.
    The building admins and the system admin are told. 400 INVALID_LINK if the link was
    used, a later change replaced it, or the change was over 7 days ago."""
    email_change.block(db, body.token, address_key(request), now)
    notifications.send_pending(db, now)
    return Response(status_code=204)


# --- the building admin ----------------------------------------------------------------


@router.post(
    "/admin/email-link/{user_id}",
    response_model=EmailLinkOut,
    responses=error_responses(401, 403, 404),
)
def make_link(user_id: uuid.UUID, admin: BuildingAdmin, db: DbSession, now: Now) -> EmailLinkOut:
    """A one-time link for a resident who lost access to their email address, to pass to
    them in person or by WhatsApp. It works for 24 hours, and a new one cancels it. Needs
    a two-factor code from the last 5 minutes. 403 EMAIL_LINK_NOT_ALLOWED for an admin's
    account: only the system admin makes that one."""
    role = db.scalar(
        sa.select(Role).where(
            Role.building_id == admin.building.id,
            Role.user_id == user_id,
            Role.status != MemberStatus.LEFT,
        )
    )
    profile = db.get(Profile, user_id) if role is not None else None
    if profile is None:
        raise ApiError(404, "MEMBER_NOT_FOUND")
    if email_change.is_admin(db, profile):
        raise ApiError(403, "EMAIL_LINK_NOT_ALLOWED")
    require_fresh_mfa(admin.caller.principal)
    db.refresh(profile, with_for_update=True)
    url, expires_at = email_change.make_link(
        db, profile, building_id=admin.building.id, actor_id=admin.user_id, now=now
    )
    db.commit()
    return EmailLinkOut(url=url, expires_at=expires_at)
