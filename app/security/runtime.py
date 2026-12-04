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
