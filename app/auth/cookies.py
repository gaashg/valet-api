# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The session in httpOnly cookies, for the web app (design 6.2, open issue 28 row 3).

A client that sends `X-Session: cookie` gets its session in two cookies that the page's
scripts can't read, and answers that carry no tokens. Any other client (the API docs,
scripts, tests) gets the tokens in the answer and no cookies, as before.

The browser reaches the API only through the web app's `/api` rewrite, so the cookies
belong to the web app's origin. SameSite=Strict keeps them off requests that another
site starts; the Fetch Metadata check below is a second lock.
"""

from fastapi import Request, Response

from app.auth.gotrue import AuthSession
from app.config import get_settings
from app.timeslots import utc_now

MODE_HEADER = "X-Session"
ACCESS_COOKIE = "valet_access"
REFRESH_COOKIE = "valet_refresh"
ACCESS_PATH = "/api"
# Only the refresh route ever receives the refresh token.
REFRESH_PATH = "/api/auth/refresh"
# A phone that doesn't open the app for 30 days logs in again. Each refresh renews it.
REFRESH_MAX_AGE = 30 * 24 * 60 * 60


def wants_cookies(request: Request) -> bool:
    return request.headers.get(MODE_HEADER, "").strip().lower() == "cookie"


def same_origin(request: Request) -> bool:
    """Whether a cookie may count for this request: not one that another site started.

    Browsers say where a request came from in Sec-Fetch-Site. Without the header (an
    older browser, or not a browser), SameSite alone decides.
    """
    return request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none")


def cookie(request: Request, name: str) -> str | None:
    value = request.cookies.get(name)
    return value if value and same_origin(request) else None


def _secure() -> bool:
    # Production requires an https APP_BASE_URL (app/config.py). Local development and
    # the e2e tests serve the web app over http, where a Secure cookie isn't kept.
    return get_settings().app_base_url.startswith("https://")


def set_session(response: Response, session: AuthSession) -> None:
    secure = _secure()
    lifetime = max(session.expires_at - int(utc_now().timestamp()), 0)
    response.set_cookie(
        ACCESS_COOKIE,
        session.access_token,
        max_age=lifetime,
        path=ACCESS_PATH,
        secure=secure,
        httponly=True,
        samesite="strict",
    )
    response.set_cookie(
        REFRESH_COOKIE,
        session.refresh_token,
        max_age=REFRESH_MAX_AGE,
        path=REFRESH_PATH,
        secure=secure,
        httponly=True,
        samesite="strict",
    )


def clear_session(response: Response) -> None:
    secure = _secure()
    for name, path in ((ACCESS_COOKIE, ACCESS_PATH), (REFRESH_COOKIE, REFRESH_PATH)):
        response.delete_cookie(name, path=path, secure=secure, httponly=True, samesite="strict")
