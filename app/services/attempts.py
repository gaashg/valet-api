# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Limits on auth attempts, counted in the database (design 6.2, "account theft").

Supabase Auth limits requests per address, but every request reaches it from this
server, so its limits can't tell one person from another. These limits do:

- Failed logins and failed email codes, per email and per address.
- Failed two-factor codes, per user.
- Auth emails (signup, resend, magic link, reset), per email and per address. Every
  request counts, whether the account exists or not, so a limit never tells.

Counts live in ``rate_hits``, so they hold across server instances. Keys are keyed
hashes (``EmailHasher.rate_key``): no email or address is stored. The daily retention
job deletes hits older than a day.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import RateHit
from app.security.runtime import get_email_hasher
from app.services.accounts import clean_email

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
MAIL_ADDRESS = Limit("mail:address", 20, timedelta(hours=1))
# Wrong building codes per person. A code shows the building's name and spot numbers,
# and 8 characters can be guessed only with many tries.
JOIN_USER = Limit("join:user", 10, timedelta(hours=1))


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


def check(db: Session, checks: list[tuple[Limit, str]], now: datetime) -> None:
    """Raise 429 RATE_LIMITED if any of the limits is reached."""
    waits = [w for limit, value in checks if (w := retry_after(db, limit, value, now)) is not None]
    if waits:
        raise ApiError(429, "RATE_LIMITED", headers={"Retry-After": str(max(waits))})


def record(db: Session, hits: list[tuple[Limit, str]], now: datetime) -> None:
    """Count one attempt against each limit, and commit, so a failing request keeps it."""
    db.add_all(RateHit(bucket=limit.bucket, key=_key(value), at=now) for limit, value in hits)
    db.commit()


def clear(db: Session, limit: Limit, value: str) -> None:
    """Forget the failures after a success (the caller commits)."""
    db.execute(sa.delete(RateHit).where(RateHit.bucket == limit.bucket, RateHit.key == _key(value)))


def purge(db: Session, now: datetime) -> int:
    """Delete hits older than any window. The caller commits."""
    return db.execute(sa.delete(RateHit).where(RateHit.at < now - KEEP)).rowcount
