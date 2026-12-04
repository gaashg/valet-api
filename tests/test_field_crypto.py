# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

import base64

import pytest

from app.security.field_crypto import (
    DecryptionError,
    FieldCipher,
    UnknownKeyVersionError,
)
from app.security.keyring import KeyringError, parse_keyring

KEY_A = bytes(range(32))
KEY_B = bytes(range(100, 132))
CTX = "profiles.phone"


def b64(key: bytes) -> str:
    return base64.b64encode(key).decode()


@pytest.fixture
def cipher() -> FieldCipher:
    return FieldCipher({1: KEY_A})


# -- round trips --------------------------------------------------------------


def test_string_round_trip_with_hebrew(cipher: FieldCipher) -> None:
    blob = cipher.encrypt_str("דנה כהן", context=CTX)
    assert cipher.decrypt_str(blob, context=CTX) == "דנה כהן"


def test_json_round_trip(cipher: FieldCipher) -> None:
    value = {"users": ["a", "b"], "n": 3}
    blob = cipher.encrypt_json(value, context="spots.assigned_users")
    assert cipher.decrypt_json(blob, context="spots.assigned_users") == value


def test_empty_string_round_trip(cipher: FieldCipher) -> None:
    assert cipher.decrypt_str(cipher.encrypt_str("", context=CTX), context=CTX) == ""


def test_plaintext_is_not_visible_in_blob(cipher: FieldCipher) -> None:
    secret = "+972541234567"
    blob = cipher.encrypt_str(secret, context=CTX)
    assert secret.encode() not in blob
    assert b"541234567" not in blob


def test_same_value_encrypts_differently_each_time(cipher: FieldCipher) -> None:
    a = cipher.encrypt_str("same", context=CTX)
    b = cipher.encrypt_str("same", context=CTX)
    assert a != b


def test_blob_records_key_version() -> None:
    cipher = FieldCipher({7: KEY_A})
    blob = cipher.encrypt_str("x", context=CTX)
    assert FieldCipher.key_version(blob) == 7
    assert blob[0] == 0x01  # format marker


# -- integrity ------------------------------------------------------------------


@pytest.mark.parametrize("position", [3, 10, 20, -1])
def test_any_flipped_byte_fails(cipher: FieldCipher, position: int) -> None:
    blob = bytearray(cipher.encrypt_str("hello", context=CTX))
    blob[position] ^= 0x01
    with pytest.raises(DecryptionError):
        cipher.decrypt(bytes(blob), context=CTX)


def test_value_moved_to_another_column_fails(cipher: FieldCipher) -> None:
    blob = cipher.encrypt_str("+972541234567", context="profiles.phone")
    with pytest.raises(DecryptionError):
        cipher.decrypt_str(blob, context="profiles.full_name")


def test_wrong_key_fails() -> None:
    blob = FieldCipher({1: KEY_A}).encrypt_str("x", context=CTX)
    with pytest.raises(DecryptionError):
        FieldCipher({1: KEY_B}).decrypt(blob, context=CTX)


@pytest.mark.parametrize("blob", [b"", b"\x01\x00\x01", b"\x02" + b"\x00" * 40])
def test_malformed_blob_fails(cipher: FieldCipher, blob: bytes) -> None:
    with pytest.raises(DecryptionError):
        cipher.decrypt(blob, context=CTX)


def test_errors_do_not_leak_plaintext_or_keys(cipher: FieldCipher) -> None:
    blob = bytearray(cipher.encrypt_str("SECRET-PHONE", context=CTX))
    blob[-1] ^= 0xFF
    with pytest.raises(DecryptionError) as info:
        cipher.decrypt(bytes(blob), context=CTX)
    message = str(info.value)
    assert "SECRET-PHONE" not in message
    assert b64(KEY_A) not in message


# -- key rotation -------------------------------------------------------------


def test_rotation_reads_old_writes_new() -> None:
    old_blob = FieldCipher({1: KEY_A}).encrypt_str("דנה", context=CTX)

    rotated = FieldCipher({1: KEY_A, 2: KEY_B})
    assert rotated.active_version == 2
    assert rotated.decrypt_str(old_blob, context=CTX) == "דנה"
    assert FieldCipher.key_version(rotated.encrypt_str("new", context=CTX)) == 2


def test_reencrypt_moves_value_to_active_key() -> None:
    old_blob = FieldCipher({1: KEY_A}).encrypt_str("דנה", context=CTX)
    rotated = FieldCipher({1: KEY_A, 2: KEY_B})

    assert rotated.needs_reencrypt(old_blob)
    new_blob = rotated.reencrypt(old_blob, context=CTX)
    assert FieldCipher.key_version(new_blob) == 2
    assert not rotated.needs_reencrypt(new_blob)

    # After the old key is removed, re-encrypted values still read; old ones do not.
    only_new = FieldCipher({2: KEY_B})
    assert only_new.decrypt_str(new_blob, context=CTX) == "דנה"
    with pytest.raises(UnknownKeyVersionError):
        only_new.decrypt(old_blob, context=CTX)


def test_reencrypt_keeps_current_values_unchanged() -> None:
    cipher = FieldCipher({1: KEY_A, 2: KEY_B})
    blob = cipher.encrypt_str("x", context=CTX)
    assert cipher.reencrypt(blob, context=CTX) is blob


# -- keyring parsing ----------------------------------------------------------


def test_parse_keyring() -> None:
    keys = parse_keyring(f"1:{b64(KEY_A)}, 2:{b64(KEY_B)}", name="K")
    assert dict(keys) == {1: KEY_A, 2: KEY_B}


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " , ",
        b64(KEY_A),  # missing version
        f"x:{b64(KEY_A)}",
        f"0:{b64(KEY_A)}",
        f"70000:{b64(KEY_A)}",
        f"1:{b64(KEY_A)},1:{b64(KEY_B)}",
        "1:not-base64!!",
        f"1:{b64(KEY_A[:16])}",
    ],
)
def test_parse_keyring_rejects_bad_input(raw: str) -> None:
    with pytest.raises(KeyringError) as info:
        parse_keyring(raw, name="FIELD_ENCRYPTION_KEYS")
    assert "FIELD_ENCRYPTION_KEYS" in str(info.value)
    assert b64(KEY_A) not in str(info.value)
