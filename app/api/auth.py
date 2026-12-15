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
from datetime import datetime, timedelta
from typing import Annotated, Literal

import jwt
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from app.auth import cookies, tokens
from app.auth.access import CurrentCaller, CurrentPrincipal, DbSession, OptionalPrincipal
from app.auth.gotrue import (
    AuthServiceError,
    AuthServiceUnavailable,
    AuthSession,
    GoTrueClient,
    get_gotrue,
)
from app.config import get_settings
from app.errors import ApiError, error_responses, session_expired, unauthenticated
from app.models import Profile
from app.ratelimit import client_address
from app.security import common_passwords
from app.security.runtime import get_email_hasher
from app.services import attempts, auth_hold, security_events
from app.services.accounts import MAX_EMAIL_LENGTH, alias_of, clean_email, find_profile
from app.strings import APP_NAME
from app.timefloor import start_floor
from app.timeslots import Now, utc_now

log = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

GoTrue = Annotated[GoTrueClient, Depends(get_gotrue)]

MIN_PASSWORD_LENGTH = 10  # design 6.2: no composition rules
RESET_WINDOW = timedelta(minutes=30)  # from a verified reset link to the new password
MAX_PASSWORD_BYTES = 72  # Supabase Auth hashes with bcrypt, which reads 72 bytes

Email = Annotated[str, Field(max_length=MAX_EMAIL_LENGTH)]
Password = Annotated[str, Field(max_length=MAX_PASSWORD_BYTES)]
OneTimeCode = Annotated[str, Field(min_length=6, max_length=10, pattern=r"^\d+$")]


# --- shapes ----------------------------------------------------------------------------


_COOKIE_MODE = "Null when the session went into cookies (the request sent X-Session: cookie)"


