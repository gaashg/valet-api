# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Notifications (design 10): written with the action, sent right after it.

1. ``notify`` adds the row in the action's transaction and puts its id in the session's
   outbox. A notification is never lost: the center shows it even if sending fails.
2. After the commit, the route calls ``send_pending``, which sends each one at once.
3. The tick sends what is due later (``deliver_after``), and retries failures.

Channels: the app's center always. Then the preferred device channel, push or
Telegram, and the other one only when the preferred one isn't connected or fails
(open issue 7). Some kinds also go by email.

``delivery`` records the outcome per channel, and never the content (``Delivery``).
An email over the day's budget is ``skipped``, not ``failed``: no retry (CR-21).
"""

import hashlib
import json
import logging
import secrets
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, TypedDict
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.config import get_settings
from app.mail.sender import batch as mail_batch
from app.mail.sender import failure as mail_failure
from app.mail.templates import render as render_email
from app.models import Booking, Building, Notification, Profile, Role, Spot
from app.models.enums import BookingStatus, MemberRole, MemberStatus, NotificationChannel
from app.notify import channels as channel_config
from app.notify.messages import KINDS, Message, render, unreadable
from app.notify.telegram import Button, TelegramBot, TelegramResult
from app.notify.webpush import MAX_PLAINTEXT, PayloadTooLarge, PushResult, PushSender, Subscription
from app.services import mail_budget
from app.services.spots import active_residents_of, assigned_since
from app.strings import TELEGRAM
from app.text import cut_text
from app.timeslots import DEFAULT_TIMEZONE, Interval

log = logging.getLogger(__name__)

OUTBOX = "notification_outbox"
MAX_TRIES = 3
# Failures older than this are given up: a reminder that arrives an hour late misleads.
RETRY_FOR = timedelta(hours=1)
CENTER_DAYS = 14
CENTER_LIMIT = 100
MAX_DEVICES = 10
TELEGRAM_LINK_TTL = timedelta(minutes=10)
# Optional notifications and their defaults (design 10.2).
DEFAULT_PREFS: dict[str, bool] = {
    "spot_booked": True,
    "spot_vacated": False,  # design 7.7 item 4
    "guest_vacated": False,
}
DEVICE_CHANNELS = (NotificationChannel.PUSH, NotificationChannel.TELEGRAM)


class Delivery(TypedDict, total=False):
    """``Notification.delivery``: one flat record, the outcome per channel. Never content."""

    state: Literal["done", "retry"]  # "retry": the tick sends it again
    tries: int
    push: str  # PushResult: sent, failed, gone, too_large
    telegram: str  # TelegramResult: sent, failed, gone
    email: Literal["sent", "failed", "skipped"]  # skipped: the email budget ran out
    error: Literal["unreadable", "exception"]  # the last try raised


# --- writing -------------------------------------------------------------------------


def prefs_of(profile: Profile) -> dict[str, bool]:
    stored = profile.notification_prefs or {}
    return {key: bool(stored.get(key, default)) for key, default in DEFAULT_PREFS.items()}


# The channels a person chose (open issue 7): every notification goes to each of them.
# Kept in notification_prefs; missing means every channel, as before the choice existed.
CHANNELS_PREF = "channels"


def chosen_channels(profile: Profile) -> list[NotificationChannel]:
    stored = (profile.notification_prefs or {}).get(CHANNELS_PREF)
    if stored is None:
        return list(DEVICE_CHANNELS)
    return [channel for channel in DEVICE_CHANNELS if channel.value in stored]


def choose_channels(profile: Profile, channels: Iterable[NotificationChannel]) -> None:
    wanted = set(channels)
    values = [channel.value for channel in DEVICE_CHANNELS if channel in wanted]
    profile.notification_prefs = {**(profile.notification_prefs or {}), CHANNELS_PREF: values}


def channel_connected(profile: Profile, channel: NotificationChannel) -> None:
    """A channel the person just connected is chosen at once (open issue 7)."""
    current = chosen_channels(profile)
    if channel not in current:
        choose_channels(profile, [*current, channel])


MUTED = "notifications_muted"


@contextmanager
def muted(db: Session) -> Iterator[None]:
    """No one is told of what happens inside: ``reapply-deletions`` after a restore (DR-6).
    The people were told when the deletion first happened."""
    db.info[MUTED] = True
    try:
        yield
    finally:
        db.info.pop(MUTED, None)


def notify(
    db: Session,
    recipient_id: uuid.UUID,
    kind: str,
    content: dict[str, Any],
    *,
    building_id: uuid.UUID | None,
    now: datetime,
    dedupe_key: str | None = None,
    deliver_after: datetime | None = None,
) -> Notification | None:
    """Add a notification to the current transaction. ``None`` if ``dedupe_key`` was used,
    or inside ``muted``."""
    if kind not in KINDS:
        raise ValueError(f"unknown notification kind {kind}")
    if db.info.get(MUTED):
        return None
    row = Notification(
        id=uuid.uuid4(),  # known now, so the action's own flush order doesn't matter
        recipient_id=recipient_id,
        building_id=building_id,
        kind=kind,
        content=content,
        dedupe_key=dedupe_key,
        deliver_after=deliver_after,
        created_at=now,
    )
    if dedupe_key is not None:
        exists = db.scalar(sa.select(Notification.id).where(Notification.dedupe_key == dedupe_key))
        if exists is not None:
            return None
        try:  # two ticks at once: the unique key keeps one, the other skips
            with db.begin_nested():
                db.add(row)
                db.flush()
        except sa.exc.IntegrityError:
            return None
    else:
        db.add(row)
    db.info.setdefault(OUTBOX, []).append(row.id)
    return row


def _period(booking: Booking) -> dict[str, str]:
    period = Interval.of(booking.period)
    return {"start": period.start.isoformat(), "end": period.end.isoformat()}


def notify_spot_booked(db: Session, booking: Booking, spot: Spot, now: datetime) -> None:
    """To the spot's residents, unless they turned it off (design 10.2)."""
    content = {"spot": spot.number, **_period(booking)}
    for profile in _profiles(db, active_residents_of(db, spot) - {booking.user_id}):
        if prefs_of(profile)["spot_booked"]:
            notify(
                db,
                profile.user_id,
                "spot_booked",
                content,
                building_id=booking.building_id,
                now=now,
            )


