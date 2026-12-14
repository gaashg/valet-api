# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Join requests from people with no account yet (open issue 13, design 7.3 items 1-2).

With no login:

1. The building code gives the building's name and spots (``members.find_building``).
2. ``send_code`` emails a 6-digit code. The code is derived from the email and a 10-minute
   window (``EmailHasher.email_code``), not stored, so nothing about the person is kept
   until the code comes back. An email that already has an account gets a link to log in
   instead: that person asks from inside the app (``members.join``).
3. ``submit`` takes the code with the building code, the spots, the name, the phone and
   the consent. Only then is the request stored, and the building's admins told.

An admin approves (``approve``: the account is made, active, with the spots asked for) or
rejects (``reject``: the row is deleted). The daily job deletes requests 30 days after they
were sent (``purge``). Nobody logs in while waiting.
"""

import hmac
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.gotrue import AuthServiceError, AuthServiceUnavailable, GoTrueClient
from app.config import get_settings
from app.errors import ApiError
from app.mail.sender import Mailer, failure
from app.mail.templates import render
from app.models import Building, JoinRequest, Profile, Role, Spot
from app.models.enums import MemberRole, MemberStatus
from app.security.runtime import get_email_hasher
from app.services import attempts, audit, mail_budget, notifications
from app.services.accounts import alias_of, confirmation_link, find_profile
from app.services.members import Contact, find_building, pick_spots, set_contact
from app.services.spots import assign, building_spots, spot_numbers

log = logging.getLogger(__name__)

CODE_WINDOW = timedelta(minutes=10)
KEEP = timedelta(days=30)


# --- the email code ----------------------------------------------------------------------


def _window(now: datetime) -> int:
    return int(now.timestamp() // CODE_WINDOW.total_seconds())


def email_code(email: str, now: datetime, purpose: str = "join") -> str:
    return get_email_hasher().email_code(email, _window(now), purpose)


def code_matches(email: str, code: str, now: datetime, purpose: str = "join") -> bool:
    """A code from this window or the one before: good for 10 to 20 minutes. The email
    change uses the same codes, with its own purposes (app/services/email_change.py)."""
    hasher = get_email_hasher()
    window = _window(now)
    return any(
        hmac.compare_digest(code.encode(), hasher.email_code(email, w, purpose).encode())
        for w in (window, window - 1)
    )


def login_link() -> str:
    return get_settings().app_base_url.rstrip("/") + "/login"


def send_code(db: Session, mailer: Mailer, email: str, now: datetime) -> None:
    """Email the code, or a login link if the email has an account. Says nothing back
    either way, and a failure is only logged: the person can ask again."""
    has_account = find_profile(db, email) is not None
    db.rollback()  # no transaction held open across the SMTP call
    if has_account:
        message = render("join_has_account", link=login_link())
    else:
        message = render("join_code", code=email_code(email, now))
    if not mail_budget.spend(db, mail_budget.AUTH, now):
        log.error("join code: the day's email budget is used up")
        return
    try:
        mailer.send(email, message)
    except Exception as error:
        log.warning("join code email failed (%s)", failure(error))


# --- the request -----------------------------------------------------------------------


@dataclass(frozen=True)
class Consent:
    privacy_version: int
    adult: bool


def submit(
    db: Session,
    *,
    email: str,
    code: str,
    join_code: str,
    numbers: list[str],
    contact: Contact,
    consent: Consent,
    address: str,
    now: datetime,
) -> tuple[JoinRequest, Building]:
    """Store the request, or replace this email's request to the same building.
    ``email`` is the cleaned address, and ``address`` the caller's rate-limit key."""
    if not consent.adult:
        raise ApiError(422, "ADULT_REQUIRED")
    code_hits = [
        (attempts.JOIN_CODE_EMAIL, attempts.email_key(email)),
        (attempts.JOIN_CODE_ADDRESS, address),
    ]
    with attempts.counted(db, code_hits, now, "INVALID_LINK"):
        if not code_matches(email, code.strip(), now):
            raise ApiError(400, "INVALID_LINK")
    with attempts.counted(db, [(attempts.JOIN_ADDRESS, address)], now, "INVALID_JOIN_CODE"):
        building = find_building(db, join_code)
    # The code proved the email, so saying that it has an account tells no stranger.
    if find_profile(db, email) is not None:
        raise ApiError(409, "ACCOUNT_EXISTS")
    chosen = pick_spots(building_spots(db, building.id), numbers)

    hasher = get_email_hasher()
    request = db.scalar(
        sa.select(JoinRequest)
        .where(
            JoinRequest.building_id == building.id,
            JoinRequest.email_hash.in_(hasher.candidates(email)),
        )
        .with_for_update()
    )
    if request is None:
        request = JoinRequest(building_id=building.id, email_hash=hasher.hash(email))
        db.add(request)
    request.email = email
    request.full_name = contact.full_name
    request.phone = contact.phone
    request.requested_spots = [str(spot.id) for spot in chosen] or None
    request.privacy_version = consent.privacy_version
    request.privacy_accepted_at = now
    request.adult_confirmed_at = now
    request.created_at = now
    try:
        db.flush()
    except IntegrityError:  # the same email, sending at the same moment
        db.rollback()
        raise ApiError(409, "TRY_AGAIN") from None
    audit.record(
        db,
        action="join_request.create",
        entity="join_request",
        entity_id=request.id,
        building_id=building.id,
        actor_id=None,
        change={"spots": spot_numbers(chosen)},
    )
    notifications.notify_admins(db, building.id, "join_request", now)
    return request, building


