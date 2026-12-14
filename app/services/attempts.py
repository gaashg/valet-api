# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Limits on auth attempts and searches, counted in the database (design 6.2).

Supabase Auth limits requests per address, but every request reaches it from this
server, so its limits can't tell one person from another. These limits do:

- Failed logins and failed email codes, per email and per address.
- Failed two-factor codes, per user.
- Auth emails (signup, resend, magic link, reset), per email and per address. Every
  request counts, whether the account exists or not, so a limit never tells.
- Searches, per user (design review DR-1): mapping when a spot is free takes many
  searches. Every search counts.

Counts live in ``rate_hits``, so they hold across server instances. Keys are keyed
hashes (``EmailHasher.rate_key``): no email or address is stored. The daily retention
job deletes hits older than a day.

An attempt is counted before it runs (``take``), so parallel requests can't all pass the
check before any of them is counted. Only a wrong guess keeps its hit (``counted``): a
success, or an answer that says nothing about the password or code, gives it back.
"""

import hashlib
import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import RateHit
from app.security.runtime import get_email_hasher
from app.services.accounts import clean_email

log = logging.getLogger(__name__)

KEEP = timedelta(days=1)  # longer than any window below


@dataclass(frozen=True)
class Limit:
    bucket: str
    limit: int
    window: timedelta


# Ten wrong passwords or codes in 15 minutes is a guess, not a typo. Magic links still work.
LOGIN_EMAIL = Limit("login:email", 10, timedelta(minutes=15))
# Generous: neighbours may share an address (see docs/open-issues.md, issue 9).
LOGIN_ADDRESS = Limit("login:address", 50, timedelta(minutes=15))
MFA_USER = Limit("mfa:user", 10, timedelta(minutes=15))
MAIL_EMAIL = Limit("mail:email", 5, timedelta(hours=1))
MAIL_EMAIL_DAY = Limit("mail:email:day", 10, timedelta(days=1))  # on top of the hourly 5
MAIL_ADDRESS = Limit("mail:address", 20, timedelta(hours=1))
# Wrong building codes per person. A code shows the building's name and spot numbers,
# and 8 characters can be guessed only with many tries.
JOIN_USER = Limit("join:user", 10, timedelta(hours=1))
# A join request with no account (open issue 13): wrong building codes per address, and
# wrong email codes per email and per address. 5 tries at a 6-digit code: 1 in 200,000.
JOIN_ADDRESS = Limit("join:address", 20, timedelta(hours=1))
JOIN_CODE_EMAIL = Limit("join-code:email", 5, timedelta(hours=1))
JOIN_CODE_ADDRESS = Limit("join-code:address", 30, timedelta(hours=1))
# Changing the email address (decision 30): wrong codes per account, and wrong admin links
# per address. Two 6-digit codes, 5 tries an hour: no better than a join code.
EMAIL_CODE_USER = Limit("email-code:user", 5, timedelta(hours=1))
EMAIL_LINK_ADDRESS = Limit("email-link:address", 20, timedelta(hours=1))
# Searches per user (DR-1). The home screen asks /search/count every 60 s instead, with
# its own limit: two open tabs fit in it. Each hit is a security event and an alert.
SEARCH_USER = Limit("search:user", 120, timedelta(hours=1))
SEARCH_USER_DAY = Limit("search:user:day", 600, timedelta(days=1))
COUNT_USER = Limit("search-count:user", 120, timedelta(hours=1))
# "Download my data" (DR-12): the fastest way to take everything from a stolen account.
EXPORT_USER = Limit("export:user", 3, timedelta(days=1))


def user_key(user_id: object) -> str:
    return f"user:{user_id}"


def email_key(email: str) -> str:
    """Count by the cleaned email, so "Dana@X.org " and "dana@x.org" are one."""
    return "email:" + (clean_email(email) or email.strip().lower())


def _key(value: str) -> bytes:
    return get_email_hasher().rate_key(value)


def retry_after(db: Session, limit: Limit, value: str, now: datetime) -> int | None:
    """Seconds until one more attempt is allowed, or None if it is allowed now."""
    # The limit-th newest hit in the window: when it ages out, the count drops below.
    oldest_counted = db.scalar(
        sa.select(RateHit.at)
        .where(
            RateHit.bucket == limit.bucket,
            RateHit.key == _key(value),
            RateHit.at > now - limit.window,
        )
        .order_by(RateHit.at.desc())
        .offset(limit.limit - 1)
        .limit(1)
    )
    if oldest_counted is None:
        return None
    return max(1, math.ceil((oldest_counted + limit.window - now).total_seconds()))


def _lock_id(bucket: str, key: bytes) -> int:
    """A 64-bit advisory lock id for one counter. A collision only serializes two keys."""
    digest = hashlib.blake2b(bucket.encode() + b"\0" + key, digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def take(db: Session, hits: list[tuple[Limit, str]], now: datetime) -> list[int]:
    """Count one attempt against each limit, before the attempt runs, and commit.

    Raises 429 RATE_LIMITED, counting nothing, if any of the limits is reached. Each
    counter is locked first (a transaction-scoped advisory lock, in a fixed order), so
    parallel requests check one at a time and each sees the hits before it. Returns the
    new hits' ids, for ``give_back``.
    """
    ids, wait = _take(db, hits, now)
    if wait is not None:
        raise ApiError(429, "RATE_LIMITED", headers={"Retry-After": str(wait)})
    return ids


def try_take(db: Session, hits: list[tuple[Limit, str]], now: datetime) -> list[int] | None:
    """Like ``take``, but answers None, counting nothing, instead of raising."""
    ids, wait = _take(db, hits, now)
    return None if wait is not None else ids


def _take(
    db: Session, hits: list[tuple[Limit, str]], now: datetime
) -> tuple[list[int], int | None]:
    """The new hits' ids, or the seconds to wait if a limit is reached."""
    if not hits:
        return [], None
    keyed = [(limit, _key(value)) for limit, value in hits]
    for lock_id in sorted({_lock_id(limit.bucket, key) for limit, key in keyed}):
        db.execute(sa.select(sa.func.pg_advisory_xact_lock(lock_id)))
    waits = [w for limit, value in hits if (w := retry_after(db, limit, value, now)) is not None]
    if waits:
        db.rollback()  # releases the locks
        return [], max(waits)
    rows = [RateHit(bucket=limit.bucket, key=key, at=now) for limit, key in keyed]
    db.add_all(rows)
    db.flush()
    ids = [row.id for row in rows]
    db.commit()
    return ids, None