def notify_spot_thanks(db: Session, booking: Booking, spot: Spot, name: str, now: datetime) -> None:
    """ "תודה" from the booker (design 11.1.5), to whoever held the spot when the booking
    started. The name shows only in the notification center (DR-13)."""
    start = Interval.of(booking.period).start
    content = {"spot": spot.number, **_period(booking), "name": name}
    for user_id in sorted(active_residents_of(db, spot) - {booking.user_id}):
        since = assigned_since(spot, user_id)
        if since is None or since <= start:
            notify(db, user_id, "spot_thanks", content, building_id=booking.building_id, now=now)


def notify_booking_undone(db: Session, booking: Booking, spot: Spot, now: datetime) -> None:
    """The booker undid a booking right after making it (open issue 19): whoever was
    told of it by ``notify_spot_booked`` hears it is off."""
    content = {"spot": spot.number, **_period(booking)}
    for profile in _profiles(db, active_residents_of(db, spot) - {booking.user_id}):
        if prefs_of(profile)["spot_booked"]:
            notify(
                db,
                profile.user_id,
                "spot_booking_undone",
                content,
                building_id=booking.building_id,
                now=now,
            )


def notify_spot_vacated(db: Session, booking: Booking, spot: Spot, now: datetime) -> None:
    """ "החנייה שלי התפנתה" (design 7.7 item 4), to residents who turned it on."""
    content = {"spot": spot.number, "ended": now.isoformat()}
    for profile in _profiles(db, active_residents_of(db, spot) - {booking.user_id}):
        if prefs_of(profile)["spot_vacated"]:
            notify(
                db,
                profile.user_id,
                "spot_vacated",
                content,
                building_id=booking.building_id,
                now=now,
            )


