# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Routes that only other services call, each with its own proof of origin.

Not part of the public API document.
"""

import hmac
import logging
import uuid
from typing import Annotated, Any
from urllib.parse import urlencode

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from app.auth.access import DbSession
from app.auth.gotrue import get_gotrue
from app.auth.webhooks import InvalidSignature, WebhookVerifier, get_email_hook_verifier
from app.config import get_settings
from app.errors import ApiError
from app.mail.sender import Mailer, get_mailer
from app.mail.templates import render
from app.models import Profile
from app.models.enums import NotificationChannel
from app.notify import channels as channel_config
from app.services import ending, notifications, occupied, parking_requests, retention
from app.services.availability import expand_due_rules
from app.services.bookings import start_due_bookings
from app.strings import TELEGRAM
from app.timeslots import Now

log = logging.getLogger(__name__)

router = APIRouter(prefix="/internal", include_in_schema=False)

# Supabase's email_action_type -> our template. "email" is a sign-in code.
TEMPLATES = {
    "signup": "signup",
    "magiclink": "magiclink",
    "email": "magiclink",
    "recovery": "recovery",
    "reauthentication": "reauthentication",
}


class _HookUser(BaseModel):
    id: uuid.UUID


class _EmailData(BaseModel):
    email_action_type: str
    token: str = ""
    token_hash: str = ""


class SendEmailPayload(BaseModel):
    user: _HookUser
    email_data: _EmailData


async def _raw_body(request: Request) -> bytes:
    return await request.body()


def _hook_error(status: int, message: str) -> JSONResponse:
    """The error shape Supabase expects from a hook. The message reaches no user."""
    return JSONResponse({"error": {"http_code": status, "message": message}}, status_code=status)


def confirmation_link(link_type: str, token_hash: str) -> str:
    """Always the app's own address: redirect_to from Supabase is ignored (design 6.2)."""
    base = get_settings().app_base_url.rstrip("/")
    return f"{base}/auth/confirm?{urlencode({'token_hash': token_hash, 'type': link_type})}"


@router.post("/auth-email")
def send_auth_email(
    request: Request,
    body: Annotated[bytes, Depends(_raw_body)],
    db: DbSession,
    verifier: Annotated[WebhookVerifier, Depends(get_email_hook_verifier)],
    mailer: Annotated[Mailer, Depends(get_mailer)],
) -> Any:
    """Supabase's Send Email hook: Supabase knows only the alias, so we send the email.

    Must answer within 5 seconds, so the email is sent right here, not queued.
    """
    try:
        verifier.verify(body, request.headers)
    except InvalidSignature as error:
        log.warning("auth email hook: rejected call (%s)", error)
        return _hook_error(401, "invalid signature")
    try:
        payload = SendEmailPayload.model_validate_json(body)
    except ValidationError:
        return _hook_error(400, "unexpected payload")

    data = payload.email_data
    template = TEMPLATES.get(data.email_action_type)
    if template is None:  # email_change and invite are not part of the app
        log.warning("auth email hook: unsupported type %s", data.email_action_type)
        return _hook_error(400, "unsupported email type")

    profile = db.get(Profile, payload.user.id)
    if profile is None:
        log.warning("auth email hook: no profile for the user")
        return _hook_error(404, "unknown user")

    values = {"code": data.token}
    if template != "reauthentication":
        values["link"] = confirmation_link(data.email_action_type, data.token_hash)
    try:
        mailer.send(profile.email, render(template, **values))
    except Exception as error:  # any failure goes back to Supabase as an error
        log.error("auth email hook: sending failed (%s)", type(error).__name__)
        return _hook_error(500, "sending failed")
    return {}