class SessionOut(BaseModel):
    access_token: str | None = Field(default=None, description=_COOKIE_MODE)
    refresh_token: str | None = Field(default=None, description=_COOKIE_MODE)
    user_id: uuid.UUID
    expires_at: int = Field(description="Unix seconds")
    aal: Literal["aal1", "aal2"]
    mfa_factor_id: str | None = Field(
        description=(
            "Set when the account has two-factor login. If aal is aal1, the app asks for "
            "the code and sends it to /api/auth/mfa/verify with this id."
        )
    )

    @classmethod
    def of(cls, session: AuthSession, *, tokens: bool = True) -> "SessionOut":
        # Read, not verified: the token came straight from Supabase over TLS, and every
        # later request verifies it properly.
        claims = jwt.decode(session.access_token, options={"verify_signature": False})
        return cls(
            access_token=session.access_token if tokens else None,
            refresh_token=session.refresh_token if tokens else None,
            user_id=session.user_id,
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
    refresh_token: str | None = Field(
        default=None,
        max_length=512,
        description="Leave out to use the refresh cookie (with X-Session: cookie)",
    )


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
    if common_passwords.is_common(password):  # ASVS 6.2.11 (open issue 11a)
        raise ApiError(422, "COMMON_PASSWORD")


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


ACCEPTED = {"status_code": 202, "response_class": Response, "responses": error_responses(422, 429)}


def address_key(request: Request) -> str:
    return "address:" + client_address(request)


def count_auth_email(db: DbSession, request: Request, email: str, now: Now) -> None:
    """Every auth email request counts, whether the account exists or not."""
    hits = [
        (attempts.MAIL_EMAIL, attempts.email_key(email)),
        (attempts.MAIL_EMAIL_DAY, attempts.email_key(email)),
        (attempts.MAIL_ADDRESS, address_key(request)),
    ]
    attempts.take(db, hits, now)
    start_floor(request, get_settings().auth_email_floor_seconds)


def _alias_or_none(db: DbSession, email: str) -> str | None:
    """The account's Supabase alias, or None. Ends the transaction: what follows is a slow
    call to Supabase, and it must not hold a database connection open."""
    cleaned = clean_email(email)
    profile = find_profile(db, cleaned) if cleaned else None
    alias = alias_of(profile) if profile is not None else None
    db.rollback()
    return alias


def _login_hits(request: Request, email: str) -> list[tuple[attempts.Limit, str]]:
    return [
        (attempts.LOGIN_EMAIL, attempts.email_key(email)),
        (attempts.LOGIN_ADDRESS, address_key(request)),
    ]


# --- routes ----------------------------------------------------------------------------


@router.post("/signup", **ACCEPTED)
def signup(body: SignupIn, request: Request, db: DbSession, gotrue: GoTrue, now: Now) -> Response:
    """Create an account and send the confirmation email.

    If the email already has an account, the confirmation email is sent again (Supabase
    sends nothing once the email is confirmed), and the answer is the same.
    """
    email = _email(body.email)
    if body.password is not None:
        _check_new_password(body.password)
    count_auth_email(db, request, email, now)

    if (existing := _alias_or_none(db, email)) is not None:
        _quietly("signup resend", gotrue.send_signup_email, existing)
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
def resend_confirmation(
    body: EmailIn, request: Request, db: DbSession, gotrue: GoTrue, now: Now
) -> Response:
    """Send the signup confirmation email again."""
    email = _email(body.email)
    count_auth_email(db, request, email, now)
    if (alias := _alias_or_none(db, email)) is not None:
        _quietly("resend", gotrue.send_signup_email, alias)
    return Response(status_code=202)


@router.post("/magic-link", **ACCEPTED)
def magic_link(
    body: EmailIn, request: Request, db: DbSession, gotrue: GoTrue, now: Now
) -> Response:
    """Email a login link and code. Never creates an account."""
    email = _email(body.email)
    count_auth_email(db, request, email, now)
    if (alias := _alias_or_none(db, email)) is not None:
        _quietly("magic link", gotrue.send_magic_link, alias)
    return Response(status_code=202)


@router.post("/recover", **ACCEPTED)
def recover(body: EmailIn, request: Request, db: DbSession, gotrue: GoTrue, now: Now) -> Response:
    """Email a password reset link and code."""
    email = _email(body.email)
    count_auth_email(db, request, email, now)
    if (alias := _alias_or_none(db, email)) is not None:
        _quietly("recover", gotrue.send_recovery_email, alias)
    return Response(status_code=202)


@router.post("/login", response_model=SessionOut, responses=error_responses(401, 403, 429, 503))
def login(
    body: LoginIn, request: Request, response: Response, db: DbSession, gotrue: GoTrue, now: Now
) -> SessionOut:
    with attempts.counted(db, _login_hits(request, body.email), now, "INVALID_CREDENTIALS"):
        start_floor(request, get_settings().auth_login_floor_seconds)
        _refuse_while_held(db, now)
        alias = _alias_or_none(db, body.email)
        if alias is None:
            raise ApiError(401, "INVALID_CREDENTIALS")
        try:
            session = gotrue.sign_in_with_password(alias, body.password)
        except AuthServiceError as error:
            # Neither says the password was wrong, so neither counts.
            if error.error_code == "email_not_confirmed":
                raise ApiError(403, "EMAIL_NOT_CONFIRMED") from None
            if error.status_code == 429:
                auth_hold.hold(db, now, error.retry_after)
                raise ApiError(429, "RATE_LIMITED") from None
            raise ApiError(401, "INVALID_CREDENTIALS") from None
        except AuthServiceUnavailable:
            raise _unavailable() from None
    db.commit()  # gives this login's hits back
    _refuse_blocked(db, gotrue, session)
    answer = SessionOut.of(session)
    if answer.aal == "aal1" and answer.mfa_factor_id:
        # Still needs the code: the tokens stay in the answer, which the login page keeps
        # in memory only, so a code step left halfway leaves no session behind (CR-5).
        return answer
    return _answer(session, request, response)


@router.post("/refresh", response_model=SessionOut, responses=error_responses(401, 429, 503))
def refresh(
    request: Request, response: Response, gotrue: GoTrue, body: RefreshIn | None = None
) -> SessionOut | Response:
    """Only an answer that the refresh token is bad is 401: the app logs out on it.

    A rate limit is 429 and an outage is 503, so a passing failure keeps the session (web CR-3).
    With X-Session: cookie, the refresh token comes from its cookie (or, once, from the
    body: a session the app kept before cookies), and a 401 clears the cookies. A session
    30 days after its login is ended here too: 401 SESSION_EXPIRED (open issue 21).
    """
    in_cookies = cookies.wants_cookies(request)
    # Another site can't clear them either (Sec-Fetch-Site, app/auth/cookies.py).
    clear = in_cookies and cookies.same_origin(request)
    token = body.refresh_token if body is not None else None
    if token is None and in_cookies:
        token = cookies.cookie(request, cookies.REFRESH_COOKIE)
    if token is None:
        return _logged_out(clear)
    try:
        session = gotrue.refresh(token)
    except AuthServiceError as error:
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        return _logged_out(clear)
    except AuthServiceUnavailable:
        raise _unavailable() from None
    if tokens.session_expired(session.access_token):
        _quietly("logout", gotrue.logout, session.access_token, "local")
        return _logged_out(clear, session_expired())
    return _answer(session, request, response)


def _answer(session: AuthSession, request: Request, response: Response) -> SessionOut:
    """A new session: in cookies for a client that asks for them, else in the answer."""
    if cookies.wants_cookies(request):
        cookies.set_session(response, session)
        return SessionOut.of(session, tokens=False)
    return SessionOut.of(session)


def _logged_out(clear: bool, error: ApiError | None = None) -> Response:
    error = error or unauthenticated()
    answer = JSONResponse(error.body().model_dump(), status_code=401, headers=error.headers)
    if clear:
        cookies.clear_session(answer)
    return answer


@router.post("/verify", response_model=SessionOut, responses=error_responses(400, 403, 429, 503))
def verify(
    body: VerifyLinkIn | VerifyCodeIn,
    request: Request,
    response: Response,
    db: DbSession,
    gotrue: GoTrue,
    now: Now,
) -> SessionOut:
    """Exchange an email link or code for a session (signup, magic link, reset).

    A typed code is short, so wrong codes count with wrong passwords. A link's token is
    long and random; the per-address limit on every route is enough there.
    """
    if isinstance(body, VerifyLinkIn):
        session = _verifying(gotrue.verify_link, body.type, body.token_hash)
    else:
        with attempts.counted(db, _login_hits(request, body.email), now, "INVALID_LINK"):
            start_floor(request, get_settings().auth_login_floor_seconds)
            _refuse_while_held(db, now)
            alias = _alias_or_none(db, body.email)
            if alias is None:
                raise ApiError(400, "INVALID_LINK")
            session = _verifying(
                gotrue.verify_code,
                body.type,
                alias,
                body.code,
                on_busy=lambda error: auth_hold.hold(db, now, error.retry_after),
            )
    _refuse_blocked(db, gotrue, session)
    if body.type == "recovery" and (profile := db.get(Profile, session.user_id)) is not None:
        profile.password_reset_until = now + RESET_WINDOW
    db.commit()
    return _answer(session, request, response)


def _refuse_blocked(db: DbSession, gotrue: GoTrueClient, session: AuthSession) -> None:
    """403 ACCOUNT_BLOCKED, and the new session ends, for an account its old address
    blocked with "not me" (decision 31). Only after a right password or code, so it
    tells nothing about whether an address has an account."""
    profile = db.get(Profile, session.user_id)
    if profile is not None and profile.blocked_at is not None:
        db.rollback()
        _quietly("logout", gotrue.logout, session.access_token, "local")
        raise ApiError(403, "ACCOUNT_BLOCKED")


def _refuse_while_held(db: DbSession, now: datetime) -> None:
    """While Supabase limits sign-ins, every email gets 429, known or not (CR-3)."""
    if auth_hold.held(db, now):
        raise ApiError(429, "RATE_LIMITED")


def _verifying(
    call: Callable[..., AuthSession],
    *args: str,
    on_busy: Callable[[AuthServiceError], None] | None = None,
) -> AuthSession:
    try:
        return call(*args)
    except AuthServiceError as error:
        if error.status_code == 429:
            if on_busy is not None:
                on_busy(error)
            raise ApiError(429, "RATE_LIMITED") from None
        raise ApiError(400, "INVALID_LINK") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None


@router.post("/password", status_code=204, responses=error_responses(401, 403, 422, 503))
def change_password(
    body: PasswordIn, caller: CurrentCaller, db: DbSession, gotrue: GoTrue, now: Now
) -> None:
    """Set a new password: the "choose a new password" step after a reset link.

    A session alone isn't enough (ASVS 6.2.3): someone holding a stolen token could lock
    the owner out. Verifying a reset link proves the email, and opens RESET_WINDOW, used
    once.
    """
    _check_new_password(body.password)
    profile = caller.profile
    if profile.password_reset_until is None or profile.password_reset_until <= now:
        raise ApiError(403, "RESET_LINK_REQUIRED")
    try:
        gotrue.update_password(caller.principal.access_token, body.password)
    except AuthServiceError as error:
        if error.error_code == "same_password":
            raise ApiError(422, "SAME_PASSWORD") from None
        if (mapped := _common(error)) is not None:
            raise mapped from None
        raise ApiError(401, "UNAUTHENTICATED") from None
    except AuthServiceUnavailable:
        raise _unavailable() from None
    profile.password_reset_until = None
    security_events.record(db, security_events.PASSWORD_CHANGED, now, user_id=profile.user_id)
    db.commit()


@router.post("/logout", status_code=204, responses=error_responses(401, 429, 503))
def logout(
    body: LogoutIn,
    request: Request,
    response: Response,
    principal: OptionalPrincipal,
    db: DbSession,
    gotrue: GoTrue,
    now: Now,
) -> None:
    """End this session ("local"), or every session of the account ("global").

    A session that is already gone is a successful logout. A global logout that
    Supabase Auth couldn't carry out answers 429 or 503, so nobody believes a lost
    phone was logged out when it wasn't (web CR-9). One that worked also refuses
    the access tokens already issued, and stops push on every device. Either clears
    the session cookies; logging out here does even when the session has expired.
    """
    if cookies.wants_cookies(request) and cookies.same_origin(request):
        cookies.clear_session(response)  # dropped if this raises: a failed logout keeps them
    if principal is None:
        if body.scope == "global":
            raise unauthenticated()
        return
    if body.scope == "local":
        _quietly("logout", gotrue.logout, principal.access_token, body.scope)
        return
    try:
        gotrue.logout(principal.access_token, body.scope)
    except AuthServiceError as error:
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        log.info("logout: auth service answered %s %s", error.status_code, error.error_code)
    except AuthServiceUnavailable:
        raise _unavailable() from None
    profile = db.get(Profile, principal.user_id)
    if profile is not None:
        # The real clock, not Now: it is compared with the tokens' "iat".
        profile.sessions_ended_at = utc_now()
        profile.push_subscriptions = None
        security_events.record(db, security_events.SESSIONS_ENDED, now, user_id=profile.user_id)
        db.commit()


@router.post("/mfa/enroll", response_model=MfaEnrollOut, responses=error_responses(401, 503))
def mfa_enroll(
    principal: CurrentPrincipal, db: DbSession, gotrue: GoTrue, now: Now
) -> MfaEnrollOut:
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
    security_events.record(db, security_events.MFA_ENROLLED, now, user_id=principal.user_id)
    db.commit()
    return MfaEnrollOut(
        factor_id=enrollment.factor_id,
        qr_code=enrollment.qr_code,
        secret=enrollment.secret,
        uri=enrollment.uri,
    )


@router.post(
    "/mfa/verify", response_model=SessionOut, responses=error_responses(400, 401, 429, 503)
)
def mfa_verify(
    body: MfaVerifyIn,
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    db: DbSession,
    gotrue: GoTrue,
    now: Now,
) -> SessionOut:
    """Check a code from the authenticator app. Returns a new session at aal2."""
    hits = [(attempts.MFA_USER, f"user:{principal.user_id}")]
    with attempts.counted(db, hits, now, "MFA_INVALID_CODE"):
        try:
            session = gotrue.verify_totp(principal.access_token, body.factor_id, body.code)
        except AuthServiceError as error:
            if error.status_code == 429:
                raise ApiError(429, "RATE_LIMITED") from None
            raise ApiError(400, "MFA_INVALID_CODE") from None
        except AuthServiceUnavailable:
            raise _unavailable() from None
    db.commit()  # gives this attempt's hit back
    return _answer(session, request, response)
