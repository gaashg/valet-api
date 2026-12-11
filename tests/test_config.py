# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

from pathlib import Path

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


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_optional_value_is_unset(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    # .env.example has "TELEGRAM_WEBHOOK_SECRET=": that must not fail the 32-character check.
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", value)
    assert Settings(_env_file=None).telegram_webhook_secret is None  # type: ignore[call-arg]


def test_empty_value_in_the_env_file_is_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The way the bug showed up: a copied .env.example (CR-10)."""
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("APP_BASE_URL", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_WEBHOOK_SECRET=\nAPP_BASE_URL=  \n", encoding="utf-8")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings.telegram_webhook_secret is None
    assert settings.app_base_url == Settings.model_fields["app_base_url"].default


def test_tests_never_read_the_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A developer's .env holds real secrets. Tests blank GMAIL_*, and a blank means
    unset, so a read .env would fill it with the real address (tests/conftest.py)."""
    (tmp_path / ".env").write_text("GMAIL_ADDRESS=real@example.org", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert Settings().gmail_address is None  # type: ignore[call-arg]


def _production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("GMAIL_ADDRESS", "sender@example.invalid")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "app-password")
    monkeypatch.setenv("RETENTION_DATABASE_URL", "postgresql://app_retention:pw@db.invalid/db")
    for name in ("AUTH_EMAIL_FLOOR_SECONDS", "AUTH_LOGIN_FLOOR_SECONDS"):
        monkeypatch.delenv(name)  # the defaults


def test_production_settings_load(monkeypatch: pytest.MonkeyPatch) -> None:
    _production(monkeypatch)
    assert Settings(_env_file=None).environment == "production"  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GMAIL_APP_PASSWORD", ""),  # empty counts as missing
        ("RETENTION_DATABASE_URL", ""),  # the purge's own role (design review DR-5)
        ("APP_BASE_URL", ""),  # the localhost default isn't https
        ("APP_BASE_URL", "http://app.example.invalid"),
        ("SEND_EMAIL_HOOK_SECRET", "v1,whsec_not base64!"),
        ("AUTH_EMAIL_FLOOR_SECONDS", "0"),  # the floor is off
        ("AUTH_LOGIN_FLOOR_SECONDS", "0"),
    ],
)
def test_production_refuses_bad_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    _production(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_purges_url_is_read_like_the_main_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _production(monkeypatch)
    url = Settings(_env_file=None).retention_database_url  # type: ignore[call-arg]
    assert url is not None
    assert url.get_secret_value().startswith("postgresql+psycopg://app_retention:")


def test_vercel_production_needs_production_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_ENV", "production")
    with pytest.raises(ValidationError, match="ENVIRONMENT must be production"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("VERCEL_ENV", "preview")
    assert Settings(_env_file=None).environment == "test"  # type: ignore[call-arg]


def test_startup_errors_hide_the_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _production(monkeypatch)
    monkeypatch.setenv("APP_BASE_URL", "http://app.example.invalid")
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)  # type: ignore[call-arg]
    assert "app-password" not in str(error.value)
    assert "test-internal-route-secret" not in str(error.value)
