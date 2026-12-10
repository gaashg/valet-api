# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Web Push with pywebpush (open issue 6, decision B).

pywebpush encrypts each message (RFC 8291, ``aes128gcm``), and py-vapid signs the VAPID
header (RFC 8292). httpx posts it, like every other call this server makes: one timeout,
and one way to fake it in tests. ``tests/test_webpush.py`` checks pywebpush's output
byte for byte against the worked example in RFC 8291, and ``tests/fake_channels.py``
decrypts every push in the DB tests with its own RFC 8291 code.

pywebpush is imported only when a push goes out: it loads aiohttp and requests, which
would slow every cold start for nothing.
"""

import base64
import time
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid02

RECORD_SIZE = 4096
# RFC 8291 section 4: a push service takes up to 4096 bytes of body. Less the header
# (86), the tag (16) and the delimiter (1), that leaves 3993 bytes for the payload.
MAX_PLAINTEXT = RECORD_SIZE - 86 - 16 - 1
# The push service drops a message it can't deliver within this many seconds.
TTL_SECONDS = 4 * 60 * 60
TIMEOUT_SECONDS = 5.0
# How long a VAPID header stays valid. RFC 8292 allows up to 24 hours.
VAPID_HOURS = 12


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


class PayloadTooLarge(ValueError):
    """The payload doesn't fit one push message. Every device would refuse it."""


@dataclass(frozen=True)
class Subscription:
    endpoint: str
    p256dh: str
    auth: str


def encrypt(subscription: Subscription, payload: bytes) -> bytes:
    """The body of a push message: ``aes128gcm``, one record, with a new key and salt."""
    if len(payload) > MAX_PLAINTEXT:
        raise PayloadTooLarge("push payload too large for one message")
    from pywebpush import WebPusher  # here, not at the top: see the module docstring

    info = {
        "endpoint": subscription.endpoint,
        "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
    }
    return bytes(WebPusher(info).encode(payload, content_encoding="aes128gcm")["body"])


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
        """The ``Authorization: vapid t=...,k=...`` value for one push service (RFC 8292)."""
        parts = urlsplit(endpoint)
        issued = int(now if now is not None else time.time())
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": issued + VAPID_HOURS * 60 * 60,
            "sub": self.subject,
        }
        return Vapid02(self.private_key).sign(claims)["Authorization"]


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


class PushSender:
    def __init__(self, keys: VapidKeys, transport: httpx.BaseTransport | None = None) -> None:
        self.keys = keys
        self._client = httpx.Client(transport=transport, timeout=TIMEOUT_SECONDS)

    def send(self, subscription: Subscription, payload: bytes, *, urgent: bool) -> PushResult:
        body = encrypt(subscription, payload)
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
