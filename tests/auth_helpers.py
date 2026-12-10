# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Signing test access tokens the way Supabase does (ES256, issuer, audience)."""

import time
import uuid
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from app.auth.tokens import TokenVerifier
from app.config import get_settings

SIGNING_KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())
ISSUER = get_settings().supabase_auth_url or ""


def make_token(
    user_id: uuid.UUID,
    *,
    aal: str = "aal1",
    key: Any = SIGNING_KEY,
    algorithm: str = "ES256",
    expires_in: int = 3600,
    **claims: Any,
) -> str:
    now = int(time.time())
    payload = {
        # As Supabase writes it: the password login, and the two-factor code for aal2. Pass
        # amr=None for a token without it, or a list of your own.
        "amr": login_amr(aal, now),
        "iss": ISSUER,
        "aud": "authenticated",
        "sub": str(user_id),
        "role": "authenticated",
        "aal": aal,
        "session_id": str(uuid.uuid4()),
        "iat": now,
        "exp": now + expires_in,
        "is_anonymous": False,
    } | claims
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, key, algorithm)


def login_amr(aal: str, at: int, *, mfa_at: int | None = None) -> list[dict[str, Any]]:
    """The "amr" claim of a session that logged in at ``at``; aal2 adds a code."""
    amr = [{"method": "password", "timestamp": at}]
    if aal == "aal2":
        amr.insert(0, {"method": "totp", "timestamp": at if mfa_at is None else mfa_at})
    return amr


def fake_verifier() -> TokenVerifier:
    return TokenVerifier(issuer=ISSUER, resolve_key=lambda _token: SIGNING_KEY.public_key())


def bearer(user_id: uuid.UUID, **kwargs: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(user_id, **kwargs)}"}
