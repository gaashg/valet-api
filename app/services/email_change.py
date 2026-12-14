# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Changing an account's email address (decision 30, docs/open-issues.md issue 30).

Two ways in:

- Signed in, from the settings: a code to the current address and one to the new one.
  An admin also gives a fresh two-factor code. Then 7 days with no change of one's own.
- With a one-time link a building admin makes for someone who lost the address: a code
  to the new address only. It works during the 7 days. For an admin's account, only the
  system admin makes the link (``python -m app.cli email-link``).

Either way, the new address is proven by its code before anything says it has an
account; then every session ends, both addresses get an email, and the audit log notes
the change without the addresses. Supabase sees only the new alias.
"""

import hashlib
import logging
import secrets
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
from app.models import Profile, Role
from app.models.enums import MemberRole, MemberStatus
from app.security.runtime import get_email_hasher
from app.services import attempts, audit, join_requests, mail_budget, security_events
from app.services.accounts import alias_of, clean_email, find_profile
from app.timeslots import utc_now

log = logging.getLogger(__name__)

LOCK = timedelta(days=7)  # no change of one's own for a week after a change
LINK_LIFETIME = timedelta(hours=24)
OLD = "email-change-old"  # the codes' purposes: never a join code, nor each other
NEW = "email-change-new"


# --- the rules -------------------------------------------------------------------------


def locked_until(profile: Profile, now: datetime) -> datetime | None:
    """When the person may change the address again, or None if they may now."""
    if profile.email_changed_at is None:
        return None
    until = profile.email_changed_at + LOCK
    return until if until > now else None


def new_address(raw: str, profile: Profile | None = None) -> str:
    """The cleaned new address: 422 INVALID_EMAIL, or SAME_EMAIL for the profile's own.

    The link's page passes no profile: whoever holds a link mustn't learn the account's
    address by guessing it. There the same address is refused only after its code.
    """
    email = clean_email(raw)
    if email is None:
        raise ApiError(422, "INVALID_EMAIL")
    if profile is not None and email == clean_email(profile.email):
        raise ApiError(422, "SAME_EMAIL")
    return email


def check_unlocked(profile: Profile, now: datetime) -> None:
    if locked_until(profile, now) is not None:
        raise ApiError(409, "EMAIL_CHANGE_LOCKED")


# --- codes -----------------------------------------------------------------------------


def send_codes(
    db: Session, mailer: Mailer, profile: Profile, email: str, *, old: bool, now: datetime
) -> None:
    """Email the code for the new address, and with ``old`` the one for the current
    address. Says nothing about whether the new address has an account: that waits for
    its code. A failure is only logged; the person can ask again."""
    messages = [(email, render("email_change_new", code=join_requests.email_code(email, now, NEW)))]
    if old:
        current = profile.email
        code = join_requests.email_code(current, now, OLD)
        messages.insert(0, (current, render("email_change_old", code=code)))
    db.rollback()  # no transaction held open across the SMTP calls
    for address, message in messages:
        if not mail_budget.spend(db, mail_budget.AUTH, now):
            log.error("email change code: the day's email budget is used up")
            return
        try:
            mailer.send(address, message)
        except Exception as error:
            log.warning("email change code failed (%s)", failure(error))


def check_codes(
    db: Session,
    profile: Profile,
    email: str,
    *,
    old_code: str | None,
    new_code: str,
    hits: list[tuple[attempts.Limit, str]],
    now: datetime,
) -> None:
    """400 INVALID_LINK unless the codes match. Wrong codes count against ``hits`` and
    the account's own limit."""
    hits = [*hits, (attempts.EMAIL_CODE_USER, attempts.user_key(profile.user_id))]
    with attempts.counted(db, hits, now, "INVALID_LINK"):
        right = join_requests.code_matches(email, new_code, now, NEW)
        if old_code is not None:
            right = join_requests.code_matches(profile.email, old_code, now, OLD) and right
        if not right:
            raise ApiError(400, "INVALID_LINK")
    db.commit()  # the hits given back stay given back, whatever the change answers


# --- the building admin's link ---------------------------------------------------------


def _hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def link_url(token: str) -> str:
    """The token is in the fragment, so it never reaches a server log."""
    return get_settings().app_base_url.rstrip("/") + "/email-change#" + token


def is_admin(db: Session, profile: Profile) -> bool:
    building_admin = db.scalar(
        sa.select(
            sa.exists().where(
                Role.user_id == profile.user_id,
                Role.role == MemberRole.BUILDING_ADMIN,
                Role.status != MemberStatus.LEFT,
            )
        )
    )
    return profile.is_system_admin or bool(building_admin)


