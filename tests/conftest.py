# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Shared test setup.

Test settings come from fixed, throwaway keys set here, never from a developer's .env.
"""

import base64
import os

TEST_KEY_1 = base64.b64encode(bytes(range(32))).decode()
TEST_KEY_2 = base64.b64encode(bytes(range(32, 64))).decode()

_TEST_ENV = {
    "ENVIRONMENT": "test",
    # Nothing listens there. The timeout makes a test that reaches for it fail at once:
    # on some machines a refused local connection waits instead of failing.
    "DATABASE_URL": "postgresql://unused@localhost:1/unused?connect_timeout=2",
    "FIELD_ENCRYPTION_KEYS": f"1:{TEST_KEY_1}",
    "EMAIL_HASH_KEYS": f"1:{TEST_KEY_2}",
    "INTERNAL_ROUTE_SECRET": "test-internal-route-secret-0123456789abcdef",
    "APP_BASE_URL": "https://app.test.invalid",
    "SUPABASE_URL": "https://project.test.invalid",
    "SUPABASE_SECRET_KEY": "sb_secret_test",
    "AUTH_ALIAS_DOMAIN": "users.test.invalid",
    # No time floor, except in the tests of it (tests/db/test_time_floor.py).
    "AUTH_EMAIL_FLOOR_SECONDS": "0",
    "AUTH_LOGIN_FLOOR_SECONDS": "0",
    # Standard Webhooks secret: "v1,whsec_" + base64 of the HMAC key.
    "SEND_EMAIL_HOOK_SECRET": "v1,whsec_" + base64.b64encode(b"hook-secret-for-tests").decode(),
    "GMAIL_ADDRESS": "",
    "GMAIL_APP_PASSWORD": "",
    # Channels are off here; tests/fake_channels.py brings fakes.
    "VAPID_PRIVATE_KEY": "",
    "VAPID_SUBJECT": "",
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_BOT_USERNAME": "",
    "TELEGRAM_WEBHOOK_SECRET": "test-telegram-webhook-secret-0123456789",
    # As on Vercel: tests give each caller an address in X-Real-IP.
    "CLIENT_IP_HEADER": "x-real-ip",
}
# Override anything from the shell, so tests never pick up real secrets.
os.environ.update(_TEST_ENV)

# And never read .env: a blank value above means "unset", which pydantic-settings would
# fill from a developer's .env, real Gmail, push and Telegram secrets included. This
# covers the e2e server too, which imports this file.
from app.config import DatabaseSettings, Settings  # noqa: E402

for _settings in (DatabaseSettings, Settings):
    _settings.model_config["env_file"] = None


import pytest  # noqa: E402  (after the environment is set)


@pytest.fixture(autouse=True)
def _schema_gate_passed():
    """Tests without a database use app.main's app, which has none to read: its schema
    gate (app/api/schema_gate.py) starts as passed. tests/db/ builds its own app, with
    the gate as it is, and tests/db/test_schema_gate.py tests it."""
    from app.main import app

    app.state.schema.ready = True


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """Every test client shares one address; start each test with no hits counted."""
    from app.ratelimit import ALL_REQUESTS

    ALL_REQUESTS.reset()
