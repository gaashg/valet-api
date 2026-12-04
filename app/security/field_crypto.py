# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Field-level encryption with AES-256-GCM (design 5.4, 6.4).

Every encrypted value carries the version of the key that encrypted it:

    [format: 1 byte = 0x01][key version: 2 bytes, big-endian][nonce: 12 bytes][ciphertext + tag]

The header and a per-column context string (for example ``"profiles.phone"``) are bound as
associated data, so a value copied into another column, or with an edited header, fails
to decrypt. Errors never include plaintext or key material.
"""

import json
import os
import struct
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FORMAT_V1 = 0x01
_HEADER = struct.Struct(">BH")
NONCE_BYTES = 12
TAG_BYTES = 16
_MIN_LENGTH = _HEADER.size + NONCE_BYTES + TAG_BYTES


class DecryptionError(Exception):
    """The value is malformed, was tampered with, or belongs to another context."""


class UnknownKeyVersionError(DecryptionError):
    """The value was encrypted with a key version that is no longer configured."""


class FieldCipher:
    def __init__(self, keys: Mapping[int, bytes]) -> None:
        if not keys:
            raise ValueError("at least one key is required")
        self._aead = {version: AESGCM(key) for version, key in keys.items()}
        self.active_version = max(keys)

    # -- bytes ---------------------------------------------------------------

    def encrypt(self, plaintext: bytes, *, context: str) -> bytes:
        header = _HEADER.pack(FORMAT_V1, self.active_version)
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._aead[self.active_version].encrypt(nonce, plaintext, _aad(header, context))
        return header + nonce + sealed

    def decrypt(self, blob: bytes, *, context: str) -> bytes:
        version = self.key_version(blob)
        aead = self._aead.get(version)
        if aead is None:
            raise UnknownKeyVersionError(f"key version {version} is not configured")
        header = blob[: _HEADER.size]
        nonce = blob[_HEADER.size : _HEADER.size + NONCE_BYTES]
        sealed = blob[_HEADER.size + NONCE_BYTES :]
        try:
            return aead.decrypt(nonce, sealed, _aad(header, context))
        except InvalidTag:
            raise DecryptionError("value failed authentication") from None

    @staticmethod
    def key_version(blob: bytes) -> int:
        if len(blob) < _MIN_LENGTH:
            raise DecryptionError("value is too short")
        fmt, version = _HEADER.unpack_from(blob)
        if fmt != FORMAT_V1:
            raise DecryptionError(f"unknown format {fmt}")
        return version

    # -- rotation ------------------------------------------------------------

    def needs_reencrypt(self, blob: bytes) -> bool:
        return self.key_version(blob) != self.active_version

    def reencrypt(self, blob: bytes, *, context: str) -> bytes:
        """Return the value encrypted with the active key (unchanged if it already is)."""
        if not self.needs_reencrypt(blob):
            return blob
        return self.encrypt(self.decrypt(blob, context=context), context=context)

    # -- typed helpers -------------------------------------------------------

    def encrypt_str(self, value: str, *, context: str) -> bytes:
        return self.encrypt(value.encode("utf-8"), context=context)

    def decrypt_str(self, blob: bytes, *, context: str) -> str:
        return self.decrypt(blob, context=context).decode("utf-8")

    def encrypt_json(self, value: Any, *, context: str) -> bytes:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return self.encrypt(text.encode("utf-8"), context=context)

    def decrypt_json(self, blob: bytes, *, context: str) -> Any:
        return json.loads(self.decrypt(blob, context=context))


def _aad(header: bytes, context: str) -> bytes:
    return header + b"|" + context.encode("utf-8")
