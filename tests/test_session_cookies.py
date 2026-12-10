# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The session cookies are Secure wherever the web app is served over https."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import Response

from app.auth import cookies
from app.auth.gotrue import AuthSession


@pytest.mark.parametrize(
    ("origin", "secure"), [("https://app.example", True), ("http://localhost:3000", False)]
)
def test_secure_follows_the_web_app(
    monkeypatch: pytest.MonkeyPatch, origin: str, secure: bool
) -> None:
    monkeypatch.setattr(cookies, "get_settings", lambda: SimpleNamespace(app_base_url=origin))
    session = AuthSession("access", "refresh", 2**40, uuid.uuid4(), ())
    response = Response()
    cookies.set_session(response, session)
    cookies.clear_session(response)
    lines = [
        value.decode().lower() for name, value in response.raw_headers if name == b"set-cookie"
    ]
    assert len(lines) == 4
    assert all(("; secure" in line) == secure for line in lines)