def make_link(
    db: Session,
    profile: Profile,
    *,
    building_id: uuid.UUID | None,
    actor_id: uuid.UUID | None,
    now: datetime,
) -> tuple[str, datetime]:
    """A new one-time link, which cancels the one before. Returns its URL and its end."""
    token = secrets.token_urlsafe(32)
    expires_at = now + LINK_LIFETIME
    profile.email_link_hash = _hash(token)
    profile.email_link_expires_at = expires_at
    audit.record(
        db,
        action="profile.email_link",
        entity="profile",
        entity_id=profile.user_id,
        building_id=building_id,
        actor_id=actor_id,
    )
    return link_url(token), expires_at


def profile_for_link(
    db: Session, token: str, address: str, now: datetime, *, for_update: bool = False
) -> Profile:
    """The link's account, or 400 INVALID_LINK. Wrong links count per address."""
    with attempts.counted(db, [(attempts.EMAIL_LINK_ADDRESS, address)], now, "INVALID_LINK"):
        query = sa.select(Profile).where(Profile.email_link_hash == _hash(token))
        if for_update:
            query = query.with_for_update()
        profile = db.scalar(query)
        if profile is None or not _unexpired(profile, now):
            raise ApiError(400, "INVALID_LINK")
    return profile


def _unexpired(profile: Profile, now: datetime) -> bool:
    return profile.email_link_expires_at is not None and profile.email_link_expires_at > now


# --- the change ------------------------------------------------------------------------


@dataclass(frozen=True)
class Changed:
    old: str
    new: str


def apply(
    db: Session,
    gotrue: GoTrueClient,
    profile: Profile,
    email: str,
    *,
    token: str | None = None,
    now: datetime,
) -> Changed:
    """Change the address and end every session. Commits. With ``token``, through the
    building admin's link, which must still be the account's; without, the person's own
    change, which the 7 days must allow.

    409 EMAIL_TAKEN if another account has the address, 422 SAME_EMAIL if this one
    does. Supabase gets the new alias
    before the commit, and the old one back if the commit fails.
    """
    db.refresh(profile, with_for_update=True)  # the profile comes first (app/services/locking)
    if token is None:
        check_unlocked(profile, now)  # again, under the lock: two changes at once
    elif profile.email_link_hash != _hash(token) or not _unexpired(profile, now):
        raise ApiError(400, "INVALID_LINK")  # used or replaced meanwhile
    via = "self" if token is None else "admin_link"
    holder = find_profile(db, email)
    if holder is not None:
        if holder.user_id == profile.user_id:
            raise ApiError(422, "SAME_EMAIL")
        raise ApiError(409, "EMAIL_TAKEN")
    old_email = profile.email
    old_alias = alias_of(profile)
    profile.email = email
    profile.email_hash = get_email_hasher().hash(email)
    profile.email_changed_at = now
    profile.email_link_hash = None
    profile.email_link_expires_at = None
    # The real clock, not Now: it is compared with the tokens' times (app/auth/access).
    profile.sessions_ended_at = utc_now()
    profile.push_subscriptions = None
    try:
        db.flush()
    except IntegrityError:  # the address was taken meanwhile
        db.rollback()
        raise ApiError(409, "EMAIL_TAKEN") from None
    audit.record(
        db,
        action="profile.email_change",
        entity="profile",
        entity_id=profile.user_id,
        actor_id=profile.user_id,
        change={"via": via},
    )
    security_events.record(
        db, security_events.EMAIL_CHANGED, now, user_id=profile.user_id, detail={"via": via}
    )
    new_alias = alias_of(profile)
    try:
        gotrue.admin_set_email(profile.user_id, new_alias)
    except (AuthServiceError, AuthServiceUnavailable) as error:
        db.rollback()
        log.warning("email change: auth service refused the alias (%s)", type(error).__name__)
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            gotrue.admin_set_email(profile.user_id, old_alias)
        except Exception as error:  # the person can't log in until it is fixed by hand
            log.error("email change: could not put the old alias back (%s)", type(error).__name__)
        raise
    return Changed(old=old_email, new=email)


def tell_both(db: Session, mailer: Mailer, changed: Changed, now: datetime) -> None:
    """After the commit: a notice to each address. Never fails the change."""
    login = get_settings().app_base_url.rstrip("/") + "/login"
    notices = [
        (changed.old, render("email_changed_old")),
        (changed.new, render("email_changed_new", link=login)),
    ]
    for address, message in notices:
        if not mail_budget.spend(db, mail_budget.AUTH, now):
            log.error("email change notice: the day's email budget is used up")
            return
        try:
            mailer.send(address, message)
        except Exception as error:
            log.warning("email change notice failed (%s)", failure(error))
