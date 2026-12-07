# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Every route answers 503 MAINTENANCE while the database is behind the code (DR-9).

A deploy can go live before its migration has run. The code knows the revision it needs
(``SCHEMA_HEAD``). The first request reads ``alembic_version``; while the database is
behind, requests read it again at most once a minute. Once it passes, this process never
reads it again. A database ahead of the code (a rolled-back deploy) passes: migrations
are backward compatible. ``/api/health`` is outside the gate and reports what it found.

When the gate can't tell (no connection, or no permission to read ``alembic_version``),
it lets the request through, to succeed or fail on its own: a wrong 503 would lock
everyone out. The app's database role needs SELECT on ``alembic_version``.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from fastapi import Request
from psycopg import errors as pg_errors

from app.auth.access import DbSession
from app.errors import ApiError
from app.timeslots import Now

# The newest migration in migrations/versions/. tests/db/test_schema_gate.py checks it.
SCHEMA_HEAD = "0014"
RECHECK = timedelta(minutes=1)


@dataclass
class SchemaState:
    ready: bool = False
    behind: bool = False
    checked_at: datetime | None = None


def schema_gate(request: Request, db: DbSession, now: Now) -> None:
    state: SchemaState = request.app.state.schema
    if state.ready:
        return
    if state.checked_at is None or now - state.checked_at >= RECHECK:
        current = _is_current(db)
        if current is not None:
            state.ready, state.behind, state.checked_at = current, not current, now
    if state.behind:
        raise ApiError(503, "MAINTENANCE")


def _is_current(db: DbSession) -> bool | None:
    """Whether the database has every migration this code needs; None if unknown."""
    try:
        version = db.scalar(sa.text("SELECT version_num FROM alembic_version"))
    except sa.exc.DBAPIError as error:
        # No alembic_version table: no migration has run. Anything else is unknown.
        return False if isinstance(error.orig, pg_errors.UndefinedTable) else None
    finally:
        db.rollback()  # don't hold a transaction, or a failed one, into the route
    return version is not None and version.isdigit() and int(version) >= int(SCHEMA_HEAD)