def give_back(db: Session, ids: list[int]) -> None:
    """Uncount this request's own hits, and only them. The caller commits."""
    if ids:
        db.execute(sa.delete(RateHit).where(RateHit.id.in_(ids)))


@contextmanager
def counted(
    db: Session, hits: list[tuple[Limit, str]], now: datetime, wrong: str
) -> Iterator[None]:
    """Run an attempt that counts against the limits only if it is a wrong guess.

    The hits are taken before the attempt. The attempt raises ``ApiError`` with the code
    ``wrong`` for a wrong guess, which keeps them. Any other end gives them back: on
    success inside the caller's transaction (the caller commits), and on any other error
    at once. An auth service that is down or busy must not use up a person's tries.
    """
    ids = take(db, hits, now)
    try:
        yield
    except ApiError as error:
        db.rollback()  # the hits are committed; don't hold a transaction into the answer
        if error.code != wrong:
            _give_back_now(db, ids)
        raise
    except Exception:
        db.rollback()
        _give_back_now(db, ids)
        raise
    give_back(db, ids)


def _give_back_now(db: Session, ids: list[int]) -> None:
    try:
        give_back(db, ids)
        db.commit()
    except Exception as error:  # the original error matters more; the hits age out
        db.rollback()
        log.warning("could not give back an attempt (%s)", type(error).__name__)


def purge(db: Session, now: datetime) -> int:
    """Delete hits older than any window. The caller commits."""
    return db.execute(sa.delete(RateHit).where(RateHit.at < now - KEEP)).rowcount
