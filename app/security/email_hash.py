# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Keyed email hashing (design 6.4, item 2).

The email itself is never stored in the clear and never sent to Supabase Auth.
Profiles keep an HMAC-SHA256 of the normalized email for lookup at login, plus an
encrypted copy for sending. Supabase Auth only sees an alias derived from the hash.

A plain hash would not be enough: anyone could hash guessed addresses and compare.

Key rotation: lookups try every configured key (``candidates``), so login keeps working
while a job recomputes stored hashes from the encrypted emails with the active key.
"""

import hashlib
import hmac
import unicodedata
from collections.abc import Mapping

_DOMAIN_SEPARATOR = b"shcheniya:email:v1|"
_RATE_SEPARATOR = b"shcheniya:rate:v1|"


def _code_separator(purpose: str) -> bytes:
    """ "join" gives the join codes' separator from before purposes."""
    return f"shcheniya:{purpose}-code:v1|".encode()


def normalize_email(email: str) -> str:
    return unicodedata.normalize("NFC", email).strip().lower()


class EmailHasher:
    def __init__(self, keys: Mapping[int, bytes]) -> None:
        if not keys:
            raise ValueError("at least one key is required")
        self._keys = dict(keys)
        self.active_version = max(keys)

    def hash(self, email: str) -> bytes:
        """Hash with the active key. This is the value to store."""
        return self._hash_with(self._keys[self.active_version], email)

    def candidates(self, email: str) -> list[bytes]:
        """Hashes under every configured key, active first. Use for lookups."""
        versions = sorted(self._keys, reverse=True)
        return [self._hash_with(self._keys[v], email) for v in versions]

    def rate_key(self, value: str) -> bytes:
        """A keyed hash for counting attempts (an email, a user id or an address).

        Its own domain separator, so it never matches a stored email hash.
        """
        message = _RATE_SEPARATOR + value.encode("utf-8")
        return hmac.new(self._keys[self.active_version], message, hashlib.sha256).digest()

    def email_code(self, email: str, window: int, purpose: str = "join") -> str:
        """A 6-digit code for this email in this time window (open issue 13).

        Derived, not stored, so nothing is kept before the person proves the email. Its
        own domain separator, so it never matches a stored hash or a rate key; and one per
        purpose, so a join code never changes an email address (decision 30).
        """
        separator = _code_separator(purpose)
        message = separator + f"{window}|".encode() + normalize_email(email).encode()
        digest = hmac.new(self._keys[self.active_version], message, hashlib.sha256).digest()
        return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"

    @staticmethod
    def _hash_with(key: bytes, email: str) -> bytes:
        message = _DOMAIN_SEPARATOR + normalize_email(email).encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).digest()


def auth_alias(email_hash: bytes, *, domain: str) -> str:
    """The address stored in Supabase Auth instead of the real email.

    128 bits of the hash are plenty to avoid collisions in one building.
    """
    if len(email_hash) < 16:
        raise ValueError("email hash is too short")
    return f"u{email_hash[:16].hex()}@{domain}"
