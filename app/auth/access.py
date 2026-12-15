# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The permission layer that every route goes through (design 3.1, 6.3).

Each route declares the weakest dependency it can work with:

- ``get_principal``: a valid Supabase access token. For auth routes only.
- ``get_caller``: a token and a profile. Only for what a person may do before agreeing
  to the current privacy policy: read ``/api/me``, agree, export, delete, change password.
- ``get_consented_caller``: a caller who agreed to the current privacy policy (open issue
  29). The caller's own settings and notifications, and joining a building.
- ``get_membership``: the caller's membership in one building, in any status but "left".
- ``require_active_member``: an active member. Everything a resident does.
- ``require_building_admin``: an active building admin who passed two-factor login.
- ``require_system_admin``: the system admin, who passed two-factor login.

Session lifetimes (open issue 21): any session ends 30 days after login (401
SESSION_EXPIRED); an admin route needs a two-factor code from the last 2 hours (403
MFA_STALE); and ``require_fresh_mfa`` asks for one from the last 5 minutes (403
MFA_FRESH_REQUIRED), for a message to the whole building, appointing an admin and
removing a resident.

Status and role are read from the database on every request, so a suspended or departed
resident is cut off at once, even while their access token is still valid.
"""

import uuid
from dataclasses import dataclass
from typing import Annotated

import sqlalchemy as sa
from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app import privacy
from app.auth import cookies
from app.auth.tokens import (
    FRESH_MFA_SECONDS,
    MFA_SECONDS,
    InvalidToken,
    KeysUnavailable,
    Principal,
    TokenVerifier,
)
from app.auth.tokens import get_token_verifier as get_token_verifier
from app.db.session import get_session
from app.errors import ApiError, session_expired, unauthenticated
from app.models import Building, Profile, Role, SystemSetting
from app.models.enums import MemberRole, MemberStatus

_bearer = HTTPBearer(auto_error=False, description="Supabase access token")

DbSession = Annotated[Session, Depends(get_session)]


def get_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
) -> Principal:
    # The header first: a client that sends one means it (API docs, scripts, tests).
    token = (
        credentials.credentials if credentials else cookies.cookie(request, cookies.ACCESS_COOKIE)
    )
    if token is None:
        raise unauthenticated()
    try:
        principal = verifier.verify(token)
    except InvalidToken:
        raise unauthenticated() from None
    except KeysUnavailable:
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    request.state.user_id = principal.user_id  # for security events (app/api/watch.py)
    if principal.session_expired():
        # 30 days after login, refreshed or not (DR-15). /api/auth/refresh refuses it too,
        # so the app logs out.
        raise session_expired()
    return principal


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


def get_principal_or_none(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
) -> Principal | None:
    """For logging out: a session that is gone or expired still clears its cookies."""
    try:
        return get_principal(request, credentials, verifier)
    except ApiError as error:
        if error.status_code == 401:
            return None
        raise


OptionalPrincipal = Annotated[Principal | None, Depends(get_principal_or_none)]


@dataclass(frozen=True)
class Caller:
    principal: Principal
    profile: Profile
    # A building admin anywhere, or the system admin: two-factor is required (design 6.2).
    is_admin: bool = False

    @property
    def user_id(self) -> uuid.UUID:
        return self.profile.user_id

    @property
    def needs_mfa(self) -> bool:
        """An admin whose session passed only one step (open issue 16)."""
        return self.is_admin and not self.principal.has_mfa


# The kill switch's time in system_settings, in Unix seconds (DR-8, app/cli.py).
ALL_SESSIONS_ENDED_KEY = "sessions_ended_at"
_all_ended = (
    sa.select(SystemSetting.value)
    .where(SystemSetting.key == ALL_SESSIONS_ENDED_KEY)
    .scalar_subquery()
)
_is_building_admin = (
    sa.exists()
    .where(
        Role.user_id == Profile.user_id,
        Role.role == MemberRole.BUILDING_ADMIN,
        Role.status != MemberStatus.LEFT,
    )
    .correlate(Profile)
)


def get_caller(principal: CurrentPrincipal, db: DbSession) -> Caller:
    row = db.execute(
        sa.select(Profile, _all_ended, _is_building_admin).where(
            Profile.user_id == principal.user_id
        )
    ).first()
    if row is None:  # the account was deleted, or signup never finished
        raise unauthenticated()
    profile, all_ended, is_building_admin = row
    if profile.blocked_at is not None:  # "not me" (decision 31); login refuses it first
        raise unauthenticated()
    ended = profile.sessions_ended_at
    if ended is not None and principal.logged_in_at < int(ended.timestamp()):
        # A session that began before the person logged out of every device (web CR-9),
        # or before the email address changed (decision 30). The token itself would still
        # check out until it expires; and after the address changes through an admin's
        # link there is no token to end the session in Supabase with, so a refreshed one
        # is refused too: by its login time, which a refresh keeps. Login times are whole
        # seconds, so a login in the end's own second is let in: the one right after the
        # change must work, and whoever logged in just before it knows the password.
        raise unauthenticated()
    if all_ended is not None and principal.logged_in_at <= all_ended:
        # A session that began before the kill switch, even if its refresh token
        # survived: the login time, not the token's (DR-8 item 6).
        raise unauthenticated()
    return Caller(principal, profile, is_admin=is_building_admin or profile.is_system_admin)


CurrentCaller = Annotated[Caller, Depends(get_caller)]


def require_mfa_if_admin(caller: Caller) -> None:
    """Design 6.2 requires two-factor login from admins, so their one-step session is
    refused on every route but /api/me, consent, deleting the account (which checks it
    itself), joining and the auth routes: a password alone mustn't book, publish or read
    contacts as an admin (open issue 16). The web app sends them to set up or enter a
    code."""
    if caller.needs_mfa:
        raise ApiError(403, "MFA_REQUIRED")


def get_consented_caller(caller: CurrentCaller) -> Caller:
    """Refuses a person who hasn't agreed to the current privacy policy (design review
    DR-16, open issue 29), so a new version binds before any more of their data is used.
    The web app sends them to /consent."""
    version = caller.profile.privacy_version
    if version is None or version < privacy.PRIVACY_VERSION:
        raise ApiError(403, "CONSENT_REQUIRED")
    require_mfa_if_admin(caller)
    return caller


ConsentedCaller = Annotated[Caller, Depends(get_consented_caller)]


@dataclass(frozen=True)
class Membership:
    caller: Caller
    role: Role
    building: Building

    @property
    def user_id(self) -> uuid.UUID:
        return self.caller.user_id

    @property
    def is_admin(self) -> bool:
        return self.role.role == MemberRole.BUILDING_ADMIN


def get_membership(
    request: Request,
    caller: ConsentedCaller,
    db: DbSession,
    x_building_id: Annotated[
        uuid.UUID | None, Header(description="Needed only with 2+ buildings")
    ] = None,
) -> Membership:
    query = (
        sa.select(Role, Building)
        .join(Building, Building.id == Role.building_id)
        .where(Role.user_id == caller.user_id, Role.status != MemberStatus.LEFT)
    )
    if x_building_id is not None:
        query = query.where(Role.building_id == x_building_id)
    rows = db.execute(query).all()
    if not rows:
        raise ApiError(403, "NO_BUILDING")
    if len(rows) > 1:
        raise ApiError(400, "BUILDING_REQUIRED")
    role, building = rows[0]
    request.state.building_id = building.id  # for security events (app/api/watch.py)
    return Membership(caller, role, building)


def require_active_member(
    membership: Annotated[Membership, Depends(get_membership)],
) -> Membership:
    if membership.role.status != MemberStatus.ACTIVE:
        raise ApiError(403, "NOT_ACTIVE_MEMBER")
    return membership


ActiveMember = Annotated[Membership, Depends(require_active_member)]


def require_recent_mfa(principal: Principal) -> None:
    """Admin routes: two-factor login, with a code from the last 2 hours (DR-15)."""
    if not principal.has_mfa:
        raise ApiError(403, "MFA_REQUIRED")
    if not principal.mfa_within(MFA_SECONDS):
        raise ApiError(403, "MFA_STALE")


def require_fresh_mfa(principal: Principal) -> None:
    """The most sensitive actions: a two-factor code from the last 5 minutes (DR-15).

    Called in the route, after the input is checked, so only the action itself asks for
    a code. The app asks for one, checks it (/api/auth/mfa/verify), and sends again.
    """
    if not principal.mfa_within(FRESH_MFA_SECONDS):
        raise ApiError(403, "MFA_FRESH_REQUIRED")


def require_building_admin(member: ActiveMember) -> Membership:
    if not member.is_admin:
        raise ApiError(403, "FORBIDDEN")
    require_recent_mfa(member.caller.principal)
    return member


BuildingAdmin = Annotated[Membership, Depends(require_building_admin)]


def require_system_admin(caller: ConsentedCaller) -> Caller:
    if not caller.profile.is_system_admin:
        raise ApiError(403, "FORBIDDEN")
    require_recent_mfa(caller.principal)
    return caller


SystemAdmin = Annotated[Caller, Depends(require_system_admin)]
