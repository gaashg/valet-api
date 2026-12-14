# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""An in-memory Supabase Auth, behind httpx.MockTransport.

It knows only the endpoints app.auth.gotrue calls, answers in Supabase's shapes, and
records every request so tests can check what was sent (and what never was).
"""

import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt

from app.auth.gotrue import GoTrueClient
from app.config import get_settings
from tests.auth_helpers import login_amr, make_token

SECRET_KEY = "sb_secret_test"  # matches tests/conftest.py
TOTP_CODE = "123456"
# Supabase Auth answers POST /factors with raw SVG, not a data URI (supabase-js adds the prefix).
QR_SVG = (
    '<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2">'
    '<rect width="2" height="2" style="fill:#000"/></svg>'
)


@dataclass
class FakeUser:
    id: str
    email: str
    password: str | None
    confirmed: bool = False
    factors: list[dict[str, str]] = field(default_factory=list)


@dataclass
class SentEmail:
    """What Supabase would hand to the Send Email hook."""

    type: str
    user_id: str
    token_hash: str
    code: str


@dataclass
class Call:
    method: str
    path: str
    params: dict[str, str]
    headers: httpx.Headers
    body: dict[str, Any]


class FakeGoTrue:
    def __init__(self) -> None:
        self.users: dict[str, FakeUser] = {}
        self.calls: list[Call] = []
        self.emails: list[SentEmail] = []
        self.links: list[SentEmail] = []  # made by generate_link, never sent
        self.refresh_tokens: dict[str, str] = {}
        # A refresh token's session: its "aal" and "amr", which a refresh keeps.
        self.sessions: dict[str, tuple[str, list[dict[str, Any]]]] = {}
        # Path -> (status, body) or (status, body, headers): the next call to that path
        # fails this way.
        self.fail: dict[str, tuple[Any, ...]] = {}
        self.down = False
        # How many seconds ago a new login seems to have happened: an older session
        # than one logged in during the second its sessions end in.
        self.login_age = 0
        base_url = get_settings().supabase_auth_url or ""
        self.prefix = httpx.URL(base_url).path
        self.client = GoTrueClient(
            base_url, SECRET_KEY, transport=httpx.MockTransport(self._handle)
        )

    # --- test helpers ------------------------------------------------------------------

    def user_by_email(self, alias: str) -> FakeUser | None:
        return next((u for u in self.users.values() if u.email == alias), None)

    def last_email(self) -> SentEmail:
        return self.emails[-1]

    def paths(self) -> list[str]:
        return [c.path for c in self.calls]

    # --- transport ---------------------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(self.prefix)
        body = json.loads(request.content) if request.content else {}
        self.calls.append(
            Call(request.method, path, dict(request.url.params), request.headers, body)
        )
        if self.down:
            raise httpx.ConnectTimeout("down", request=request)
        if path in self.fail:
            status, error, *headers = self.fail.pop(path)
            return httpx.Response(status, json=error, headers=headers[0] if headers else None)
        if path.startswith("/admin/users/"):
            route = (request.method, "/admin/users/{id}")
        elif path.startswith("/factors/"):
            route = (request.method, "/factors/{id}/{action}")
        else:
            route = (request.method, path)
        handler = {
            ("POST", "/admin/users"): self._admin_create,
            ("POST", "/admin/generate_link"): self._generate_link,
            ("DELETE", "/admin/users/{id}"): self._admin_delete,
            ("PUT", "/admin/users/{id}"): self._admin_update,
            ("POST", "/resend"): self._resend,
            ("POST", "/otp"): self._otp,
            ("POST", "/recover"): self._recover,
            ("POST", "/token"): self._token,
            ("POST", "/verify"): self._verify,
            ("PUT", "/user"): self._update_user,
            ("GET", "/user"): self._get_user,
            ("POST", "/logout"): self._logout,
            ("POST", "/factors"): self._enroll,
            ("POST", "/factors/{id}/{action}"): self._factor_action,
        }.get(route)
        if handler is None:
            return httpx.Response(404, json={"error_code": "not_found"})
        return handler(request, path, body)

    def _logout(self, request: httpx.Request, *_: object) -> httpx.Response:
        """A global logout revokes every refresh token of the user. A local one would
        revoke only this session's, which the fake doesn't track: it keeps them all."""
        if request.url.params.get("scope") == "global":
            user = self._caller(request)
            self.refresh_tokens = {t: u for t, u in self.refresh_tokens.items() if u != user.id}
        return httpx.Response(204)

    def _error(self, status: int, code: str) -> httpx.Response:
        return httpx.Response(status, json={"code": status, "error_code": code, "msg": code})

    def _need_secret(self, request: httpx.Request) -> None:
        assert request.headers["apikey"] == SECRET_KEY
        assert "authorization" not in request.headers, "secret key must not go in Bearer"

    def _caller(self, request: httpx.Request) -> FakeUser:
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, options={"verify_signature": False})
        return self.users[claims["sub"]]

    def _session(
        self, user: FakeUser, aal: str = "aal1", amr: list[dict[str, Any]] | None = None
    ) -> httpx.Response:
        """A new session (a login), or the next tokens of one: ``amr`` carries its times."""
        refresh = secrets.token_urlsafe(16)
        self.refresh_tokens[refresh] = user.id
        if amr is None:
            amr = login_amr(aal, int(time.time()) - self.login_age)
        self.sessions[refresh] = (aal, amr)
        return httpx.Response(
            200,
            json={
                "access_token": make_token(uuid.UUID(user.id), aal=aal, amr=amr),
                "refresh_token": refresh,
                "token_type": "bearer",
                "expires_in": 3600,
                "expires_at": int(time.time()) + 3600,
                "user": {"id": user.id, "email": user.email, "factors": user.factors},
            },
        )

    def _send(self, kind: str, user: FakeUser) -> None:
        self.emails.append(
            SentEmail(kind, user.id, secrets.token_hex(28), f"{secrets.randbelow(10**6):06d}")
        )

    # --- endpoints ---------------------------------------------------------------------

    def _admin_create(self, request: httpx.Request, _path: str, body: dict[str, Any]):
        self._need_secret(request)
        if self.user_by_email(body["email"]):
            return self._error(422, "email_exists")
        user = FakeUser(body["id"], body["email"], body.get("password"), body["email_confirm"])
        self.users[user.id] = user
        return httpx.Response(200, json={"id": user.id, "email": user.email})

    def _generate_link(self, request: httpx.Request, _path: str, body: dict[str, Any]):
        """Like Supabase: makes a link, and sends nothing. The link verifies like an email's."""
        self._need_secret(request)
        user = self.user_by_email(body["email"])
        if user is None:
            return self._error(404, "user_not_found")
        link = SentEmail(body["type"], user.id, secrets.token_hex(28), "000000")
        self.links.append(link)
        return httpx.Response(200, json={"hashed_token": link.token_hash, "email": user.email})

    def _admin_delete(self, request: httpx.Request, path: str, _body: dict[str, Any]):
        self._need_secret(request)
        self.users.pop(path.rsplit("/", 1)[1], None)
        return httpx.Response(200, json={})

    def _admin_update(self, request: httpx.Request, path: str, body: dict[str, Any]):
        self._need_secret(request)
        user = self.users.get(path.rsplit("/", 1)[1])
        if user is None:
            return self._error(404, "user_not_found")
        if "email" in body:
            other = self.user_by_email(body["email"])
            if other is not None and other is not user:
                return self._error(422, "email_exists")
            user.email = body["email"]
        if body.get("email_confirm"):
            user.confirmed = True
        return httpx.Response(200, json={"id": user.id, "email": user.email})

    def _resend(self, _request: httpx.Request, _path: str, body: dict[str, Any]):
        user = self.user_by_email(body["email"])
        if user is not None and not user.confirmed:
            self._send("signup", user)
        return httpx.Response(200, json={})

    def _otp(self, _request: httpx.Request, _path: str, body: dict[str, Any]):
        assert body["create_user"] is False
        user = self.user_by_email(body["email"])
        if user is None:
            return self._error(422, "otp_disabled")
        self._send("magiclink" if user.confirmed else "signup", user)
        return httpx.Response(200, json={})

    def _recover(self, _request: httpx.Request, _path: str, body: dict[str, Any]):
        user = self.user_by_email(body["email"])
        if user is not None:
            self._send("recovery", user)
        return httpx.Response(200, json={})

    def _token(self, request: httpx.Request, _path: str, body: dict[str, Any]):
        grant = request.url.params["grant_type"]
        if grant == "refresh_token":
            user_id = self.refresh_tokens.pop(body["refresh_token"], None)
            if user_id is None:
                return self._error(400, "refresh_token_not_found")
            aal, amr = self.sessions.pop(body["refresh_token"])
            return self._session(self.users[user_id], aal, amr)
        user = self.user_by_email(body["email"])
        if user is None or user.password is None or user.password != body["password"]:
            return self._error(400, "invalid_credentials")
        if not user.confirmed:
            return self._error(400, "email_not_confirmed")
        return self._session(user)

    def _verify(self, _request: httpx.Request, _path: str, body: dict[str, Any]):
        if "token_hash" in body:
            match = [e for e in self.emails + self.links if e.token_hash == body["token_hash"]]
        else:
            user = self.user_by_email(body["email"])
            match = [
                e for e in self.emails if user and e.user_id == user.id and e.code == body["token"]
            ]
        if not match or (match[0].type != body["type"] and body["type"] != "email"):
            return self._error(403, "otp_expired")
        (self.links if match[0] in self.links else self.emails).remove(match[0])
        user = self.users[match[0].user_id]
        user.confirmed = True
        return self._session(user)

    def _get_user(self, request: httpx.Request, _path: str, _body: dict[str, Any]):
        user = self._caller(request)
        return httpx.Response(200, json={"id": user.id, "factors": user.factors})

    def _update_user(self, request: httpx.Request, _path: str, body: dict[str, Any]):
        user = self._caller(request)
        if body["password"] == user.password:
            return self._error(422, "same_password")
        user.password = body["password"]
        return httpx.Response(200, json={"id": user.id})

    def _enroll(self, request: httpx.Request, _path: str, body: dict[str, Any]):
        user = self._caller(request)
        assert body["factor_type"] == "totp"
        factor = {"id": str(uuid.uuid4()), "factor_type": "totp", "status": "unverified"}
        user.factors.append(factor)
        totp = {"qr_code": QR_SVG, "secret": "ABC", "uri": "otpauth://x"}
        return httpx.Response(200, json={"id": factor["id"], "type": "totp", "totp": totp})

    def _factor_action(self, request: httpx.Request, path: str, body: dict[str, Any]):
        user = self._caller(request)
        _, _, factor_id, action = path.split("/")
        factor = next(f for f in user.factors if f["id"] == factor_id)
        if action == "challenge":
            return httpx.Response(200, json={"id": str(uuid.uuid4()), "type": "totp"})
        if body["code"] != TOTP_CODE:
            return self._error(422, "mfa_verification_failed")
        factor["status"] = "verified"
        # The same session, with the code's time replaced, as Supabase does.
        token = request.headers["authorization"].removeprefix("Bearer ")
        amr = jwt.decode(token, options={"verify_signature": False}).get("amr") or []
        code = {"method": "totp", "timestamp": int(time.time())}
        return self._session(user, "aal2", [code, *(e for e in amr if e["method"] != "totp")])
