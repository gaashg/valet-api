# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Writes a security event for every refused or wrong request (design review DR-8).

``watch`` is a dependency of the whole API router, so it sees each ``ApiError`` a route
or a dependency raises, before the error handler answers. The access layer puts the
caller's id (and building) on ``request.state`` once it knows them. What is written is
decided in ``app/services/security_events.py``; this only catches.
"""

import logging
import uuid
from collections.abc import Iterator

from fastapi import Request
from starlette.routing import Route

from app.api.prefix import API_PREFIX
from app.auth.access import DbSession
from app.errors import ApiError
from app.services import security_events as events
from app.timeslots import Now

log = logging.getLogger(__name__)


def watch(request: Request, db: DbSession, now: Now) -> Iterator[None]:
    try:
        yield
    except ApiError as error:
        _record(request, db, error, now)
        raise


def _record(request: Request, db: DbSession, error: ApiError, now: Now) -> None:
    kind = events.WRONG_GUESSES.get(error.code)
    repeated = kind is None
    if kind is None:
        kind = {403: events.FORBIDDEN, 429: events.RATE_LIMITED}.get(error.status_code)
    if kind is None:
        return
    path = _template(request)
    user_id: uuid.UUID | None = getattr(request.state, "user_id", None)
    try:
        db.rollback()  # the route's own work is not saved on an error anyway
        events.record(
            db,
            kind,
            now,
            user_id=user_id,
            building_id=getattr(request.state, "building_id", None),
            detail={"route": path, "code": error.code},
            dedupe=f"{user_id or '-'}:{path}" if repeated else None,
        )
        db.commit()
    except Exception as failure:  # the answer matters more than the record
        db.rollback()
        log.warning("could not record a security event (%s)", type(failure).__name__)


def _template(request: Request) -> str | None:
    """The route's template, such as /api/bookings/{booking_id}: never the ids in it.

    A route's path is relative to the API router (FastAPI keeps an included router
    nested), so the API's prefix goes first. ``watch`` sits only on that router.
    """
    route = request.scope.get("route")
    if not isinstance(route, Route):
        return None
    path = route.path
    return path if path.startswith(API_PREFIX + "/") else API_PREFIX + path
