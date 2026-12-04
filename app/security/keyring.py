# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Parsing of versioned key lists from environment variables.

Format: ``"1:<base64>,2:<base64>"``. Each key is 32 random bytes, base64-encoded.
The highest version is the active one: new values use it, older versions stay readable
until a re-encryption job has moved everything to the active key.
"""

import base64
import binascii
from collections.abc import Mapping
from types import MappingProxyType

KEY_BYTES = 32
MAX_VERSION = 0xFFFF


class KeyringError(ValueError):
    """A keyring value is malformed. Messages never include key material."""


def parse_keyring(raw: str, *, name: str) -> Mapping[int, bytes]:
    keys: dict[int, bytes] = {}
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    if not entries:
        raise KeyringError(f"{name}: no keys configured")
    for position, entry in enumerate(entries, start=1):
        version_text, sep, key_text = entry.partition(":")
        if not sep:
            raise KeyringError(f"{name}: entry {position} must look like '<version>:<base64 key>'")
        try:
            version = int(version_text)
        except ValueError:
            raise KeyringError(f"{name}: entry {position} has a non-numeric version") from None
        if not 1 <= version <= MAX_VERSION:
            raise KeyringError(f"{name}: version {version} is out of range 1..{MAX_VERSION}")
        if version in keys:
            raise KeyringError(f"{name}: version {version} appears twice")
        try:
            key = base64.b64decode(key_text.strip(), validate=True)
        except binascii.Error:
            raise KeyringError(f"{name}: key version {version} is not valid base64") from None
        if len(key) != KEY_BYTES:
            raise KeyringError(f"{name}: key version {version} must be {KEY_BYTES} bytes")
        keys[version] = key
    return MappingProxyType(keys)
