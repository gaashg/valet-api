# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

import re

import pytest

from app.security.email_hash import EmailHasher, auth_alias, normalize_email

KEY_A = bytes(range(32))
KEY_B = bytes(range(100, 132))


def test_hash_is_deterministic_and_32_bytes() -> None:
    hasher = EmailHasher({1: KEY_A})
    assert hasher.hash("dana@example.org") == hasher.hash("dana@example.org")
    assert len(hasher.hash("dana@example.org")) == 32


@pytest.mark.parametrize(
    "variant", ["Dana@Example.org", "  dana@example.org\n", "DANA@EXAMPLE.ORG"]
)
def test_hash_ignores_case_and_surrounding_space(variant: str) -> None:
    hasher = EmailHasher({1: KEY_A})
    assert hasher.hash(variant) == hasher.hash("dana@example.org")


def test_different_emails_differ() -> None:
    hasher = EmailHasher({1: KEY_A})
    assert hasher.hash("dana@example.org") != hasher.hash("dan@example.org")


def test_hash_depends_on_key() -> None:
    """Without the key, guessing addresses and hashing them gives nothing."""
    assert EmailHasher({1: KEY_A}).hash("a@b.c") != EmailHasher({1: KEY_B}).hash("a@b.c")


def test_candidates_cover_all_keys_active_first() -> None:
    old = EmailHasher({1: KEY_A})
    rotated = EmailHasher({1: KEY_A, 2: KEY_B})
    new = EmailHasher({2: KEY_B})

    candidates = rotated.candidates("dana@example.org")
    assert candidates == [new.hash("dana@example.org"), old.hash("dana@example.org")]
    assert rotated.hash("dana@example.org") == new.hash("dana@example.org")


def test_normalize_email_unicode_forms() -> None:
    # "é" as one code point vs. "e" + combining accent
    assert normalize_email("café@x.org") == normalize_email("café@x.org")


def test_auth_alias_hides_email_and_is_stable() -> None:
    hasher = EmailHasher({1: KEY_A})
    alias = auth_alias(hasher.hash("dana@example.org"), domain="users.example")
    assert alias == auth_alias(hasher.hash("Dana@Example.org"), domain="users.example")
    assert re.fullmatch(r"u[0-9a-f]{32}@users\.example", alias)
    assert "dana" not in alias


def test_auth_alias_rejects_short_hash() -> None:
    with pytest.raises(ValueError):
        auth_alias(b"short", domain="x.example")
