# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The database against Supabase's free 500 MB (design review DR-14).

The system admin's screen shows the size and the five largest tables, from every schema:
Supabase's own (auth, storage, cron) count against the quota too. From 60% of it, the
tick tells the system admins once a day, in the daytime, while the size stays above.
"""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.services import notifications
from app.timeslots import DEFAULT_TIMEZONE

MB = 1024 * 1024
LIMIT = 500 * MB  # Supabase free: 500 MB per project
ALERT_SHARE = 0.6
ALERT_FROM_HOUR = 9  # local time: not a push at night
LARGEST = 5
ZONE = ZoneInfo(DEFAULT_TIMEZONE)

# Tables and materialized views, with their indexes and TOAST. Sizes need no grant on the
# table; a table locked for a schema change is skipped after a second, not waited for.
_LARGEST = sa.text(
    """
    SELECT n.nspname, c.relname, pg_total_relation_size(c.oid) AS bytes
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'm')
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg\\_toast%'
    ORDER BY bytes DESC NULLS LAST, n.nspname, c.relname
    LIMIT :n
    """
)


@dataclass(frozen=True)
class TableSize:
    name: str  # "bookings", or "<schema>.<table>" outside public
    bytes: int


def database_bytes(db: Session) -> int:
    return int(db.scalar(sa.text("SELECT pg_database_size(current_database())")) or 0)


def alert_bytes() -> int:
    return int(LIMIT * ALERT_SHARE)


def largest_tables(db: Session, n: int = LARGEST) -> list[TableSize] | None:
    """The n largest tables, or None when the catalog couldn't be read in time."""
    try:
        with db.begin_nested():
            db.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
            rows = db.execute(_LARGEST, {"n": n}).all()
    except sa.exc.DBAPIError:
        return None
    return [
        TableSize(name if schema == "public" else f"{schema}.{name}", int(size or 0))
        for schema, name, size in rows
    ]


def check(db: Session, now: datetime) -> int:
    """Tell the system admins when the database passed the alert share: once a local day,
    from 09:00. Returns 1 when it is above, else 0. The tick sends the notification."""
    used = database_bytes(db)
    if used < alert_bytes():
        return 0
    if now.astimezone(ZONE).hour >= ALERT_FROM_HOUR:
        content = {
            "used": round(used / MB),
            "limit": round(LIMIT / MB),
            "percent": round(100 * used / LIMIT),
        }
        notifications.notify_system_admins(db, "database_size", content, now, daily=True)
        db.commit()
    return 1
