# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A small client for Supabase Auth (GoTrue), used only by the server (design 6.4).

The browser never talks to Supabase. The server calls Supabase Auth with the user's
alias address (``u<hash>@<domain>``), never with the real email.

Headers: the secret key goes only in ``apikey``. ``Authorization: Bearer`` carries a
user's access token, for calls made on that user's behalf. The secret key is not a JWT
and must not go there.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any, Literal
from urllib.parse import quote

import httpx

from app.config import get_settings

TIMEOUT_SECONDS = 4.0

# Email link types that Supabase's verify endpoint accepts.
VerifyType = Literal["signup", "invite", "magiclink", "recovery", "email_change", "email"]
LogoutScope = Literal["local", "global", "others"]


class AuthServiceError(Exception):
    """Supabase Auth answered with an error. ``error_code`` is Supabase's code, if any."""

    def __init__(
        self, status_code: int, error_code: str | None, retry_after: int | None = None
    ) -> None:
        super().__init__(f"{status_code} {error_code}")
        self.status_code = status_code
        self.error_code = error_code
        # Seconds, from a 429's Retry-After header, if Supabase sent one.
        self.retry_after = retry_after


class AuthServiceUnavailable(Exception):
    """Supabase Auth did not answer in time, or answered 5xx."""


@dataclass(frozen=True)
class AuthSession:
    access_token: str
    refresh_token: str
    expires_at: int
    user_id: uuid.UUID
    # Verified two-factor factors of the user; non-empty means "ask for the code".
    verified_factor_ids: tuple[str, ...]

    @classmethod
    def from_response(cls, body: dict[str, Any]) -> "AuthSession":
        user = body.get("user") or {}
        factors = user.get("factors") or []
        expires_at = body.get("expires_at") or int(time.time()) + int(body["expires_in"])
        return cls(
            access_token=body["access_token"],
            refresh_token=body["refresh_token"],
            expires_at=int(expires_at),
            user_id=uuid.UUID(user["id"]),
            verified_factor_ids=tuple(
                f["id"]
                for f in factors
                if f.get("status") == "verified" and f.get("factor_type") == "totp"
            ),
        )


def svg_data_uri(qr_code: str) -> str:
    """Supabase Auth answers with the QR code as raw SVG; supabase-js adds the data: prefix
    itself. An <img> needs the URI, percent-encoded: a "#" in the SVG would end it."""
    if qr_code.startswith("data:"):
        return qr_code
    return "data:image/svg+xml;charset=utf-8," + quote(qr_code, safe="")


@dataclass(frozen=True)
class TotpEnrollment:
    factor_id: str
    qr_code: str  # SVG data URI
    secret: str
    uri: str


