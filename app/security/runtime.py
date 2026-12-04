# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Process-wide cipher and hasher, built once from settings."""

from functools import cache

from app.config import get_settings
from app.security.email_hash import EmailHasher
from app.security.field_crypto import FieldCipher
from app.security.keyring import parse_keyring


@cache
def get_field_cipher() -> FieldCipher:
    raw = get_settings().field_encryption_keys.get_secret_value()
    return FieldCipher(parse_keyring(raw, name="FIELD_ENCRYPTION_KEYS"))


@cache
def get_email_hasher() -> EmailHasher:
    raw = get_settings().email_hash_keys.get_secret_value()
    return EmailHasher(parse_keyring(raw, name="EMAIL_HASH_KEYS"))


def reset_security_caches() -> None:
    """For tests and key rotation: rebuild from current settings on next use."""
    get_settings.cache_clear()
    get_field_cipher.cache_clear()
    get_email_hasher.cache_clear()