def notify_spot_overstay(db: Session, booking: Booking, spot: Spot, now: datetime) -> None:
    """The spot's residents, once, as a booking of it turns overstay (open issue 1)."""
    content = {"spot": spot.number, **_period(booking)}
    for profile in _profiles(db, active_residents_of(db, spot) - {booking.user_id}):
        notify(
            db,
            profile.user_id,
            "spot_overstay",
            content,
            building_id=booking.building_id,
            now=now,
        )


def notify_next_free(db: Session, overstay: Booking, spot: Spot, now: datetime) -> None:
    """ "פיניתי" on an overstay: each next booker who heard the spot was still taken
    hears it is free, while their booking hasn't ended (open issue 1).

    The warning's key is ``at-risk:<next booking>:<overstay>`` (``ending.warn_next_bookers``).
    """
    keys = db.scalars(
        sa.select(Notification.dedupe_key).where(
            Notification.kind == "next_booking_at_risk",
            Notification.dedupe_key.like(f"at-risk:%:{overstay.id}"),
        )
    ).all()
    ids = [uuid.UUID(key.split(":")[1]) for key in keys if key]
    if not ids:
        return
    following = db.scalars(
        sa.select(Booking).where(
            Booking.id.in_(ids),
            Booking.status.in_((BookingStatus.CONFIRMED, BookingStatus.ACTIVE)),
            Booking.user_id.is_not(None),
            sa.func.upper(Booking.period) > now,
        )
    ).all()
    for booking in following:
        notify(
            db,
            booking.user_id,
            "next_booking_free",
            {"spot": spot.number, **_period(booking)},
            building_id=booking.building_id,
            now=now,
            dedupe_key=f"free:{booking.id}:{overstay.id}",
        )


def notify_cancelled(
    db: Session, booking: Booking, spot: Spot, now: datetime, *, by_admin: bool
) -> None:
    """An owner or the admin cancelled: the booker hears, and with the admin the owners too."""
    content = {"spot": spot.number, "reason": booking.cancel_reason or "", **_period(booking)}
    building_id = booking.building_id
    if booking.user_id is not None:
        notify(db, booking.user_id, "booking_cancelled", content, building_id=building_id, now=now)
    if by_admin:
        for owner in active_residents_of(db, spot) - {booking.user_id}:
            notify(db, owner, "spot_booking_cancelled", content, building_id=building_id, now=now)


def notify_admins(db: Session, building_id: uuid.UUID, kind: str, now: datetime) -> None:
    admins = db.scalars(
        sa.select(Role.user_id).where(
            Role.building_id == building_id,
            Role.role == MemberRole.BUILDING_ADMIN,
            Role.status == MemberStatus.ACTIVE,
        )
    )
    for admin_id in admins:
        notify(db, admin_id, kind, {}, building_id=building_id, now=now)


def notify_system_admins(
    db: Session,
    kind: str,
    content: dict[str, Any],
    now: datetime,
    *,
    key: str | None = None,
    daily: bool = False,
) -> None:
    """At most one of a kind an hour to each system admin, so a job that keeps failing
    doesn't fill their phone; with ``daily``, one a day in Israel. ``key`` splits a kind,
    as one per security alert (DR-8)."""
    admins = db.scalars(sa.select(Profile.user_id).where(Profile.is_system_admin))
    name = kind if key is None else f"{kind}:{key}"
    period = f"{now.astimezone(ZoneInfo(DEFAULT_TIMEZONE)):%Y%m%d}" if daily else f"{now:%Y%m%d%H}"
    for admin_id in admins:
        dedupe = f"{name}:{admin_id}:{period}"
        notify(db, admin_id, kind, content, building_id=None, now=now, dedupe_key=dedupe)


# --- sending -------------------------------------------------------------------------


