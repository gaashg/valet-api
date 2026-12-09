# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The notification center and the notification settings (design 10, screen 12.5.7).

Any signed-in person may use these, a pending member too: the approval is a
notification, so channels can be connected before it.
"""

import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter
from pydantic import AfterValidator, BaseModel, Field

from app.auth.access import ConsentedCaller, DbSession
from app.errors import ApiError, error_responses
from app.models.building import HOUR_MINUTE
from app.models.enums import NotificationChannel
from app.notify import channels as channel_config
from app.notify.webpush import b64url_decode
from app.services import notifications as service
from app.services import parking_requests
from app.timeslots import Now

router = APIRouter(prefix="/notifications", tags=["notifications"])
profile_router = APIRouter(prefix="/profile", tags=["notifications"])

# Browsers' push services. The server sends to the endpoint a browser gives it, so
# anything else is refused: an endpoint is never a way to make the server call elsewhere.
PUSH_HOSTS = (
    "fcm.googleapis.com",  # Chrome, Edge and Samsung Internet on Android
    ".push.apple.com",  # Safari, and home-screen apps on iOS 16.4+
    ".push.services.mozilla.com",  # Firefox
    ".notify.windows.com",  # Edge on Windows
)
MAX_ENDPOINT_LENGTH = 1024


# --- the center ----------------------------------------------------------------------


class NotificationOut(BaseModel):
    id: uuid.UUID
    kind: str
    title: str
    body: str
    url: str  # a path inside the app
    created_at: datetime
    read: bool


class NotificationsOut(BaseModel):
    items: list[NotificationOut]
    unread: int


class UnreadOut(BaseModel):
    unread: int


class ReadIn(BaseModel):
    # Leave out to mark everything as read.
    ids: list[uuid.UUID] | None = Field(default=None, max_length=service.CENTER_LIMIT)


@router.get("", response_model=NotificationsOut, responses=error_responses(401))
def list_notifications(caller: ConsentedCaller, db: DbSession, now: Now) -> NotificationsOut:
    """The last 14 days, newest first."""
    items = service.center(db, caller.user_id, now)
    return NotificationsOut(
        items=[
            NotificationOut(
                id=item.row.id,
                kind=item.row.kind,
                title=item.message.title,
                body=item.message.body,
                url=item.message.url,
                created_at=item.row.created_at,
                read=item.row.read_at is not None,
            )
            for item in items
        ],
        unread=sum(1 for item in items if item.row.read_at is None),
    )


@router.get("/unread", response_model=UnreadOut, responses=error_responses(401))
def unread(caller: ConsentedCaller, db: DbSession, now: Now) -> UnreadOut:
    """For the bell's badge."""
    return UnreadOut(unread=service.unread_count(db, caller.user_id, now))


@router.post("/read", response_model=UnreadOut, responses=error_responses(401, 422))
def mark_read(body: ReadIn, caller: ConsentedCaller, db: DbSession, now: Now) -> UnreadOut:
    service.mark_read(db, caller.user_id, body.ids, now)
    return UnreadOut(unread=service.unread_count(db, caller.user_id, now))


# --- settings ------------------------------------------------------------------------


class NotificationSettingsOut(BaseModel):
    # Only orders the fallback now: every notification goes to each channel in
    # ``channels`` (open issue 7). Kept for the web app before it.
    preferred_channel: NotificationChannel
    # The channels the person chose. Every channel until the person chooses.
    channels: list[NotificationChannel]
    # The optional notifications (design 10.2).
    spot_booked: bool
    spot_vacated: bool
    guest_vacated: bool
    # Parking requests (design 7.9 items 3-4): whether to be asked at all, the hours
    # (local), and "לא לקבל בקשות היום", which ends at midnight.
    requests: bool
    request_hours_start: str
    request_hours_end: str
    requests_muted_today: bool
    # Whether the server can send on each channel at all.
    push_available: bool
    telegram_available: bool
    # For PushManager.subscribe(applicationServerKey=...).
    vapid_public_key: str | None
    push_devices: int
    telegram_connected: bool


class NotificationSettingsIn(BaseModel):
    preferred_channel: NotificationChannel | None = None
    channels: list[NotificationChannel] | None = Field(default=None, max_length=2)
    spot_booked: bool | None = None
    spot_vacated: bool | None = None
    guest_vacated: bool | None = None
    requests: bool | None = None
    request_hours_start: str | None = Field(default=None, pattern=HOUR_MINUTE)
    request_hours_end: str | None = Field(default=None, pattern=HOUR_MINUTE)
    requests_muted_today: bool | None = None


def _settings(db: DbSession, caller: ConsentedCaller, now: datetime) -> NotificationSettingsOut:
    profile = caller.profile
    channels = channel_config.get_channels()
    prefs = service.prefs_of(profile)
    building = parking_requests.home_building(db, caller.user_id)
    asked = parking_requests.request_prefs(profile, building)
    return NotificationSettingsOut(
        preferred_channel=profile.preferred_channel,
        channels=service.chosen_channels(profile),
        spot_booked=prefs["spot_booked"],
        spot_vacated=prefs["spot_vacated"],
        guest_vacated=prefs["guest_vacated"],
        requests=asked.enabled,
        request_hours_start=asked.start,
        request_hours_end=asked.end,
        requests_muted_today=asked.muted(now, parking_requests.zone_for(building)),
        push_available=channels.push is not None,
        telegram_available=channels.telegram is not None,
        vapid_public_key=channels.push.keys.public_b64 if channels.push else None,
        push_devices=len(profile.push_subscriptions or []),
        telegram_connected=bool(profile.telegram_chat_id),
    )


