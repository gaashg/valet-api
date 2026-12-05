# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The day's email budget (CR-21).

Every email leaves through one Gmail account, which takes 500 recipients a day (design
4.1). Without a total, anyone could use it up, with auth emails to many addresses or an
admin's messages, and then nobody gets a sign-in or reset email for up to a day.

Each email counts one hit in ``rate_hits`` (bucket ``mail:global``) before it is sent,
through ``attempts.try_take``, so parallel senders can't pass the limit together:

- Auth emails (the Send Email hook) may use up to 450 in 24 hours.
- Every other email stops at 350, keeping 100 for auth emails.
- Invite emails also stop at 30 a building.

An email over the budget isn't sent: the hook answers Supabase with an error, a
notification records ``"email": "skipped"`` (final, no retry), and an invite answers
that it wasn't emailed.

The hit is committed in its own short transaction, on its own connection: the caller's
transaction may hold row locks while it sends, and the counter must not wait for them.
"""

import uuid
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import RateHit
from app.services import attempts
from app.services.attempts import Limit

WINDOW = timedelta(hours=24)
AUTH = Limit("mail:global", 450, WINDOW)
OTHER = Limit("mail:global", 350, WINDOW)  # the same counter: the rest is for auth emails
INVITES = Limit("mail:invite", 30, WINDOW)  # per building
_ALL = "all"


def spend(db: Session, limit: Limit, now: datetime) -> bool:
    """Count one email. False if the budget is used up: then don't send it."""
    return _spend(db, [(limit, _ALL)], now)


def spend_invite(db: Session, building_id: uuid.UUID, now: datetime) -> bool:
    """Count one invite email, against the day's budget and the building's."""
    return _spend(db, [(OTHER, _ALL), (INVITES, f"building:{building_id}")], now)


def _spend(db: Session, hits: list[tuple[Limit, str]], now: datetime) -> bool:
    with Session(db.get_bind()) as own:
        return attempts.try_take(own, hits, now) is not None


def counted(db: Session, now: datetime) -> int:
    """Emails counted in the last 24 hours, auth emails included."""
    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(RateHit)
            .where(RateHit.bucket == AUTH.bucket, RateHit.at > now - WINDOW)
        )
        or 0
    )
