# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Supabase's Send Email hook (design 6.4, item 4)."""

import json
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.mail.sender import get_mailer
from app.models import Profile
from tests.db.conftest import Clock, emails_counted
from tests.fake_mail import FakeMailer
from tests.test_webhooks import sign

pytestmark = pytest.mark.db

ROUTE = "/api/internal/auth-email"


@pytest.fixture
def mailer(app: FastAPI) -> FakeMailer:
    fake = FakeMailer()
    app.dependency_overrides[get_mailer] = lambda: fake
    return fake


def payload(user_id: uuid.UUID, action: str = "signup") -> bytes:
    return json.dumps(
        {
            "user": {"id": str(user_id), "email": "u0123@users.test.invalid"},
            "email_data": {
                "token": "654321",
                "token_hash": "pkce_abc123",
                "redirect_to": "https://evil.example/steal",
                "email_action_type": action,
                "site_url": "https://app.test.invalid",
                "token_new": "",
                "token_hash_new": "",
            },
        }
    ).encode()


def post(client: TestClient, body: bytes, headers: dict[str, str] | None = None) -> httpx.Response:
    headers = sign(body, ts=int(time.time())) if headers is None else headers
    return client.post(ROUTE, content=body, headers=headers | {"content-type": "application/json"})


@pytest.mark.parametrize("action", ["signup", "magiclink", "recovery"])
def test_sends_to_the_real_email_with_our_link(
    client: TestClient, mailer: FakeMailer, resident: Profile, action: str
) -> None:
    response = post(client, payload(resident.user_id, action))
    assert response.status_code == 200
    assert response.json() == {}
    [(to, email)] = mailer.sent
    assert to == "dana@example.org"
    link = f"https://app.test.invalid/auth/confirm?token_hash=pkce_abc123&type={action}"
    assert link in email.text
    assert "654321" in email.text
    assert "evil.example" not in email.text + email.html  # redirect_to is ignored


def test_reauthentication_code(client: TestClient, mailer: FakeMailer, resident: Profile) -> None:
    assert post(client, payload(resident.user_id, "reauthentication")).status_code == 200
    [(_, email)] = mailer.sent
    assert "654321" in email.text
    assert "auth/confirm" not in email.text


def test_bad_signature_sends_nothing(
    client: TestClient, mailer: FakeMailer, resident: Profile
) -> None:
    body = payload(resident.user_id)
    forged = sign(body, ts=int(time.time()), key=b"not-the-hook-secret-key")
    response = post(client, body, forged)
    assert response.status_code == 401
    assert response.json()["error"]["http_code"] == 401
    assert mailer.sent == []


def test_replayed_old_call_is_rejected(
    client: TestClient, mailer: FakeMailer, resident: Profile
) -> None:
    body = payload(resident.user_id)
    response = post(client, body, sign(body, ts=int(time.time()) - 600))
    assert response.status_code == 401
    assert mailer.sent == []


def test_unknown_user(client: TestClient, mailer: FakeMailer, db: Session) -> None:
    response = post(client, payload(uuid.uuid4()))
    assert response.status_code == 404
    assert mailer.sent == []


def test_email_change_is_not_supported(
    client: TestClient, mailer: FakeMailer, resident: Profile
) -> None:
    response = post(client, payload(resident.user_id, "email_change"))
    assert response.status_code == 400
    assert mailer.sent == []


def test_bad_payload(client: TestClient, mailer: FakeMailer, db: Session) -> None:
    response = post(client, b'{"not": "a hook call"}')
    assert response.status_code == 400


def test_sending_failure_is_reported_to_supabase(
    client: TestClient, mailer: FakeMailer, resident: Profile
) -> None:
    mailer.broken = True
    response = post(client, payload(resident.user_id))
    assert response.status_code == 500
    assert response.json()["error"]["message"] == "sending failed"


def test_nothing_is_sent_past_the_days_budget(
    client: TestClient, db: Session, clock: Clock, mailer: FakeMailer, resident: Profile
) -> None:
    emails_counted(db, 450, clock.now)
    response = post(client, payload(resident.user_id, "magiclink"))
    assert response.status_code == 429
    assert response.json()["error"]["message"] == "email budget used up"
    assert mailer.sent == []


def test_hook_is_not_in_the_api_document(client: TestClient) -> None:
    paths = client.get("/api/openapi.json").json()["paths"]
    assert not any(path.startswith("/api/internal") for path in paths)
