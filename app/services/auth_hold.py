# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A pause on sign-ins while Supabase Auth is rate-limiting us (CR-3).

Supabase counts every sign-in from our server together. While it answers 429, a known
email would get 429 from login and an unknown one 401, which tells them apart. So after
Supabase's 429, login and verify-with-a-code answer 429 for every email, without calling
Supabase, until the pause ends: Supabase's ``Retry-After`` when it sends one, otherwise
a minute.

The pause is one row in ``system_settings``: ``value`` is its length in seconds and
``updated_at`` is when it started. It is written in its own short transaction, because
the caller's transaction is rolled back when the request answers 429.

A pause that starts writes a security event, and the tick tells the system admin (open
issue 10): if it happens often, Supabase's limits need raising.
"""

from datetime import datetime, timedelta

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import SystemSetting
from app.services import security_events

HOLD_KEY = "auth_hold"
DEFAULT_SECONDS = 60
MAX_SECONDS = 15 * 60  # a strange Retry-After must not lock everyone out for long


def held(db: Session, now: datetime) -> bool:
    row = db.get(SystemSetting, HOLD_KEY)
    return row is not None and now < row.updated_at + timedelta(seconds=row.value)


def hold(db: Session, now: datetime, retry_after: int | None) -> None:
    seconds = min(max(retry_after or DEFAULT_SECONDS, 1), MAX_SECONDS)
    with Session(db.get_bind()) as own:
        if not held(own, now):  # not each request that was already on its way
            detail = {"seconds": seconds}
            security_events.record(own, security_events.AUTH_HOLD, now, detail=detail)
        own.execute(
            insert(SystemSetting)
            .values(key=HOLD_KEY, value=seconds, updated_at=now)
            .on_conflict_do_update(
                index_elements=["key"], set_={"value": seconds, "updated_at": now}
            )
        )
        own.commit()
