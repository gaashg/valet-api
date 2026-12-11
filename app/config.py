# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Settings, read from environment variables (and from .env in local development).

Secrets never get defaults here. A missing secret fails at startup, not at first use.
"""

from functools import cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# env_ignore_empty: "KEY=" (as in .env.example) means unset, not an empty string, so an
# optional value stays None and a required one fails at startup.
# hide_input_in_errors: a startup error must not print the raw values, which hold secrets.
_ENV = SettingsConfigDict(
    env_file=".env",
    env_file_encoding="utf-8",
    extra="ignore",
    env_ignore_empty=True,
    hide_input_in_errors=True,
)


def normalize_database_url(url: str) -> str:
    """Make a Supabase-style URL usable by SQLAlchemy with psycopg 3.

    Supabase shows ``postgresql://...``; SQLAlchemy needs ``postgresql+psycopg://...``.
    """
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


class DatabaseSettings(BaseSettings):
    """The only setting migrations need, so Alembic runs without the app secrets."""

    model_config = _ENV

    database_url: SecretStr

    @model_validator(mode="before")
    @classmethod
    def _blank_is_unset(cls, values: object) -> object:
        """ "KEY=   " is unset too, like "KEY=" (CR-9)."""
        if isinstance(values, dict):
            return {k: v for k, v in values.items() if not (isinstance(v, str) and not v.strip())}
        return values

    @field_validator("database_url", mode="after")
    @classmethod
    def _normalize(cls, value: SecretStr) -> SecretStr:
        return SecretStr(normalize_database_url(value.get_secret_value()))


class Settings(DatabaseSettings):
    environment: Literal["development", "test", "production"] = "development"

    # Keyrings: "1:<base64 32 bytes>[,2:<base64 32 bytes>...]". The highest version is active.
    field_encryption_keys: SecretStr
    email_hash_keys: SecretStr

    # Shared secret for internal routes (tick, keepalive), sent in a header.
    internal_route_secret: SecretStr = Field(min_length=32)

    # Where the web app lives. Links in emails point here.
    app_base_url: str = "http://localhost:3000"

    # Where users get the source of the code that runs here (GNU AGPL section 13). A
    # modified copy that runs as a service must point this at its own source.
    source_code_url: str = "https://github.com/gaashg/valet-api"

    # The daily audit-log purge connects as its own role, app_retention: the server's own
    # role, app_rw in DATABASE_URL, may only add to the audit log and read it (design
    # review DR-5, migration 0018). Required in production. Unset elsewhere: the purge
    # uses DATABASE_URL.
    retention_database_url: SecretStr | None = None

    # --- Supabase Auth (design 6.4) ---------------------------------------------------
    # Optional so that tests and local tools run without them; required in production.
    supabase_url: str | None = None
    supabase_secret_key: SecretStr | None = None
    # Supabase Auth stores u<hash>@<this domain> instead of the real email. Use a domain
    # you control that receives no mail, so a misdirected email reaches nobody.
    auth_alias_domain: str | None = None
    # From the Send Email hook settings in Supabase: "v1,whsec_<base64>".
    send_email_hook_secret: SecretStr | None = None
    # The private Supabase Storage bucket for parking-lot plans. Create it once with
    # `python -m app.cli create-storage-bucket`.
    storage_bucket: str = "parking-maps"
    # The least time, in seconds, an answer may take (app/timefloor.py), so its speed
    # doesn't tell whether an account exists. The email routes wait on Supabase, our
    # email hook (Supabase gives it up to 5 s) and Gmail, so their floor is above 5 s.
    # Raise a floor when the log shows "time floor passed". 0 is off (tests only).
    auth_email_floor_seconds: float = Field(default=5.5, ge=0)
    auth_login_floor_seconds: float = Field(default=1.5, ge=0)

    # --- Outgoing email (Gmail SMTP with an app password) ---------------------------
    gmail_address: str | None = None
    gmail_app_password: SecretStr | None = None
    mail_from_name: str = "שכנייה"

    # --- Notifications (design 10) ----------------------------------------------------
    # Optional: without them the channel is off, and notifications stay in the app.
    # Make the VAPID pair with `python -m app.cli gen-vapid-keys`.
    vapid_private_key: SecretStr | None = None
    # Push services contact the sender here if something goes wrong: "mailto:..."
    vapid_subject: str | None = None
    # From BotFather. The username is the bot's name without the "@".
    telegram_bot_token: SecretStr | None = None
    telegram_bot_username: str | None = None
    # Telegram sends it back in a header with every update (setWebhook's secret_token).
    telegram_webhook_secret: SecretStr | None = Field(default=None, min_length=32)

    # The header that holds the visitor's address, for the per-address limits (CR-20).
    # Vercel sets x-real-ip itself, so a client can't fake it there. Anywhere else a
    # client can send any header, so the default there is "none": the socket address.
    # Set a header only behind a proxy that overwrites it.
    client_ip_header: Literal["x-real-ip", "x-vercel-forwarded-for", "none"] | None = None

    # Set by Vercel itself: "production", "preview" or "development". Never set by hand.
    vercel_env: str | None = None
    # Set by Vercel itself to "1" in its functions.
    vercel: str | None = None

    @field_validator("retention_database_url", mode="after")
    @classmethod
    def _normalize_retention(cls, value: SecretStr | None) -> SecretStr | None:
        return SecretStr(normalize_database_url(value.get_secret_value())) if value else None

    @model_validator(mode="after")
    def _production_needs_everything(self) -> "Settings":
        # A forgotten ENVIRONMENT must not turn the production checks off.
        if self.vercel_env == "production" and self.environment != "production":
            raise ValueError("ENVIRONMENT must be production on Vercel's production")
        if self.environment == "production":
            missing = [name for name in _REQUIRED_IN_PRODUCTION if getattr(self, name) is None]
            if missing:
                raise ValueError(f"missing in production: {', '.join(missing).upper()}")
            if not self.app_base_url.startswith("https://"):
                raise ValueError("APP_BASE_URL must be the web app's https:// address")
            if not (self.auth_email_floor_seconds and self.auth_login_floor_seconds):
                raise ValueError("the AUTH_*_FLOOR_SECONDS floors can't be 0 in production")
            from app.auth.webhooks import parse_secret  # it imports this module

            if self.send_email_hook_secret:  # never None here: checked just above
                # A malformed secret fails at startup, not at the first email.
                parse_secret(self.send_email_hook_secret.get_secret_value())
        return self

    @property
    def address_header(self) -> str | None:
        """The header to read the visitor's address from, or None for the socket address."""
        chosen = self.client_ip_header or ("x-real-ip" if self.vercel else "none")
        return None if chosen == "none" else chosen

    @property
    def supabase_auth_url(self) -> str | None:
        return f"{self.supabase_url.rstrip('/')}/auth/v1" if self.supabase_url else None


_REQUIRED_IN_PRODUCTION = (
    "retention_database_url",
    "supabase_url",
    "supabase_secret_key",
    "auth_alias_domain",
    "send_email_hook_secret",
    "gmail_address",
    "gmail_app_password",
)


@cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
