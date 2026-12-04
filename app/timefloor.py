# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A time floor for the routes whose speed could tell whether an account exists.

For a known email, the email routes call Supabase, which calls our email hook, which
sends through Gmail; for an unknown one they answer at once. Login and email codes
call Supabase only for a known email. So these routes answer no sooner than a fixed
time (a setting) plus a small random jitter.

- A route starts its floor with ``start_floor`` after its rate-limit check passes. The
  early rejections (422, 429) don't depend on the account, and padding them would only
  make it cheaper to tie up the server.
- The route ends its database transaction before it returns. The wait happens in
  ``TimeFloorMiddleware``, as an async sleep before the answer is sent, so it holds
  neither a worker thread nor a database connection.
- An answer that comes after its floor is logged (the path and the times, nothing about
  the request), so the floor can be raised when the slow path outgrows it.
"""

import asyncio
import logging
import secrets
import time

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

JITTER_MS = 250
_KEY = "time_floor"
_sleep = asyncio.sleep  # tests look at the wait through it


def start_floor(request: Request, seconds: float) -> None:
    """Answer no sooner than ``seconds`` from now, plus a random jitter. 0 is off."""
    if seconds > 0:
        jitter = secrets.randbelow(JITTER_MS + 1) / 1000
        setattr(request.state, _KEY, (time.monotonic(), seconds, jitter))


class TimeFloorMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Request.state writes into this dict, so the route's floor shows up here.
        state: dict = scope.setdefault("state", {})

        async def send_after_floor(message: Message) -> None:
            if message["type"] == "http.response.start" and (floor := state.pop(_KEY, None)):
                await _wait(scope["path"], floor)
            await send(message)

        try:
            await self.app(scope, receive, send_after_floor)
        except Exception:
            # The route failed before answering: SecurityMiddleware answers 500, after
            # the same floor.
            if floor := state.pop(_KEY, None):
                await _wait(scope["path"], floor)
            raise


async def _wait(path: str, floor: tuple[float, float, float]) -> None:
    started, seconds, jitter = floor
    took = time.monotonic() - started
    if took > seconds:
        log.warning("time floor passed: %s took %.2f s, floor %.2f s", path, took, seconds)
    await _sleep(max(0.0, seconds - took) + jitter)
