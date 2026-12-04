# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Checking signed calls from Supabase hooks (Standard Webhooks, design 6.2).

Supabase signs ``{webhook-id}.{webhook-timestamp}.{body}`` with HMAC-SHA256. The secret
looks like ``v1,whsec_<base64 key>``. A call older or newer than the tolerance is
rejected, so a captured call can't be replayed later.
"""

import base64
import binascii
import hashlib
import hmac
import time
from collections.abc import Callable, Mapping
from functools import cache

from app.config import get_settings

TOLERANCE_SECONDS = 5 * 60


class InvalidSignature(Exception):
    pass


def parse_secret(secret: str) -> bytes:
    value = secret.removeprefix("v1,").removeprefix("whsec_")
    try:
        key = base64.b64decode(value, validate=True)
    except binascii.Error:
        raise ValueError("SEND_EMAIL_HOOK_SECRET is not v1,whsec_<base64>") from None
    if len(key) < 16:
        raise ValueError("SEND_EMAIL_HOOK_SECRET is too short")
    return key


class WebhookVerifier:
    def __init__(
        self,
        secret: str,
        *,
        tolerance: int = TOLERANCE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._key = parse_secret(secret)
        self._tolerance = tolerance
        self._clock = clock

    def verify(self, body: bytes, headers: Mapping[str, str]) -> None:
        msg_id = headers.get("webhook-id")
        timestamp = headers.get("webhook-timestamp")
        signatures = headers.get("webhook-signature")
        if not msg_id or not timestamp or not signatures:
            raise InvalidSignature("missing headers")
        try:
            sent_at = int(timestamp)
        except ValueError:
            raise InvalidSignature("bad timestamp") from None
        if abs(self._clock() - sent_at) > self._tolerance:
            raise InvalidSignature("timestamp outside tolerance")

        signed = f"{msg_id}.{timestamp}.".encode() + body
        expected = hmac.new(self._key, signed, hashlib.sha256).digest()
        # The header may hold several space-separated "v1,<base64>" signatures.
        for item in signatures.split():
            version, _, value = item.partition(",")
            if version != "v1":
                continue
            try:
                candidate = base64.b64decode(value, validate=True)
            except binascii.Error:
                continue
            if hmac.compare_digest(candidate, expected):
                return
        raise InvalidSignature("no valid signature")


@cache
def get_email_hook_verifier() -> WebhookVerifier:
    secret = get_settings().send_email_hook_secret
    if secret is None:
        raise RuntimeError("SEND_EMAIL_HOOK_SECRET is not set")
    return WebhookVerifier(secret.get_secret_value())