def _profiles(db: Session, ids: Iterable[uuid.UUID | None]) -> list[Profile]:
    wanted = {i for i in ids if i is not None}
    if not wanted:
        return []
    return list(db.scalars(sa.select(Profile).where(Profile.user_id.in_(wanted))))


def _zone(db: Session, building_id: uuid.UUID | None) -> ZoneInfo:
    building = db.get(Building, building_id) if building_id else None
    return ZoneInfo(building.timezone if building and building.timezone else DEFAULT_TIMEZONE)


def message_of(db: Session, row: Notification, now: datetime, *, in_app: bool = False) -> Message:
    return render(row.kind, row.content, _zone(db, row.building_id), now, in_app=in_app)


def connected(profile: Profile, channels: channel_config.Channels) -> list[NotificationChannel]:
    """The device channels that can reach this person, the preferred one first: the
    order a fallback tries them in."""
    available = []
    if channels.push and profile.push_subscriptions:
        available.append(NotificationChannel.PUSH)
    if channels.telegram and profile.telegram_chat_id:
        available.append(NotificationChannel.TELEGRAM)
    available.sort(key=lambda channel: channel != profile.preferred_channel)
    return available


def _absolute(path: str) -> str:
    return get_settings().app_base_url.rstrip("/") + path


# The notification center has the whole text, and a tap opens it.
PUSH_BODY_CHARS = 200


def push_payload(row: Notification, message: Message) -> bytes:
    return json.dumps(
        {
            "title": message.title,
            "body": cut_text(message.body, PUSH_BODY_CHARS),
            "url": message.url,
            "tag": str(row.id),
            "silent": message.kind.quiet,
            # Buttons where the phone shows them (Android); a tap opens its own path.
            "actions": [{"action": a.key, "title": a.label} for a in message.actions],
            "urls": {a.key: a.url for a in message.actions},
        },
        ensure_ascii=False,
    ).encode()


def _push(profile: Profile, row: Notification, message: Message, sender: PushSender) -> str:
    payload = push_payload(row, message)
    if len(payload) > MAX_PLAINTEXT:
        # The same for every device, and the same next time: not a device's fault, and
        # not worth a retry. The next channel still goes out.
        log.warning("push payload too large: %d bytes, kind %s", len(payload), row.kind)
        return PushResult.TOO_LARGE.value
    results = []
    kept = []
    for item in profile.push_subscriptions or []:
        subscription = Subscription(item["endpoint"], item["p256dh"], item["auth"])
        try:
            result = sender.send(subscription, payload, urgent=message.kind.urgent)
        except PayloadTooLarge:
            result = PushResult.TOO_LARGE
        except ValueError:  # keys that can't be used: drop this device
            result = PushResult.GONE
        results.append(result)
        if result != PushResult.GONE:
            kept.append(item)
    if len(kept) != len(profile.push_subscriptions or []):
        profile.push_subscriptions = kept or None
    for result in (PushResult.SENT, PushResult.FAILED, PushResult.TOO_LARGE):
        if result in results:
            return result.value
    return PushResult.GONE.value


def _telegram(profile: Profile, chat_id: str, message: Message, bot: TelegramBot) -> str:
    text = f"{message.title}\n{message.body}" if message.body else message.title
    url = _absolute(message.url)
    rows: list[list[Button]] = []
    # Telegram accepts only public https addresses in buttons.
    if url.startswith("https://"):
        rows.append([Button(a.label, _absolute(a.url)) for a in message.actions])
        rows.append([Button(TELEGRAM["open"], url)])
    result = bot.send(chat_id, text, rows=rows, quiet=message.kind.quiet)
    if result == TelegramResult.GONE:
        profile.telegram_chat_id = None
    return result.value