class GoTrueClient:
    def __init__(
        self, base_url: str, secret_key: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"apikey": secret_key},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )

    def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        user_token: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {user_token}"} if user_token else None
        try:
            response = self._http.request(method, path, json=json, params=params, headers=headers)
        except httpx.HTTPError:
            raise AuthServiceUnavailable from None
        if response.status_code >= 500:
            raise AuthServiceUnavailable
        if response.status_code >= 400:
            raise AuthServiceError(
                response.status_code, _error_code(response), _retry_after(response)
            )
        return response.json() if response.content else {}

    # --- admin (secret key) ---------------------------------------------------------

    def admin_create_user(
        self, user_id: uuid.UUID, alias: str, password: str | None, *, confirmed: bool = False
    ) -> None:
        """Create a user with our own id, unconfirmed unless the email was already proven
        (an approved join request). Sends no email."""
        body: dict[str, Any] = {"id": str(user_id), "email": alias, "email_confirm": confirmed}
        if password is not None:
            body["password"] = password
        self._call("POST", "/admin/users", json=body)

    def admin_delete_user(self, user_id: uuid.UUID) -> None:
        self._call("DELETE", f"/admin/users/{user_id}")

    def admin_recovery_link(self, alias: str) -> str:
        """The token hash of a new password-reset link. Supabase sends nothing: we put the
        link in our own email (an approved join request, open issue 13)."""
        body = self._call("POST", "/admin/generate_link", json={"type": "recovery", "email": alias})
        return str(body["hashed_token"])

    def admin_set_email(self, user_id: uuid.UUID, alias: str) -> None:
        """Change the user's address (the alias) at once. The confirmation state stays
        as it is, and no email goes out."""
        self._call("PUT", f"/admin/users/{user_id}", json={"email": alias})

    # --- emails (Supabase calls our Send Email hook) --------------------------------

    def send_signup_email(self, alias: str) -> None:
        self._call("POST", "/resend", json={"type": "signup", "email": alias})

    def send_magic_link(self, alias: str) -> None:
        self._call("POST", "/otp", json={"email": alias, "create_user": False})

    def send_recovery_email(self, alias: str) -> None:
        self._call("POST", "/recover", json={"email": alias})

    # --- sessions -------------------------------------------------------------------

    def sign_in_with_password(self, alias: str, password: str) -> AuthSession:
        body = self._call(
            "POST",
            "/token",
            params={"grant_type": "password"},
            json={"email": alias, "password": password},
        )
        return AuthSession.from_response(body)

    def refresh(self, refresh_token: str) -> AuthSession:
        body = self._call(
            "POST",
            "/token",
            params={"grant_type": "refresh_token"},
            json={"refresh_token": refresh_token},
        )
        return AuthSession.from_response(body)

    def verify_link(self, verify_type: VerifyType, token_hash: str) -> AuthSession:
        body = self._call("POST", "/verify", json={"type": verify_type, "token_hash": token_hash})
        return AuthSession.from_response(body)

    def verify_code(self, verify_type: VerifyType, alias: str, code: str) -> AuthSession:
        body = self._call(
            "POST", "/verify", json={"type": verify_type, "email": alias, "token": code}
        )
        return AuthSession.from_response(body)

    # --- on the user's behalf (user access token) -----------------------------------

    def update_password(self, user_token: str, password: str) -> None:
        self._call("PUT", "/user", json={"password": password}, user_token=user_token)

    def logout(self, user_token: str, scope: LogoutScope) -> None:
        self._call("POST", "/logout", params={"scope": scope}, user_token=user_token)

    def enroll_totp(self, user_token: str, issuer: str) -> TotpEnrollment:
        body = self._call(
            "POST",
            "/factors",
            json={"factor_type": "totp", "issuer": issuer, "friendly_name": f"totp-{uuid.uuid4()}"},
            user_token=user_token,
        )
        totp = body["totp"]
        qr_code = svg_data_uri(totp["qr_code"])
        return TotpEnrollment(body["id"], qr_code, totp["secret"], totp["uri"])

    def verify_totp(self, user_token: str, factor_id: str, code: str) -> AuthSession:
        """Challenge and verify in one step. Returns a new session at aal2."""
        challenge = self._call("POST", f"/factors/{factor_id}/challenge", user_token=user_token)
        body = self._call(
            "POST",
            f"/factors/{factor_id}/verify",
            json={"challenge_id": challenge["id"], "code": code},
            user_token=user_token,
        )
        if "user" not in body:  # older GoTrue versions return only the tokens
            body["user"] = self._call("GET", "/user", user_token=body["access_token"])
        return AuthSession.from_response(body)


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    code = body.get("error_code") or body.get("code") or body.get("error")
    return str(code) if code is not None else None


def _retry_after(response: httpx.Response) -> int | None:
    """Retry-After in seconds. The date form isn't used by Supabase, so it reads as unset."""
    value = response.headers.get("retry-after", "").strip()
    return int(value) if value.isdigit() else None


@cache
def get_gotrue_factory() -> Callable[[], GoTrueClient]:
    """For a route that only sometimes calls Supabase: it makes the client only then, so
    the route works, and tests run, without Supabase's settings."""
    return get_gotrue


def get_gotrue() -> GoTrueClient:
    settings = get_settings()
    if settings.supabase_auth_url is None or settings.supabase_secret_key is None:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SECRET_KEY are required")
    return GoTrueClient(settings.supabase_auth_url, settings.supabase_secret_key.get_secret_value())
