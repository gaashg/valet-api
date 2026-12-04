# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Standard Webhooks signatures on calls from Supabase hooks (design 6.2)."""

import base64
import hashlib
import hmac

import pytest

from app.auth.webhooks import InvalidSignature, WebhookVerifier, parse_secret

KEY = b"hook-secret-for-tests"  # matches SEND_EMAIL_HOOK_SECRET in tests/conftest.py
SECRET = "v1,whsec_" + base64.b64encode(KEY).decode()
NOW = 1_800_000_000
BODY = b'{"user":{"id":"x"}}'


def sign(body: bytes, *, msg_id: str = "msg_1", ts: int = NOW, key: bytes = KEY) -> dict[str, str]:
    digest = hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": "v1," + base64.b64encode(digest).decode(),
    }


@pytest.fixture
def verifier() -> WebhookVerifier:
    return WebhookVerifier(SECRET, clock=lambda: NOW)


def test_valid(verifier: WebhookVerifier) -> None:
    verifier.verify(BODY, sign(BODY))


def test_one_of_several_signatures(verifier: WebhookVerifier) -> None:
    headers = sign(BODY)
    headers["webhook-signature"] = "v1,AAAA " + headers["webhook-signature"]
    verifier.verify(BODY, headers)


def test_tolerance_edges(verifier: WebhookVerifier) -> None:
    verifier.verify(BODY, sign(BODY, ts=NOW - 300))
    verifier.verify(BODY, sign(BODY, ts=NOW + 300))


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(sign(BODY + b" "), id="tampered-body"),
        pytest.param(sign(BODY, key=b"another-key-of-some-length"), id="wrong-key"),
        pytest.param(sign(BODY, ts=NOW - 301), id="too-old"),
        pytest.param(sign(BODY, ts=NOW + 301), id="from-the-future"),
        pytest.param(sign(BODY) | {"webhook-id": "msg_2"}, id="other-id"),
        pytest.param(sign(BODY) | {"webhook-timestamp": "soon"}, id="bad-timestamp"),
        pytest.param(sign(BODY) | {"webhook-signature": "v2,abc"}, id="unknown-version"),
        pytest.param(sign(BODY) | {"webhook-signature": "v1,%%%"}, id="not-base64"),
        pytest.param({}, id="no-headers"),
    ],
)
def test_rejected(verifier: WebhookVerifier, headers: dict[str, str]) -> None:
    with pytest.raises(InvalidSignature):
        verifier.verify(BODY, headers)


def test_secret_formats() -> None:
    assert parse_secret(SECRET) == KEY
    assert parse_secret("whsec_" + base64.b64encode(KEY).decode()) == KEY
    with pytest.raises(ValueError):
        parse_secret("v1,whsec_not base64!")
    with pytest.raises(ValueError):
        parse_secret("v1,whsec_" + base64.b64encode(b"short").decode())
