# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Access-token verification (design 6.3, 14.2): only our project's signed user tokens."""

import uuid

import jwt
import pytest

from app.auth.tokens import InvalidToken, KeysUnavailable, TokenVerifier
from tests.auth_helpers import ISSUER, OTHER_KEY, SIGNING_KEY, fake_verifier, make_token

USER = uuid.uuid4()


def test_valid_token() -> None:
    principal = fake_verifier().verify(make_token(USER, aal="aal2"))
    assert principal.user_id == USER
    assert principal.has_mfa


def test_password_login_is_not_mfa() -> None:
    assert not fake_verifier().verify(make_token(USER)).has_mfa


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(make_token(USER, expires_in=-120), id="expired"),
        pytest.param(make_token(USER, key=OTHER_KEY), id="other-key"),
        pytest.param(make_token(USER, aud="other"), id="wrong-audience"),
        pytest.param(make_token(USER, iss="https://evil.invalid/auth/v1"), id="wrong-issuer"),
        pytest.param(make_token(USER, role="anon"), id="anon-role"),
        pytest.param(make_token(USER, role="service_role"), id="service-role"),
        pytest.param(make_token(USER, is_anonymous=True), id="anonymous-user"),
        pytest.param(make_token(USER, sub=None), id="no-subject"),
        pytest.param(make_token(USER, sub="not-a-uuid"), id="bad-subject"),
        pytest.param(make_token(USER, exp=None), id="no-expiry"),
        pytest.param("not.a.token", id="garbage"),
        pytest.param("", id="empty"),
    ],
)
def test_rejected(token: str) -> None:
    with pytest.raises(InvalidToken):
        fake_verifier().verify(token)


def test_unsigned_token_is_rejected() -> None:
    token = jwt.encode({"sub": str(USER), "aud": "authenticated", "iss": ISSUER}, None, "none")
    with pytest.raises(InvalidToken):
        fake_verifier().verify(token)


def test_symmetric_token_is_rejected() -> None:
    """Algorithm confusion: an HS256 token "signed" with a public key must not pass."""
    token = make_token(USER, key="a-shared-secret-that-is-long-enough-32b", algorithm="HS256")
    verifier = TokenVerifier(
        issuer=ISSUER, resolve_key=lambda _t: "a-shared-secret-that-is-long-enough-32b"
    )
    with pytest.raises(InvalidToken):
        verifier.verify(token)


def test_key_fetch_failure_is_not_the_users_fault() -> None:
    def unreachable(_token: str) -> None:
        raise jwt.PyJWKClientConnectionError("down")

    verifier = TokenVerifier(issuer=ISSUER, resolve_key=unreachable)
    with pytest.raises(KeysUnavailable):
        verifier.verify(make_token(USER))


def test_signing_key_is_es256() -> None:
    assert SIGNING_KEY.curve.name == "secp256r1"


# --- the login time, for the kill switch (DR-8) --------------------------------------


def test_the_login_time_is_the_earliest_in_amr() -> None:
    amr = [
        {"method": "totp", "timestamp": 1_800_000_500},
        {"method": "password", "timestamp": 1_800_000_000},
    ]
    principal = fake_verifier().verify(make_token(USER, amr=amr))
    assert principal.logged_in_at == 1_800_000_000


@pytest.mark.parametrize(
    "amr",
    [
        pytest.param(None, id="none"),
        pytest.param("password", id="not-a-list"),
        pytest.param([{"method": "password"}], id="no-time"),
        pytest.param([{"method": "password", "timestamp": "1800000000"}], id="text"),
        pytest.param([{"method": "password", "timestamp": True}], id="bool"),
    ],
)
def test_without_a_login_time_it_is_the_tokens(amr: object) -> None:
    principal = fake_verifier().verify(make_token(USER, amr=amr))
    assert principal.logged_in_at == principal.issued_at


def test_the_two_factor_time_is_the_latest_code_in_amr() -> None:
    amr = [
        {"method": "totp", "timestamp": 1_800_000_500},
        {"method": "password", "timestamp": 1_800_000_900},
        {"method": "mfa/phone", "timestamp": 1_800_000_700},
        {"method": "totp_like", "timestamp": 1_800_000_999},
    ]
    principal = fake_verifier().verify(make_token(USER, aal="aal2", amr=amr))
    assert principal.mfa_at == 1_800_000_700


@pytest.mark.parametrize(
    "amr",
    [
        pytest.param(None, id="none"),
        pytest.param([{"method": "password", "timestamp": 1_800_000_000}], id="password-only"),
        pytest.param([{"method": "totp"}], id="no-time"),
    ],
)
def test_without_a_code_time_there_is_none(amr: object) -> None:
    principal = fake_verifier().verify(make_token(USER, aal="aal2", amr=amr))
    assert principal.mfa_at is None
    assert not principal.mfa_within(10**9)
