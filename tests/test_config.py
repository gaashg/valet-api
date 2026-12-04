# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

import pytest
from pydantic import ValidationError

from app.config import Settings, normalize_database_url
from app.security.runtime import get_email_hasher, get_field_cipher, reset_security_caches


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgresql://u:p@h:5432/db", "postgresql+psycopg://u:p@h:5432/db"),
        ("postgres://u:p@h/db?sslmode=require", "postgresql+psycopg://u:p@h/db?sslmode=require"),
        ("postgresql+psycopg://u@h/db", "postgresql+psycopg://u@h/db"),
    ],
)
def test_normalize_database_url(raw: str, expected: str) -> None:
    assert normalize_database_url(raw) == expected


def test_settings_load_from_environment() -> None:
    settings = Settings()  # type: ignore[call-arg]
    assert settings.environment == "test"
    assert settings.database_url.get_secret_value().startswith("postgresql+psycopg://")


def test_secrets_are_masked_in_repr() -> None:
    settings = Settings()  # type: ignore[call-arg]
    assert "test-internal-route-secret" not in repr(settings)


def test_missing_secret_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIELD_ENCRYPTION_KEYS")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_short_internal_secret_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTERNAL_ROUTE_SECRET", "short")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_runtime_builds_cipher_and_hasher_from_settings() -> None:
    reset_security_caches()
    cipher = get_field_cipher()
    assert cipher.decrypt_str(cipher.encrypt_str("x", context="t"), context="t") == "x"
    assert len(get_email_hasher().hash("a@b.c")) == 32
