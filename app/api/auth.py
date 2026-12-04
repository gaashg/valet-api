# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Signup, login and two-factor login, through the server (design 6.4, 7.4).

The browser never talks to Supabase. These routes find the account by the email's
keyed hash, and call Supabase Auth with the alias address.

Routes that start from an email (signup, magic link, password reset, resend) always
answer 202, whether or not the email has an account, so they can't be used to find out
who lives in the building.
"""

import logging
import uuid
from collections.abc import Callable
from typing import Annotated, Literal

import jwt
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from app.auth.access import CurrentPrincipal, DbSession
from app.auth.gotrue import (
    AuthServiceError,
    AuthServiceUnavailable,
    AuthSession,
    GoTrueClient,
    get_gotrue,
)
from app.errors import ApiError, error_responses
from app.models import Profile
from app.security.runtime import get_email_hasher
from app.services.accounts import MAX_EMAIL_LENGTH, alias_of, clean_email, find_profile
from app.strings import APP_NAME

log = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

GoTrue = Annotated[GoTrueClient, Depends(get_gotrue)]

MIN_PASSWORD_LENGTH = 10  # design 6.2: no composition rules
MAX_PASSWORD_BYTES = 72  # Supabase Auth hashes with bcrypt, which reads 72 bytes

Email = Annotated[str, Field(max_length=MAX_EMAIL_LENGTH)]
Password = Annotated[str, Field(max_length=MAX_PASSWORD_BYTES)]
OneTimeCode = Annotated[str, Field(min_length=6, max_length=10, pattern=r"^\d+$")]


# --- shapes ----------------------------------------------------------------------------


class SessionOut(BaseModel):
    access_token: str
    refresh_token: str
    expires_at: int = Field(description="Unix seconds")
    aal: Literal["aal1", "aal2"]
    mfa_factor_id: str | None = Field(
        description=(
            "Set when the account has two-factor login. If aal is aal1, the app asks for "
            "the code and sends it to /api/auth/mfa/verify with this id."
        )
    )

    @classmethod
    def of(cls, session: AuthSession) -> "SessionOut":
        # Read, not verified: the token came straight from Supabase over TLS, and every
        # later request verifies it properly.
        claims = jwt.decode(session.access_token, options={"verify_signature": False})
        return cls(
            access_token=session.access_token,
            refresh_token=session.refresh_token,
            expires_at=session.expires_at,
            aal="aal2" if claims.get("aal") == "aal2" else "aal1",
            mfa_factor_id=session.verified_factor_ids[0] if session.verified_factor_ids else None,
        )


class SignupIn(BaseModel):
    email: Email
    password: Password | None = Field(
        default=None, description="Leave out to sign up with email links only"
    )


class LoginIn(BaseModel):
    email: Email
    password: Password


class EmailIn(BaseModel):
    email: Email


class RefreshIn(BaseModel):
    refresh_token: str = Field(max_length=512)


LinkType = Literal["signup", "magiclink", "recovery", "email"]


class VerifyLinkIn(BaseModel):
    """From the link in an email: /auth/confirm?token_hash=...&type=..."""

    type: LinkType
    token_hash: str = Field(min_length=8, max_length=256)


class VerifyCodeIn(BaseModel):
    """The code from an email, typed into the app."""

    type: LinkType
    email: Email
    code: OneTimeCode


class PasswordIn(BaseModel):
    password: Password


class LogoutIn(BaseModel):
    scope: Literal["local", "global"] = Field(
        default="local", description="global: log out of every device"
    )


class MfaEnrollOut(BaseModel):
    factor_id: str
    qr_code: str = Field(description="SVG data URI to show to the authenticator app")
    secret: str = Field(description="For typing into the authenticator app by hand")
    uri: str


class MfaVerifyIn(BaseModel):
    factor_id: str = Field(max_length=64)
    code: OneTimeCode


# --- helpers ---------------------------------------------------------------------------


def _email(raw: str) -> str:
    email = clean_email(raw)
    if email is None:
        raise ApiError(422, "INVALID_EMAIL")
    return email


def _check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH or len(password.encode()) > MAX_PASSWORD_BYTES:
        raise ApiError(422, "WEAK_PASSWORD")


def _unavailable() -> ApiError:
    return ApiError(503, "SERVICE_UNAVAILABLE")


def _common(error: AuthServiceError) -> ApiError | None:
    if error.status_code == 429:
        return ApiError(429, "RATE_LIMITED")
    if error.error_code == "weak_password":
        return ApiError(422, "WEAK_PASSWORD")
    return None


def _quietly(what: str, call: Callable[..., object], *args: object) -> None:
    """Run a call whose outcome must not show in the answer (see the module docstring)."""
    try:
        call(*args)
    except AuthServiceError as error:
        log.info("%s: auth service answered %s %s", what, error.status_code, error.error_code)
    except AuthServiceUnavailable:
        log.warning("%s: auth service unavailable", what)


ACCEPTED = {"status_code": 202, "response_class": Response, "responses": error_responses(422)}


# --- routes ----------------------------------------------------------------------------


@router.post("/signup", **ACCEPTED)
def signup(body: SignupIn, db: DbSession, gotrue: GoTrue) -> Response:
    """Create an account and send the confirmation email.

    If the email already has an account, the confirmation email is sent again (Supabase
    sends nothing once the email is confirmed), and the answer is the same.
    """
    email = _email(body.email)
    if body.password is not None:
        _check_new_password(body.password)

    existing = find_profile(db, email)
    if existing is not None:
        _quietly("signup resend", gotrue.send_signup_email, alias_of(existing))
        return Response(status_code=202)

    # Our id becomes the Supabase user id, so the Send Email hook can find the profile.
    profile = Profile(user_id=uuid.uuid4(), email=email, email_hash=get_email_hasher().hash(email))
    db.add(profile)
    try:
        db.flush()
    except IntegrityError:  # the same email, signing up at the same moment
        db.rollback()
        return Response(status_code=202)

    alias = alias_of(profile)
    try:
        gotrue.admin_create_user(profile.user_id, alias, body.password)
    except AuthServiceError as error:
        db.rollback()
        if (mapped := _common(error)) is not None:
            raise mapped from None
        # Most likely an auth user left behind without a profile. Needs a look by hand.
        log.error("signup: create user failed: %s %s", error.status_code, error.error_code)
        raise _unavailable() from None
    except AuthServiceUnavailable:
        db.rollback()
        raise _unavailable() from None

    try:
        db.commit()
    except Exception:
        _quietly("signup cleanup", gotrue.admin_delete_user, profile.user_id)
        raise

    # Supabase calls our Send Email hook. If this fails, the app offers "send again".
    _quietly("signup email", gotrue.send_signup_email, alias)
    return Response(status_code=202)


@router.post("/resend", **ACCEPTED)
def resend_confirmation(body: EmailIn, db: DbSession, gotrue: GoTrue) -> Response:
    """Send the signup confirmation email again."""
    profile = find_profile(db, _email(body.email))
    if profile is not None:
        _quietly("resend", gotrue.send_signup_email, alias_of(profile))
    return Response(status_code=202)


@router.post("/magic-link", **ACCEPTED)
def magic_link(body: EmailIn, db: DbSession, gotrue: GoTrue) -> Response:
    """Email a login link and code. Never creates an account."""
    profile = find_profile(db, _email(body.email))
    if profile is not None:
        _quietly("magic link", gotrue.send_magic_link, alias_of(profile))
    return Response(status_code=202)


@router.post("/recover", **ACCEPTED)
def recover(body: EmailIn, db: DbSession, gotrue: GoTrue) -> Response:
    """Email a password reset link and code."""
    profile = find_profile(db, _email(body.email))
    if profile is not None:
        _quietly("recover", gotrue.send_recovery_email, alias_of(profile))
    return Response(status_code=202)


@router.post("/login", response_model=SessionOut, responses=error_responses(401, 403, 429, 503))
def login(body: LoginIn, db: DbSession, gotrue: GoTrue) -> SessionOut:
    email = clean_email(body.email)
    profile = find_profile(db, email) if email else None
    if profile is None:
        raise ApiError(401, "INVALID_CREDENTIALS")
    try:
        session = gotrue.sign_in_with_password(alias_of(profile), body.password)
    except AuthServiceError as error:
        if error.error_code == "email_not_confirmed":
            raise ApiError(403, "EMAIL_NOT_CONFIRMED") from None
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        raise ApiError(401, "INVALID_CREDENTIALS") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None
    return SessionOut.of(session)


@router.post("/refresh", response_model=SessionOut, responses=error_responses(401, 503))
def refresh(body: RefreshIn, gotrue: GoTrue) -> SessionOut:
    try:
        return SessionOut.of(gotrue.refresh(body.refresh_token))
    except AuthServiceError:
        raise ApiError(401, "UNAUTHENTICATED") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None


@router.post("/verify", response_model=SessionOut, responses=error_responses(400, 503))
def verify(body: VerifyLinkIn | VerifyCodeIn, db: DbSession, gotrue: GoTrue) -> SessionOut:
    """Exchange an email link or code for a session (signup, magic link, reset)."""
    try:
        if isinstance(body, VerifyLinkIn):
            session = gotrue.verify_link(body.type, body.token_hash)
        else:
            email = clean_email(body.email)
            profile = find_profile(db, email) if email else None
            if profile is None:
                raise ApiError(400, "INVALID_LINK")
            session = gotrue.verify_code(body.type, alias_of(profile), body.code)
    except AuthServiceError as error:
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        raise ApiError(400, "INVALID_LINK") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None
    return SessionOut.of(session)


@router.post("/password", status_code=204, responses=error_responses(401, 422, 503))
def change_password(body: PasswordIn, principal: CurrentPrincipal, gotrue: GoTrue) -> None:
    """Set a new password. After a reset link, this is the "choose a new password" step."""
    _check_new_password(body.password)
    try:
        gotrue.update_password(principal.access_token, body.password)
    except AuthServiceError as error:
        if error.error_code == "same_password":
            raise ApiError(422, "SAME_PASSWORD") from None
        if (mapped := _common(error)) is not None:
            raise mapped from None
        raise ApiError(401, "UNAUTHENTICATED") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None


@router.post("/logout", status_code=204, responses=error_responses(401))
def logout(body: LogoutIn, principal: CurrentPrincipal, gotrue: GoTrue) -> None:
    # A session that is already gone is a successful logout.
    _quietly("logout", gotrue.logout, principal.access_token, body.scope)


@router.post("/mfa/enroll", response_model=MfaEnrollOut, responses=error_responses(401, 503))
def mfa_enroll(principal: CurrentPrincipal, gotrue: GoTrue) -> MfaEnrollOut:
    """Start two-factor setup. Finish with /api/auth/mfa/verify and the first code."""
    try:
        enrollment = gotrue.enroll_totp(principal.access_token, APP_NAME)
    except AuthServiceError as error:
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        # Adding a factor when one exists needs a two-factor session first.
        raise ApiError(403, "MFA_REQUIRED") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None
    return MfaEnrollOut(
        factor_id=enrollment.factor_id,
        qr_code=enrollment.qr_code,
        secret=enrollment.secret,
        uri=enrollment.uri,
    )


@router.post("/mfa/verify", response_model=SessionOut, responses=error_responses(400, 401, 503))
def mfa_verify(body: MfaVerifyIn, principal: CurrentPrincipal, gotrue: GoTrue) -> SessionOut:
    """Check a code from the authenticator app. Returns a new session at aal2."""
    try:
        session = gotrue.verify_totp(principal.access_token, body.factor_id, body.code)
    except AuthServiceError as error:
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        raise ApiError(400, "MFA_INVALID_CODE") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None
    return SessionOut.of(session)