@profile_router.get(
    "/notifications", response_model=NotificationSettingsOut, responses=error_responses(401)
)
def get_settings(caller: ConsentedCaller, db: DbSession, now: Now) -> NotificationSettingsOut:
    return _settings(db, caller, now)


@profile_router.patch(
    "/notifications", response_model=NotificationSettingsOut, responses=error_responses(401, 422)
)
def change_settings(
    body: NotificationSettingsIn, caller: ConsentedCaller, db: DbSession, now: Now
) -> NotificationSettingsOut:
    profile = caller.profile
    if body.preferred_channel is not None:
        profile.preferred_channel = body.preferred_channel
    if body.channels is not None:
        service.choose_channels(profile, body.channels)
    changes = body.model_dump(include=set(service.DEFAULT_PREFS), exclude_none=True)
    building = parking_requests.home_building(db, caller.user_id)
    changes |= parking_requests.pref_changes(
        profile,
        building,
        now,
        enabled=body.requests,
        start=body.request_hours_start,
        end=body.request_hours_end,
        muted_today=body.requests_muted_today,
    )
    if changes:
        profile.notification_prefs = {**(profile.notification_prefs or {}), **changes}
    db.commit()
    return _settings(db, caller, now)


def _push_endpoint(value: str) -> str:
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    allowed = any(host == h or (h.startswith(".") and host.endswith(h)) for h in PUSH_HOSTS)
    if parts.scheme != "https" or parts.port not in (None, 443) or not allowed:
        raise ValueError("not a known push service")
    return value


def _key_of_length(length: int):
    def check(value: str) -> str:
        try:
            raw = b64url_decode(value)
        except ValueError:
            raise ValueError("not base64url") from None
        if len(raw) != length:
            raise ValueError("wrong key length")
        return value

    return check


def _curve_point(value: str) -> str:
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64url_decode(value))
    except ValueError:
        raise ValueError("not a P-256 public key") from None
    return value


class PushKeys(BaseModel):
    # The browser's P-256 public key (65 bytes) and auth secret (16 bytes).
    p256dh: Annotated[
        str,
        Field(max_length=100),
        AfterValidator(_key_of_length(65)),
        AfterValidator(_curve_point),
    ]
    auth: Annotated[str, Field(max_length=40), AfterValidator(_key_of_length(16))]


PushEndpoint = Annotated[str, Field(max_length=MAX_ENDPOINT_LENGTH), AfterValidator(_push_endpoint)]


class PushSubscriptionIn(BaseModel):
    """``PushSubscription.toJSON()`` from the browser."""

    endpoint: PushEndpoint
    keys: PushKeys


class PushEndpointIn(BaseModel):
    endpoint: str = Field(max_length=MAX_ENDPOINT_LENGTH)


@profile_router.post(
    "/push",
    response_model=NotificationSettingsOut,
    responses=error_responses(401, 422, 503),
)
def add_push(
    body: PushSubscriptionIn, caller: ConsentedCaller, db: DbSession, now: Now
) -> NotificationSettingsOut:
    """This device gets push notifications. Up to 10 devices per person."""
    if channel_config.get_channels().push is None:
        raise ApiError(503, "CHANNEL_UNAVAILABLE")
    service.add_push_subscription(caller.profile, body.endpoint, body.keys.p256dh, body.keys.auth)
    service.channel_connected(caller.profile, NotificationChannel.PUSH)
    db.commit()
    return _settings(db, caller, now)


@profile_router.post(
    "/push/remove", response_model=NotificationSettingsOut, responses=error_responses(401, 422)
)
def remove_push(
    body: PushEndpointIn, caller: ConsentedCaller, db: DbSession, now: Now
) -> NotificationSettingsOut:
    """This device stops getting push notifications."""
    service.remove_push_subscription(caller.profile, body.endpoint)
    db.commit()
    return _settings(db, caller, now)


class TelegramLinkOut(BaseModel):
    link: str  # opens the bot; "Start" links the chat to this account
    expires_at: datetime


@profile_router.post(
    "/telegram", response_model=TelegramLinkOut, responses=error_responses(401, 503)
)
def link_telegram(caller: ConsentedCaller, db: DbSession, now: Now) -> TelegramLinkOut:
    """A one-time link to the bot, valid for 10 minutes (design 10.4)."""
    bot = channel_config.get_channels().telegram
    if bot is None:
        raise ApiError(503, "CHANNEL_UNAVAILABLE")
    token, expires = service.new_telegram_link(caller.profile, now)
    db.commit()
    return TelegramLinkOut(link=bot.link(token), expires_at=expires)


@profile_router.delete(
    "/telegram", response_model=NotificationSettingsOut, responses=error_responses(401)
)
def unlink_telegram(caller: ConsentedCaller, db: DbSession, now: Now) -> NotificationSettingsOut:
    profile = caller.profile
    profile.telegram_chat_id = None
    profile.telegram_link_hash = None
    profile.telegram_link_expires_at = None
    db.commit()
    return _settings(db, caller, now)


class TestOut(BaseModel):
    # Per connected channel: "sent", "failed" or "gone" (the device or chat is gone,
    # so it was removed). Missing: not connected.
    push: str | None = None
    telegram: str | None = None


@profile_router.post(
    "/notifications/test", response_model=TestOut, responses=error_responses(401, 429)
)
def send_test(caller: ConsentedCaller, db: DbSession, now: Now) -> TestOut:
    """A test notification to every connected channel. One a minute."""
    outcome = service.send_test(db, caller.profile, now)
    if outcome is None:
        raise ApiError(429, "RATE_LIMITED")
    return TestOut(**outcome)
