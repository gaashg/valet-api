# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Web Push: message encryption (RFC 8291) and VAPID (RFC 8292), sent with httpx.

Written on top of ``cryptography`` and ``pyjwt`` instead of pywebpush, so that no new
package is needed (open issue 6). ``tests/test_webpush.py`` checks the encryption byte for
byte against the worked example in RFC 8291.
"""

import base64
import os
import time
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

RECORD_SIZE = 4096
# RFC 8291 section 4: a push service takes up to 4096 bytes of body. Less the header
# (86), the tag (16) and the delimiter (1), that leaves 3993 bytes for the payload.
MAX_PLAINTEXT = RECORD_SIZE - 86 - 16 - 1
# The push service drops a message it can't deliver within this many seconds.
TTL_SECONDS = 4 * 60 * 60
TIMEOUT_SECONDS = 5.0


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _hkdf(salt: bytes, info: bytes, length: int, key: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(key)


def _public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


class PayloadTooLarge(ValueError):
    """The payload doesn't fit one push message. Every device would refuse it."""


def encrypt(
    payload: bytes,
    p256dh: str,
    auth: str,
    *,
    server_key: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """The body of a push message, encoded as ``aes128gcm`` in one record.

    ``p256dh`` and ``auth`` come from the browser's subscription. ``server_key`` and
    ``salt`` are new for every message; tests pass fixed ones.
    """
    ua_public = b64url_decode(p256dh)
    auth_secret = b64url_decode(auth)
    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    as_public = _public_bytes(server_key)

    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = server_key.exchange(ec.ECDH(), peer)
    key_info = b"WebPush: info\x00" + ua_public + as_public
    ikm = _hkdf(auth_secret, key_info, 32, ecdh_secret)
    cek = _hkdf(salt, b"Content-Encoding: aes128gcm\x00", 16, ikm)
    nonce = _hkdf(salt, b"Content-Encoding: nonce\x00", 12, ikm)

    if len(payload) > MAX_PLAINTEXT:
        raise PayloadTooLarge("push payload too large for one message")
    # 0x02 marks the last (and only) record. No padding.
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(as_public)]) + as_public
    return header + ciphertext


@dataclass(frozen=True)
class VapidKeys:
    """The server's key pair. The public key goes to browsers as applicationServerKey."""

    private_key: ec.EllipticCurvePrivateKey
    subject: str  # "mailto:..." or an https URL, so push services can reach the sender

    @classmethod
    def from_private(cls, private_b64: str, subject: str) -> "VapidKeys":
        """The private key as the raw 32-byte scalar in base64url, as ``generate`` makes it."""
        number = int.from_bytes(b64url_decode(private_b64), "big")
        return cls(ec.derive_private_key(number, ec.SECP256R1()), subject)

    @property
    def public_b64(self) -> str:
        return b64url_encode(_public_bytes(self.private_key))

    def authorization(self, endpoint: str, now: float | None = None) -> str:
        """The ``Authorization: vapid t=..., k=...`` value for one push service (RFC 8292)."""
        parts = urlsplit(endpoint)
        issued = int(now if now is not None else time.time())
        claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": issued + 12 * 60 * 60}
        claims["sub"] = self.subject
        token = jwt.encode(claims, self.private_key, algorithm="ES256")
        return f"vapid t={token}, k={self.public_b64}"


def generate_keys() -> tuple[str, str]:
    """A new key pair as (private, public), both base64url. For ``app.cli``."""
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_numbers().private_value.to_bytes(32, "big")
    return b64url_encode(private), b64url_encode(_public_bytes(key))


class PushResult(StrEnum):
    SENT = "sent"
    GONE = "gone"  # the subscription expired or was revoked: remove it
    FAILED = "failed"  # try again later
    TOO_LARGE = "too_large"  # no device can take it: no retry, and no device is dropped


@dataclass(frozen=True)
class Subscription:
    endpoint: str
    p256dh: str
    auth: str


class PushSender:
    def __init__(self, keys: VapidKeys, transport: httpx.BaseTransport | None = None) -> None:
        self.keys = keys
        self._client = httpx.Client(transport=transport, timeout=TIMEOUT_SECONDS)

    def send(self, subscription: Subscription, payload: bytes, *, urgent: bool) -> PushResult:
        body = encrypt(payload, subscription.p256dh, subscription.auth)
        headers = {
            "Authorization": self.keys.authorization(subscription.endpoint),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(TTL_SECONDS),
            "Urgency": "high" if urgent else "normal",
        }
        try:
            response = self._client.post(subscription.endpoint, content=body, headers=headers)
        except httpx.HTTPError:
            return PushResult.FAILED
        if response.status_code in (404, 410):
            return PushResult.GONE
        return PushResult.SENT if response.is_success else PushResult.FAILED