def _email(
    db: Session,
    profile: Profile,
    row: Notification,
    message: Message,
    template: str,
    now: datetime,
) -> str:
    if not mail_budget.spend(db, mail_budget.OTHER, now):
        log.warning("notification email skipped: the day's email budget is used up")
        return "skipped"
    building = db.get(Building, row.building_id) if row.building_id else None
    values = {
        "building": building.name if building else "",
        "link": _absolute(message.url),
        "text": message.body,
    }
    try:
        channel_config.get_channels().mailer.send(profile.email, render_email(template, **values))
    except Exception as error:
        log.warning("notification email failed (%s)", mail_failure(error))
        return "failed"
    return "sent"


def _send(
    profile: Profile,
    row: Notification,
    message: Message,
    channel: NotificationChannel,
    channels: channel_config.Channels,
) -> str | None:
    if channel == NotificationChannel.PUSH and channels.push:
        return _push(profile, row, message, channels.push)
    if channel == NotificationChannel.TELEGRAM and channels.telegram and profile.telegram_chat_id:
        return _telegram(profile, profile.telegram_chat_id, message, channels.telegram)
    return None


def deliver(db: Session, row: Notification, now: datetime, *, every_channel: bool = False) -> None:
    """Send one notification to its channels, and record the outcome. No commit.

    It goes to each connected channel the person chose (open issue 7). When none of
    them took it (failed, or not connected), the first other connected channel that
    works does. A person who chose none gets it only in the center, and by email for
    the kinds that email. ``every_channel`` sends to each connected channel, chosen or
    not (the test message).
    """
    channels = channel_config.get_channels()
    record: dict[str, Any] = dict(row.delivery or {})
    record.pop("error", None)  # an earlier try that raised
    profile = db.get(Profile, row.recipient_id)
    if profile is None or profile.blocked_at is not None:
        # Gone, or blocked by "not me" (decision 31): the email is perhaps no longer
        # theirs. The center keeps it for when the account opens again.
        row.delivery = {**record, "state": "done"}
        return
    try:
        message = message_of(db, row, now)
    except Exception as error:
        raise Unreadable from error
    retry = False
    if not any(record.get(channel) == "sent" for channel in DEVICE_CHANNELS):
        reachable = connected(profile, channels)
        wanted = list(DEVICE_CHANNELS) if every_channel else chosen_channels(profile)
        first = [channel for channel in reachable if channel in wanted]
        # Only for a person who chose a channel: none chosen means none.
        fallback = [channel for channel in reachable if channel not in first] if wanted else []
        for channel in first:
            outcome = _send(profile, row, message, channel, channels)
            if outcome is not None:
                record[channel.value] = outcome
        for channel in fallback:
            if any(record.get(c) == "sent" for c in DEVICE_CHANNELS):
                break
            outcome = _send(profile, row, message, channel, channels)
            if outcome is not None:
                record[channel.value] = outcome
        if not any(record.get(channel) == "sent" for channel in DEVICE_CHANNELS):
            retry = any(record.get(channel) == "failed" for channel in DEVICE_CHANNELS)
    template = message.kind.email
    device_sent = any(record.get(channel) == "sent" for channel in DEVICE_CHANNELS)
    fallback = message.kind.email_fallback
    last_try = record.get("tries", 0) + 1 >= MAX_TRIES
    # A device that failed for now gets another try first, but not past the last one.
    if template is None and fallback and not device_sent and (not retry or last_try):
        template = fallback
    if template and record.get("email") != "sent":
        record["email"] = _email(db, profile, row, message, template, now)
        retry = retry or record["email"] == "failed"
    record["tries"] = record.get("tries", 0) + 1
    record["state"] = "retry" if retry and record["tries"] < MAX_TRIES else "done"
    row.delivery = record


class Unreadable(Exception):
    """A stored notification that doesn't decrypt or render. It fails the same way on
    every try, so it is never tried again."""


def _claim_one(
    db: Session, condition: sa.ColumnElement[bool], skip: set[uuid.UUID]
) -> uuid.UUID | None:
    """The next row to send, locked until the caller commits, so that a tick and a
    request never send the same one. One at a time: a commit releases every lock the
    transaction holds (CR-6, CR-7). Only the id, so a row that doesn't decrypt is
    caught by the caller."""
    query = sa.select(Notification.id).where(condition)
    if skip:
        query = query.where(Notification.id.not_in(skip))
    return db.scalar(
        query.order_by(Notification.created_at).limit(1).with_for_update(skip_locked=True)
    )