def asked_for(spots: list[Spot], request: JoinRequest) -> list[Spot]:
    """The spots asked for that still exist."""
    wanted = set(request.requested_spots or [])
    return [spot for spot in spots if str(spot.id) in wanted]


def of_building(db: Session, building_id: uuid.UUID) -> list[JoinRequest]:
    return list(db.scalars(sa.select(JoinRequest).where(JoinRequest.building_id == building_id)))


def find(db: Session, building_id: uuid.UUID, request_id: uuid.UUID) -> JoinRequest | None:
    return db.scalar(
        sa.select(JoinRequest).where(
            JoinRequest.id == request_id, JoinRequest.building_id == building_id
        )
    )


def _lock(db: Session, building_id: uuid.UUID, request_id: uuid.UUID) -> JoinRequest:
    request = db.scalar(
        sa.select(JoinRequest)
        .where(JoinRequest.id == request_id, JoinRequest.building_id == building_id)
        .with_for_update()
    )
    if request is None:
        raise ApiError(404, "MEMBER_NOT_FOUND")
    return request


# --- the admin's answer ------------------------------------------------------------------


@dataclass(frozen=True)
class Answered:
    """For the email the caller sends after commit. ``alias`` is set when a new account
    was made: the email then carries a link to choose a password."""

    email: str
    building_name: str
    alias: str | None = None


