# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Security headers on every response, and a per-address limit on every route (design 6.2).

A plain ASGI middleware, so streaming and background tasks behave as without it. It is
the outermost one, so it also turns a failure nothing else caught into the JSON 500 of
the error model, with the same headers (CR-14).
"""

import logging
import traceback

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.errors import ApiError
from app.ratelimit import ALL_REQUESTS, client_address

log = logging.getLogger(__name__)

HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "Cross-Origin-Resource-Policy": "same-origin",
}
# JSON only: nothing in a response may load, run or be framed.
API_CSP = "default-src 'none'; frame-ancestors 'none'"
# The interactive docs load Swagger UI from a CDN, so they keep the framework's defaults.
DOCS_PREFIX = "/api/docs"
# Server-to-server routes (the tick, the email hook, Telegram) carry a secret or a
# signature, and come from a few shared addresses.
UNLIMITED_PREFIXES = ("/api/internal/", "/api/health")


def _headers(path: str) -> dict[str, str]:
    if path.startswith(DOCS_PREFIX):
        return HEADERS
    return {**HEADERS, "Content-Security-Policy": API_CSP, "Cache-Control": "no-store"}


class SecurityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]
        extra = _headers(path)

        if not path.startswith(UNLIMITED_PREFIXES) and not ALL_REQUESTS.hit(
            client_address(Request(scope))
        ):
            error = ApiError(429, "RATE_LIMITED")
            retry = str(int(ALL_REQUESTS.window))
            response = JSONResponse(
                error.body().model_dump(), status_code=429, headers={**extra, "Retry-After": retry}
            )
            await response(scope, receive, send)
            return

        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in extra.items():
                    if name not in headers:  # a route's own value wins (e.g. Cache-Control)
                        headers[name] = value
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as error:  # not BaseException: cancellation goes through
            _log_failure(error)
            if started:
                raise  # too late for another answer; the server closes the connection
            body = ApiError(500, "INTERNAL_ERROR").body().model_dump()
            await JSONResponse(body, status_code=500, headers=extra)(scope, receive, send)


def _log_failure(error: Exception) -> None:
    """The exception types and the stack frames: file, line and function only.

    Never the message, the path or a source line. A message can quote values (psycopg
    puts row data in its errors), and a path can hold a guest link's token.
    """
    kinds = [type(error).__name__]
    cause = error.__cause__ or error.__context__
    if cause is not None:
        kinds.append(type(cause).__name__)
    frames = "\n".join(
        f"  {f.filename}:{f.lineno} in {f.name}" for f in traceback.extract_tb(error.__traceback__)
    )
    log.error("unhandled %s\n%s", " from ".join(kinds), frames)
