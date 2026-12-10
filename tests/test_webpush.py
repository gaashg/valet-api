# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Web Push against RFC 8291's worked example (section 5, appendix A), and the VAPID header.

pywebpush does the encryption (open issue 6). The first test pins its random key and salt
to the RFC's, and compares the bytes. The fake browser in ``tests/fake_channels.py``
decrypts the RFC's message too, so its own RFC 8291 code is checked as well.
"""

import os

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.notify.webpush import (
    MAX_PLAINTEXT,
    PayloadTooLarge,
    Subscription,
    VapidKeys,
    b64url_decode,
    encrypt,
    generate_keys,
)
from tests.fake_channels import FakeDevice

PLAINTEXT = "V2hlbiBJIGdyb3cgdXAsIEkgd2FudCB0byBiZSBhIHdhdGVybWVsb24"
AS_PRIVATE = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"
UA_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
UA_PUBLIC = (
    "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
)
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
SALT = "DGv6ra1nlYgDCS1FRnbzlw"
HEADER = (
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmY"
    "WAmS6TlzAC8wEqKK6PBru3jl7A8"
)
CIPHERTEXT = "8pfeW0KbunFT06SuDKoJH9Ql87S1QUrdirN6GcG7sFz1y1sqLgVi1VhjVkHsUoEsbI_0LpXMuGvnzQ"
CEK = "oIhVW04MRdy2XN9CiKLxTg"
NONCE = "4h_95klXJ5E_qnoN"
RFC = Subscription(
    "https://push.example.net/push/JzLQ3raZJfFBR0aqvOMsLrt54w4rJUsV", UA_PUBLIC, AUTH
)


def _key(private_b64: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(b64url_decode(private_b64), "big"), ec.SECP256R1())


def test_matches_rfc_8291_example(monkeypatch: pytest.MonkeyPatch) -> None:
    """pywebpush, with the RFC's key and salt in place of new random ones."""
    real_urandom = os.urandom
    monkeypatch.setattr(
        os, "urandom", lambda n: b64url_decode(SALT) if n == 16 else real_urandom(n)
    )
    monkeypatch.setattr(ec, "generate_private_key", lambda *_args, **_kw: _key(AS_PRIVATE))

    body = encrypt(RFC, b64url_decode(PLAINTEXT))

    assert body == b64url_decode(HEADER) + b64url_decode(CIPHERTEXT)


def test_example_decrypts_with_the_rfc_keys() -> None:
    plaintext = AESGCM(b64url_decode(CEK)).decrypt(
        b64url_decode(NONCE), b64url_decode(CIPHERTEXT), None
    )
    assert plaintext == b64url_decode(PLAINTEXT) + b"\x02"


def test_the_fake_browser_reads_the_rfc_example() -> None:
    """The fake browser's own RFC 8291 code, which reads every push in the DB tests."""
    device = FakeDevice()
    device.key, device.auth = _key(UA_PRIVATE), b64url_decode(AUTH)
    body = b64url_decode(HEADER) + b64url_decode(CIPHERTEXT)
    assert device.decrypt_bytes(body) == b64url_decode(PLAINTEXT)


def test_every_message_gets_a_new_key_and_salt() -> None:
    first = encrypt(RFC, b"hello")
    second = encrypt(RFC, b"hello")
    assert first[:16] != second[:16]  # salt
    assert first[21:86] != second[21:86]  # server public key


def test_a_push_reads_back_in_the_browser() -> None:
    device = FakeDevice()
    keys = device.subscription()["keys"]
    sub = Subscription(device.endpoint, keys["p256dh"], keys["auth"])
    assert device.decrypt(encrypt(sub, b'{"title": "\xd7\xa9"}')) == {"title": "ש"}


def test_payload_must_fit_one_message() -> None:
    """RFC 8291 section 4: 3993 bytes of payload make a 4096-byte body."""
    assert MAX_PLAINTEXT == 3993
    assert len(encrypt(RFC, b"x" * 3993)) == 4096
    with pytest.raises(PayloadTooLarge):
        encrypt(RFC, b"x" * 3994)


def test_vapid_header_is_a_valid_es256_token() -> None:
    private, public = generate_keys()
    keys = VapidKeys.from_private(private, "mailto:admin@example.com")
    assert keys.public_b64 == public

    header = keys.authorization("https://fcm.googleapis.com/fcm/send/abc", now=1_000_000)
    scheme, _, rest = header.partition(" ")
    fields = dict(part.strip().split("=", 1) for part in rest.split(","))
    assert scheme == "vapid"
    assert fields["k"] == public
    claims = jwt.decode(
        fields["t"],
        keys.private_key.public_key(),
        algorithms=["ES256"],
        audience="https://fcm.googleapis.com",
        options={"verify_exp": False},
    )
    assert claims["sub"] == "mailto:admin@example.com"
    assert claims["exp"] == 1_000_000 + 12 * 60 * 60