def _failed(
    db: Session, condition: sa.ColumnElement[bool], row_id: uuid.UUID, error: Exception
) -> None:
    """Record a delivery that raised: a try like any failed one, or the end of it.

    The rollback released the row's lock, so another sender may have claimed it since,
    and even sent it. Claim it again on the same terms first: if it's taken or no longer
    due, it isn't ours to record (CR-6, coder-response-3)."""
    log.error("delivering a notification failed (%s)", type(error).__name__)
    claimed = db.execute(
        sa.select(Notification.delivery)
        .where(condition, Notification.id == row_id)
        .with_for_update(skip_locked=True)
    ).first()
    if claimed is None:
        db.rollback()
        return
    record = dict(claimed.delivery or {})
    record["tries"] = record.get("tries", 0) + 1
    final = isinstance(error, Unreadable) or record["tries"] >= MAX_TRIES
    record["state"] = "done" if final else "retry"
    record["error"] = "unreadable" if isinstance(error, Unreadable) else "exception"
    db.execute(
        sa.update(Notification)
        .where(Notification.id == row_id)
        .values(delivery=record)
        .execution_options(synchronize_session=False)
    )
    db.commit()


def _deliver_each(db: Session, condition: sa.ColumnElement[bool], limit: int, now: datetime) -> int:
    """Claim, deliver and commit one row at a time, so a crash loses nothing and sends
    nothing twice, and one bad row doesn't hold up the rest."""
    tried: set[uuid.UUID] = set()
    with mail_batch(channel_config.get_channels().mailer):
        while len(tried) < limit:
            row_id = _claim_one(db, condition, tried)
            if row_id is None:
                break
            tried.add(row_id)
            try:
                try:
                    row = db.get_one(Notification, row_id, populate_existing=True)
                except Exception as error:
                    raise Unreadable from error
                deliver(db, row, now)
                db.commit()
            except Exception as error:
                db.rollback()
                _failed(db, condition, row_id, error)
    return len(tried)


def _due(now: datetime) -> sa.ColumnElement[bool]:
    return sa.or_(Notification.deliver_after.is_(None), Notification.deliver_after <= now)


def send_pending(db: Session, now: datetime, limit: int | None = None) -> None:
    """Send what this request's committed transaction created. Never raises.

    With ``limit``, only the first ones go now, and the tick sends the rest: a message to
    the whole building shouldn't hold the request for a minute.
    """
    ids = db.info.pop(OUTBOX, [])
    if limit is not None:
        ids = ids[:limit]
    if not ids:
        return
    condition = sa.and_(
        Notification.id.in_(ids),
        Notification.delivery == sa.text("'{}'::jsonb"),
        _due(now),
    )
    try:
        _deliver_each(db, condition, len(ids), now)
    except Exception as error:  # the tick retries; the action itself already succeeded
        db.rollback()
        log.error("sending notifications failed (%s)", type(error).__name__)


def deliver_due(db: Session, now: datetime, limit: int = 50) -> int:
    """The tick: new ones that weren't sent (held, or the request failed), and retries."""
    state = Notification.delivery["state"].astext
    condition = sa.and_(
        _due(now),
        # A day after it was due: a held one (request hours) counts from its release.
        sa.func.coalesce(Notification.deliver_after, Notification.created_at)
        > now - timedelta(days=1),
        sa.or_(
            Notification.delivery == sa.text("'{}'::jsonb"),
            sa.and_(state == "retry", Notification.created_at > now - RETRY_FOR),
        ),
    )
    return _deliver_each(db, condition, limit, now)


