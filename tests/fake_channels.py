# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Fake notification channels: the real senders, talking to in-memory services.

- ``FakeDevice`` is a browser: it has a push subscription, and decrypts what it gets
  (RFC 8291), so tests read the notification as a phone would.
- ``FakePushService`` and ``FakeTelegramApi`` answer through ``httpx.MockTransport``.
"""

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.notify.channels import Channels
from app.notify.telegram import TelegramBot
from app.notify.webpush import PushSender, VapidKeys, b64url_encode, generate_keys
from tests.fake_mail import FakeMailer

PUSH_HOST = "fcm.googleapis.com"


def _hkdf(salt: bytes, info: bytes, length: int, key: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(key)


class FakeDevice:
    """A browser with a push subscription."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = uuid.uuid4().bytes
        self.endpoint = f"https://{PUSH_HOST}/fcm/send/{uuid.uuid4().hex}"

    def subscription(self) -> dict[str, Any]:
        """As ``PushSubscription.toJSON()`` gives it."""
        public = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": b64url_encode(public), "auth": b64url_encode(self.auth)},
        }

    def decrypt(self, body: bytes) -> dict[str, Any]:
        return json.loads(self.decrypt_bytes(body))

    def decrypt_bytes(self, body: bytes) -> bytes:
        """RFC 8291 by hand, apart from the server's code, so the two check each other."""
        salt, key_length = body[:16], body[20]
        server_public = body[21 : 21 + key_length]
        ciphertext = body[21 + key_length :]
        server_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), server_public)
        shared = self.key.exchange(ec.ECDH(), server_key)
        own_public = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        info = b"WebPush: info\x00" + own_public + server_public
        ikm = _hkdf(self.auth, info, 32, shared)
        cek = _hkdf(salt, b"Content-Encoding: aes128gcm\x00", 16, ikm)
        nonce = _hkdf(salt, b"Content-Encoding: nonce\x00", 12, ikm)
        plain = AESGCM(cek).decrypt(nonce, ciphertext, None).rstrip(b"\x00")
        assert plain.endswith(b"\x02"), "not the last record"
        return plain[:-1]


@dataclass
class PushMessage:
    endpoint: str
    headers: httpx.Headers
    body: bytes


@dataclass
class FakePushService:
    sent: list[PushMessage] = field(default_factory=list)
    # Endpoint -> status to answer, such as 410 for a device that unsubscribed.
    status: dict[str, int] = field(default_factory=dict)

    def handle(self, request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        code = self.status.get(endpoint, 201)
        if code == 201:
            self.sent.append(PushMessage(endpoint, request.headers, request.content))
        return httpx.Response(code)

    def to(self, device: FakeDevice) -> list[dict[str, Any]]:
        return [device.decrypt(m.body) for m in self.sent if m.endpoint == device.endpoint]


@dataclass
class FakeTelegramApi:
    sent: list[dict[str, Any]] = field(default_factory=list)
    webhooks: list[dict[str, Any]] = field(default_factory=list)
    # Chat id -> status to answer, such as 403 when the person blocked the bot.
    status: dict[str, int] = field(default_factory=dict)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/setWebhook"):
            self.webhooks.append(body)
            return httpx.Response(200, json={"ok": True, "result": True})
        code = self.status.get(str(body["chat_id"]), 200)
        if code != 200:
            return httpx.Response(code, json={"ok": False, "description": "Forbidden"})
        self.sent.append(body)
        return httpx.Response(200, json={"ok": True, "result": {}})

    def to(self, chat_id: str) -> list[str]:
        return [m["text"] for m in self.sent if str(m["chat_id"]) == chat_id]


class FakeChannels:
    def __init__(self, *, push: bool = True, telegram: bool = True) -> None:
        self.push_service = FakePushService()
        self.telegram_api = FakeTelegramApi()
        self.mailer = FakeMailer()
        private, _ = generate_keys()
        self.vapid = VapidKeys.from_private(private, "mailto:admin@example.org")
        self.channels = Channels(
            push=PushSender(self.vapid, httpx.MockTransport(self.push_service.handle))
            if push
            else None,
            telegram=TelegramBot(
                "123:test-token", "shchenia_test_bot", httpx.MockTransport(self.telegram_api.handle)
            )
            if telegram
            else None,
            mailer=self.mailer,
        )
