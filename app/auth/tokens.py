# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Verifying Supabase access tokens on every request (design 6.3).

Supabase signs access tokens with an asymmetric key (ES256 by default, RS256 also
possible) and publishes the public keys at ``/auth/v1/.well-known/jwks.json``. Only
those algorithms are accepted: a symmetric (HS256) or unsigned token is rejected.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any

import jwt

from app.config import get_settings

ALGORITHMS = ["ES256", "RS256"]
AUDIENCE = "authenticated"
JWKS_TIMEOUT_SECONDS = 3

# Session lifetimes (design review DR-15, open issue 21).
SESSION_SECONDS = 30 * 24 * 3600  # a session ends 30 days after login: 401 SESSION_EXPIRED
MFA_SECONDS = 2 * 3600  # an admin's two-factor check counts for 2 hours: 403 MFA_STALE
FRESH_MFA_SECONDS = 5 * 60  # the most sensitive actions: 403 MFA_FRESH_REQUIRED


class InvalidToken(Exception):
    """The token is missing, malformed, expired or not signed by our Supabase project."""


class KeysUnavailable(Exception):
    """Supabase's public keys could not be fetched. Not the user's fault: answer 503."""


@dataclass(frozen=True)
class Principal:
    """Who is calling, as proven by the access token."""

    user_id: uuid.UUID
    aal: str  # "aal1" (password or link) or "aal2" (also passed two-factor authentication)
    session_id: str | None
    issued_at: int  # the token's "iat", in Unix seconds
    access_token: str  # passed on to Supabase for calls made on the user's behalf
    # When the session began: the earliest sign-in time in "amr". A refresh keeps it,
    # while "iat" moves. The token's "iat" when "amr" has no time.
    logged_in_at: int = 0
    # The latest two-factor check in "amr" (a "totp" or "mfa/..." entry). A refresh keeps
    # it; checking a code again moves it.
    mfa_at: int | None = None

    @property
    def has_mfa(self) -> bool:
        return self.aal == "aal2"

    def session_expired(self) -> bool:
        return unix_now() - self.logged_in_at > SESSION_SECONDS

    def mfa_within(self, seconds: int) -> bool:
        """Two-factor login, with a code checked in the last ``seconds``."""
        return self.has_mfa and self.mfa_at is not None and unix_now() - self.mfa_at <= seconds


def session_expired(access_token: str) -> bool:
    """For a token straight from Supabase, read without checking its signature."""
    claims = jwt.decode(access_token, options={"verify_signature": False})
    logged_in_at = _logged_in_at(claims.get("amr")) or int(claims["iat"])
    return unix_now() - logged_in_at > SESSION_SECONDS


def unix_now() -> int:
    """The real time, for comparing with a token's own times.

    Not the ``Now`` dependency: tests move that clock to other dates, while Supabase (and
    the tests) sign tokens at the real time, and PyJWT checks "exp" against it too.
    """
    return int(time.time())


KeyResolver = Callable[[str], Any]  # token -> public key


class TokenVerifier:
    def __init__(self, *, issuer: str, resolve_key: KeyResolver, leeway: int = 30) -> None:
        self._issuer = issuer
        self._resolve_key = resolve_key
        self._leeway = leeway

    def verify(self, token: str) -> Principal:
        try:
            key = self._resolve_key(token)
            claims = jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                audience=AUDIENCE,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "sub", "aud", "iss"]},
            )
            if claims.get("role") != AUDIENCE or claims.get("is_anonymous"):
                raise InvalidToken("not a signed-in user")
            return Principal(
                user_id=uuid.UUID(claims["sub"]),
                aal=str(claims.get("aal", "aal1")),
                session_id=claims.get("session_id"),
                issued_at=int(claims["iat"]),
                access_token=token,
                logged_in_at=_logged_in_at(claims.get("amr")) or int(claims["iat"]),
                mfa_at=_mfa_at(claims.get("amr")),
            )
        except InvalidToken:
            raise
        except jwt.PyJWKClientConnectionError:
            raise KeysUnavailable from None
        except (jwt.PyJWTError, ValueError, KeyError, TypeError) as error:
            # The reason only, never the token.
            raise InvalidToken(type(error).__name__) from None


def _logged_in_at(amr: Any) -> int | None:
    """The earliest "timestamp" in the "amr" claim, a list of {"method", "timestamp"}."""
    times = [at for _method, at in _amr_entries(amr)]
    return min(times) if times else None


def _mfa_at(amr: Any) -> int | None:
    """The latest two-factor "timestamp" in "amr": Supabase writes "totp" for an
    authenticator app code, and "mfa/<kind>" for its other factors."""
    times = [at for method, at in _amr_entries(amr) if _is_mfa(method)]
    return max(times) if times else None


def _is_mfa(method: object) -> bool:
    return isinstance(method, str) and (method == "totp" or method.startswith("mfa/"))


def _amr_entries(amr: Any) -> list[tuple[object, int]]:
    if not isinstance(amr, list):
        return []
    return [
        (entry.get("method"), entry["timestamp"])
        for entry in amr
        if isinstance(entry, dict)
        and isinstance(entry.get("timestamp"), int)
        and not isinstance(entry.get("timestamp"), bool)
    ]


def jwks_resolver(jwks_url: str) -> KeyResolver:
    client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600, timeout=JWKS_TIMEOUT_SECONDS)

    def resolve(token: str) -> Any:
        return client.get_signing_key_from_jwt(token).key

    return resolve


@cache
def get_token_verifier() -> TokenVerifier:
    auth_url = get_settings().supabase_auth_url
    if auth_url is None:
        raise RuntimeError("SUPABASE_URL is not set")
    return TokenVerifier(
        issuer=auth_url, resolve_key=jwks_resolver(f"{auth_url}/.well-known/jwks.json")
    )