def send_test(db: Session, profile: Profile, now: datetime) -> dict[str, str] | None:
    """A test message to every connected channel, at most one a minute (design 10.4).

    The outcome per channel, or ``None`` when one was already sent this minute.
    """
    key = f"test:{profile.user_id}:{now:%Y%m%d%H%M}"
    row = notify(db, profile.user_id, "test", {}, building_id=None, now=now, dedupe_key=key)
    if row is None:
        return None
    db.info.pop(OUTBOX, None)
    deliver(db, row, now, every_channel=True)
    db.commit()
    return {k: v for k, v in row.delivery.items() if k in {"push", "telegram"}}


# --- the center ----------------------------------------------------------------------


@dataclass(frozen=True)
class CenterItem:
    row: Notification
    message: Message


def _visible(user_id: uuid.UUID, now: datetime) -> sa.ColumnElement[bool]:
    return sa.and_(
        Notification.recipient_id == user_id,
        Notification.created_at > now - timedelta(days=CENTER_DAYS),
        _due(now),
    )


def center(db: Session, user_id: uuid.UUID, now: datetime) -> list[CenterItem]:
    rows = db.scalars(
        sa.select(Notification)
        .where(_visible(user_id, now))
        .order_by(Notification.created_at.desc())
        .limit(CENTER_LIMIT)
    )
    return [CenterItem(row, _readable(db, row, now)) for row in rows]


def _readable(db: Session, row: Notification, now: datetime) -> Message:
    """One row that doesn't render (an older content after a template change) shouldn't
    hide the rest of the list (CR-6)."""
    try:
        return message_of(db, row, now, in_app=True)
    except Exception as error:
        log.error("rendering a notification failed (%s)", type(error).__name__)
        return unreadable()


def unread_count(db: Session, user_id: uuid.UUID, now: datetime) -> int:
    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(Notification)
            .where(_visible(user_id, now), Notification.read_at.is_(None))
        )
        or 0
    )


def mark_read(db: Session, user_id: uuid.UUID, ids: list[uuid.UUID] | None, now: datetime) -> None:
    """Some, or all when ``ids`` is None."""
    query = sa.update(Notification).where(
        Notification.recipient_id == user_id, Notification.read_at.is_(None)
    )
    if ids is not None:
        query = query.where(Notification.id.in_(ids))
    db.execute(query.values(read_at=now))
    db.commit()


# --- channels on the profile ---------------------------------------------------------


def add_push_subscription(profile: Profile, endpoint: str, p256dh: str, auth: str) -> None:
    """One per device. The same endpoint again replaces the old keys."""
    others = [s for s in profile.push_subscriptions or [] if s["endpoint"] != endpoint]
    item = {"endpoint": endpoint, "p256dh": p256dh, "auth": auth}
    profile.push_subscriptions = [*others, item][-MAX_DEVICES:]


def remove_push_subscription(profile: Profile, endpoint: str) -> None:
    kept = [s for s in profile.push_subscriptions or [] if s["endpoint"] != endpoint]
    profile.push_subscriptions = kept or None


def _link_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def new_telegram_link(profile: Profile, now: datetime) -> tuple[str, datetime]:
    """A one-time token for the bot's start link, valid for 10 minutes (design 10.4)."""
    token = secrets.token_urlsafe(24)  # 32 characters; Telegram allows up to 64
    expires = now + TELEGRAM_LINK_TTL
    profile.telegram_link_hash = _link_hash(token)
    profile.telegram_link_expires_at = expires
    return token, expires


def use_telegram_link(db: Session, token: str, chat_id: str, now: datetime) -> Profile | None:
    """Link the chat to the token's account, once. ``None`` if the token isn't valid."""
    profile = db.scalar(
        sa.select(Profile)
        .where(
            Profile.telegram_link_hash == _link_hash(token),
            Profile.telegram_link_expires_at > now,
        )
        .with_for_update()
    )
    if profile is None:
        return None
    profile.telegram_chat_id = chat_id
    profile.telegram_link_hash = None
    profile.telegram_link_expires_at = None
    return profile