def approve(
    db: Session,
    gotrue: GoTrueClient,
    building: Building,
    admin_id: uuid.UUID | None,
    request_id: uuid.UUID,
    now: datetime,
) -> Answered | None:
    """Make the account, active, with the spots asked for. ``admin_id`` is None from the
    command line (the building's first admin, ``make-building-admin``). If the email got
    an account since (an invite, or another building), that account joins instead.
    Returns None when there is nothing to tell: that account is already in the building.

    Locks that account's profile, then the request, the spots and the role
    (app/services/locking.py). Supabase is called last, before the caller commits; if the
    commit fails, the caller deletes the Supabase user.
    """
    found = find(db, building.id, request_id)
    if found is None:
        raise ApiError(404, "MEMBER_NOT_FOUND")
    email = found.email
    profile = find_profile(db, email)
    if profile is not None:
        profile = db.scalar(
            sa.select(Profile).where(Profile.user_id == profile.user_id).with_for_update()
        )
    request = _lock(db, building.id, request_id)
    spots = building_spots(db, building.id, for_update=True)
    granted = asked_for(spots, request)
    new_account = profile is None
    if profile is None:
        profile = Profile(
            user_id=request.id,
            email=email,
            email_hash=get_email_hasher().hash(email),
            full_name=request.full_name,
            phone=request.phone,
            privacy_version=request.privacy_version,
            privacy_accepted_at=request.privacy_accepted_at,
            adult_confirmed_at=request.adult_confirmed_at,
        )
        db.add(profile)
        role = None
    else:
        role = db.scalar(
            sa.select(Role)
            .where(Role.building_id == building.id, Role.user_id == profile.user_id)
            .with_for_update()
        )
        if role is not None and role.status != MemberStatus.LEFT:
            db.delete(request)
            audit.record(
                db,
                action="join_request.closed",
                entity="join_request",
                entity_id=request.id,
                building_id=building.id,
                actor_id=admin_id,
            )
            return None
        set_contact(profile, Contact(full_name=request.full_name, phone=request.phone))
        profile.orphaned_at = None
    if role is None:
        role = Role(user_id=profile.user_id, building_id=building.id)
        db.add(role)
    role.role = MemberRole.RESIDENT
    role.status = MemberStatus.ACTIVE
    role.status_changed_at = now
    role.requested_spots = None
    for spot in granted:
        assign(spot, profile.user_id, now)
    db.delete(request)
    try:
        db.flush()
    except IntegrityError:  # the same email approved in another building at this moment
        db.rollback()
        raise ApiError(409, "TRY_AGAIN") from None
    audit.record(
        db,
        action="member.approve",
        entity="role",
        entity_id=profile.user_id,
        building_id=building.id,
        actor_id=admin_id,
        change={"spots": spot_numbers(granted), "new_account": new_account},
    )
    if not new_account:
        content = {"building": building.name}
        notifications.notify(
            db, profile.user_id, "member_approved", content, building_id=building.id, now=now
        )
        return None  # member_approved carries its own email
    alias = alias_of(profile)
    try:
        gotrue.admin_create_user(profile.user_id, alias, None, confirmed=True)
    except AuthServiceError as error:
        db.rollback()
        if error.status_code == 429:
            raise ApiError(429, "RATE_LIMITED") from None
        # Most likely an auth user left behind without a profile. Needs a look by hand.
        log.error("join approve: create user failed: %s %s", error.status_code, error.error_code)
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    except AuthServiceUnavailable:
        db.rollback()
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    return Answered(email=email, building_name=building.name, alias=alias)


def reject(db: Session, building: Building, admin_id: uuid.UUID, request_id: uuid.UUID) -> Answered:
    """Delete the request. The person is told by email, after the caller commits."""
    request = _lock(db, building.id, request_id)
    answered = Answered(email=request.email, building_name=building.name)
    db.delete(request)
    audit.record(
        db,
        action="member.reject",
        entity="join_request",
        entity_id=request.id,
        building_id=building.id,
        actor_id=admin_id,
    )
    return answered


def send_answer(
    db: Session, gotrue: GoTrueClient | None, mailer: Mailer, answered: Answered, now: datetime
) -> None:
    """After commit: the welcome email with a link to choose a password, or the "not
    approved" email. Never fails the admin's request; a failure is logged."""
    if answered.alias is None:
        message = render("join_rejected", building=answered.building_name)
    else:
        link = login_link()  # without a password link, they log in with an email code
        if gotrue is not None:
            try:
                link = confirmation_link("recovery", gotrue.admin_recovery_link(answered.alias))
            except (AuthServiceError, AuthServiceUnavailable) as error:
                log.warning("join approve: no password link (%s)", type(error).__name__)
        message = render(
            "join_approved", building=answered.building_name, link=link, login=login_link()
        )
    if not mail_budget.spend(db, mail_budget.AUTH, now):
        log.error("join answer: the day's email budget is used up")
        return
    try:
        mailer.send(answered.email, message)
    except Exception as error:
        log.warning("join answer email failed (%s)", failure(error))


# --- retention -----------------------------------------------------------------------------


def purge(db: Session, now: datetime) -> int:
    """Delete requests no admin answered within 30 days. The caller commits."""
    result = db.execute(sa.delete(JoinRequest).where(JoinRequest.created_at < now - KEEP))
    return result.rowcount or 0


def forget_email(db: Session, email: str) -> int:
    """Delete every request from this email (the person deleted their account)."""
    candidates = get_email_hasher().candidates(email)
    result = db.execute(sa.delete(JoinRequest).where(JoinRequest.email_hash.in_(candidates)))
    return result.rowcount or 0