def require_internal_secret(
    x_internal_secret: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """The shared secret pg_cron sends (design 4.1, 10.3).

    Vercel's scheduler can't set headers of its own: it sends ``CRON_SECRET`` as
    ``Authorization: Bearer <secret>``, so that form is accepted too.
    """
    expected = get_settings().internal_route_secret.get_secret_value().encode()
    given = x_internal_secret or ""
    if not given and authorization and authorization.startswith("Bearer "):
        given = authorization.removeprefix("Bearer ")
    if not hmac.compare_digest(given.encode(), expected):
        raise ApiError(401, "UNAUTHENTICATED")


def auth_admin() -> retention.AuthAdmin:
    """Supabase Auth, made only when someone is to be deleted. Tests replace this."""
    return get_gotrue


@router.post("/tick", dependencies=[Depends(require_internal_secret)])
def tick(
    db: DbSession, now: Now, auth: Annotated[retention.AuthAdmin, Depends(auth_admin)]
) -> dict[str, int]:
    """Called every 5 minutes. Each job is safe to run twice and catches up on its own.
    The daily jobs run in the first tick after 02:00 in Israel."""
    retention.heartbeat(db, now)
    return {
        "rules_expanded": expand_due_rules(db, now),
        "bookings_started": start_due_bookings(db, now),
        "reminders": ending.remind_ending(db, now),
        "ended": ending.remind_ended(db, now),
        "overstays": ending.mark_overstays(db, now),
        "next_warned": ending.warn_next_bookers(db, now),
        "overstays_closed": ending.close_old_overstays(db, now),
        "reports_expired": occupied.expire_reports(db, now),
        "requests_closed": parking_requests.expire_requests(db, now),
        "purged": retention.daily(db, now, auth),
        "notifications_sent": notifications.deliver_due(db, now),
    }


@router.get("/keepalive", dependencies=[Depends(require_internal_secret)])
def keepalive(db: DbSession) -> dict[str, bool]:
    """Daily, from Vercel's scheduler: a query, so Supabase doesn't pause the free
    project (design 10.3, item 4)."""
    db.execute(sa.text("SELECT 1"))
    return {"ok": True}


# --- the Telegram bot (design 10.4) --------------------------------------------------


class _TelegramChat(BaseModel):
    id: int
    type: str = "private"


class _TelegramMessage(BaseModel):
    chat: _TelegramChat
    text: str = ""


class TelegramUpdate(BaseModel):
    message: _TelegramMessage | None = None


def require_telegram_secret(
    x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
) -> None:
    """Telegram sends back the secret given to setWebhook (design 6.5)."""
    secret = get_settings().telegram_webhook_secret
    if secret is None:
        raise ApiError(404, "NOT_FOUND")
    given = (x_telegram_bot_api_secret_token or "").encode()
    if not hmac.compare_digest(given, secret.get_secret_value().encode()):
        raise ApiError(401, "UNAUTHENTICATED")


@router.post("/telegram", dependencies=[Depends(require_telegram_secret)])
def telegram_update(update: TelegramUpdate, db: DbSession, now: Now) -> dict[str, bool]:
    """ "Start" in the bot sends ``/start <token>``: link that chat to the token's account.

    Always answers 200, or Telegram sends the same update again and again.
    """
    bot = channel_config.get_channels().telegram
    message = update.message
    if bot is None or message is None or message.chat.type != "private":
        return {"ok": True}
    chat_id = str(message.chat.id)
    command, _, token = message.text.strip().partition(" ")
    if command != "/start":
        bot.send(chat_id, TELEGRAM["hello"])
        return {"ok": True}
    if not token:
        bot.send(chat_id, TELEGRAM["hello"])
        return {"ok": True}
    profile = notifications.use_telegram_link(db, token.strip(), chat_id, now)
    if profile is None:
        bot.send(chat_id, TELEGRAM["link_invalid"])
        return {"ok": True}
    if profile.preferred_channel != NotificationChannel.TELEGRAM and not profile.push_subscriptions:
        profile.preferred_channel = NotificationChannel.TELEGRAM
    db.commit()
    bot.send(chat_id, TELEGRAM["linked"])
    return {"ok": True}
