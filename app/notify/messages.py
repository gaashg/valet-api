# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""What each kind of notification says (design 10.2), from its stored content.

Content holds only what the text needs: spot numbers, times as UTC ISO strings, a
reason code, and the ids the links need. Texts are made when shown or sent, in the
building's time zone, so the notification center says "היום" or "מחר" relative to when
it is read.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.strings import (
    ACTIONS,
    CANCEL_REASONS,
    COUNT_WORDS,
    DAY_WORDS,
    NOTIFICATION_UNREADABLE,
    NOTIFICATIONS,
    NOTIFICATIONS_IN_APP,
    ONE_SPOT,
    OVERSTAY_NEXT,
    PROGRESS,
    RETENTION_FIELDS,
    SECURITY_ALERTS,
    SPOTS,
    WEEKDAYS,
)

# The buttons of a booking that is ending (design 10.2). The history screen opens the
# booking with its sheet; "extend" shows only when the content says the spot is free after.
_BOOKING = "/history?booking={booking}&do="
BOOKING_ACTIONS = (
    ("vacate", _BOOKING + "vacate"),
    ("extend", _BOOKING + "extend"),
    ("contact", _BOOKING + "contact"),
)
_REPORT = "/occupied/{report}"
REPORT_ACTIONS = (
    ("coming", _REPORT + "?answer=coming"),
    ("not_me", _REPORT + "?answer=not_me"),
)
# "החנייה שלי פנויה" books a spot, so the button opens a confirmation, never books.
_REQUEST = "/requests/{request}"
REQUEST_ACTIONS = (("offer", _REQUEST + "?do=offer"),)
# The guest's booking is ending: the app opens a ready message to share (design 7.10 item 15).
GUEST_ACTIONS = (("remind_guest", _BOOKING + "remind"),)
_GUEST = "/history?booking={booking}"


@dataclass(frozen=True)
class Kind:
    url: str  # where the item and the push open, inside the app; may hold {content keys}
    urgent: bool = False  # push "Urgency: high": wakes a sleeping phone at once
    quiet: bool = False  # no sound or vibration (design 10.2, "your spot was booked")
    email: str | None = None  # also sent by email, with this template
    # Sent by email, with this template, only when no device channel got it: for people
    # without push or Telegram, and for those who can't open the app anymore.
    email_fallback: str | None = None
    actions: tuple[tuple[str, str], ...] = ()  # (key, url): buttons, when the content fits


KINDS: dict[str, Kind] = {
    "booking_reminder": Kind(url="/", urgent=True, actions=BOOKING_ACTIONS),
    "guest_reminder": Kind(url="/history", urgent=True, actions=GUEST_ACTIONS),
    "spot_booked": Kind(url="/my-spot", quiet=True),
    "booking_cancelled": Kind(url="/search"),
    "spot_booking_cancelled": Kind(url="/my-spot"),
    "spot_booking_undone": Kind(url="/my-spot", quiet=True),
    "spot_thanks": Kind(url="/my-spot", quiet=True),
    "join_request": Kind(url="/admin/members"),
    "member_approved": Kind(url="/", email="member_approved"),
    "test": Kind(url="/settings"),
    "booking_ended": Kind(url="/", urgent=True, actions=BOOKING_ACTIONS),
    "guest_ended": Kind(url="/history", urgent=True, actions=GUEST_ACTIONS),
    "next_booking_at_risk": Kind(url="/history", urgent=True),
    # Open issue 1: the spot's holders, once an overstay starts; the next booker on "פיניתי".
    "spot_overstay": Kind(url="/my-spot"),
    "next_booking_free": Kind(url="/history", urgent=True),
    "spot_vacated": Kind(url="/my-spot"),
    "spot_occupied": Kind(url=_REPORT, urgent=True, actions=REPORT_ACTIONS),
    "spot_occupied_all": Kind(url=_REPORT, urgent=True, actions=REPORT_ACTIONS),
    "occupied_coming": Kind(url=_REPORT, urgent=True),
    "occupied_not_me": Kind(url=_REPORT, urgent=True),
    "parking_request": Kind(url=_REQUEST, actions=REQUEST_ACTIONS),
    "request_progress": Kind(url=_REQUEST),
    "request_spot_found": Kind(url=_REQUEST),
    "guest_parked": Kind(url=_GUEST),
    "guest_vacated": Kind(url=_GUEST),
    # Tenant change and messages from the building admin (design 7.3, 7.2 item 7, 10.2).
    "tenant_change_cancelled": Kind(url="/search", actions=(("search", "/search"),)),
    "spot_deactivated": Kind(url="/my-spot"),
    "spot_reactivated": Kind(url="/my-spot"),
    "spot_passed": Kind(url="/my-spot"),
    "member_left": Kind(url="/", email_fallback="member_left"),
    "building_message": Kind(url="/notifications", email_fallback="building_message"),
    "tick_failed": Kind(url="/system", urgent=True),
    "retention_changed": Kind(url="/system"),
    "security_alert": Kind(url="/system", urgent=True),
    "database_size": Kind(url="/system"),  # DR-14
    # Design review DR-12.
    "member_renamed": Kind(url="/admin/members"),
    "member_blocked": Kind(url="/admin/members", urgent=True),  # decision 31
    "data_exported": Kind(url="/settings", urgent=True, email_fallback="data_exported"),
}

# Content keys that hold a moment, shown as a time ("18:30").
TIME_KEYS = ("ended",)


@dataclass(frozen=True)
class Action:
    key: str
    label: str
    url: str


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    url: str
    kind: Kind
    actions: tuple[Action, ...] = ()


def _day(moment: datetime, zone: ZoneInfo, today: date) -> str:
    local = moment.astimezone(zone).date()
    offset = (local - today).days
    if offset == 0:
        return DAY_WORDS["today"]
    if offset == 1:
        return DAY_WORDS["tomorrow"]
    return f"{WEEKDAYS[local.weekday()]} {local.day}.{local.month}"


def _time(moment: datetime, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).strftime("%H:%M")


def period_text(start: datetime, end: datetime, zone: ZoneInfo, now: datetime) -> str:
    """ "היום 13:00–17:00". A period into the next day names that day too."""
    today = now.astimezone(zone).date()
    text = f"{_day(start, zone, today)} {_time(start, zone)}–{_time(end, zone)}"
    if end.astimezone(zone).date() != start.astimezone(zone).date():
        text = f"{_day(start, zone, today)} {_time(start, zone)} – {_day(end, zone, today)} "
        text += _time(end, zone)
    return text


def count_word(count: int) -> str:
    return COUNT_WORDS[count - 1] if 1 <= count <= len(COUNT_WORDS) else str(count)


def _counts(content: dict[str, Any], values: dict[str, str]) -> None:
    """{spots}: "חנייה" or "2 חניות"; {progress}: ", אחת מתוך שתיים", empty for one."""
    count = int(content["count"])
    values["spots"] = ONE_SPOT if count == 1 else SPOTS.format(count=count)
    found = int(content.get("found", 0))
    values["progress"] = (
        "" if count == 1 else PROGRESS.format(found=count_word(found), count=count_word(count))
    )


def _path(template: str, values: dict[str, str]) -> str | None:
    try:
        return template.format(**values)
    except KeyError:  # an older row without the id this link needs
        return None


def render(
    kind: str, content: dict[str, Any], zone: ZoneInfo, now: datetime, *, in_app: bool = False
) -> Message:
    """The text of a notification. ``in_app`` is the notification center's text, which
    may name a person; push, Telegram and email never get it (DR-13)."""
    values: dict[str, str] = {k: str(v) for k, v in content.items()}
    if "start" in content and "end" in content:
        start = datetime.fromisoformat(content["start"])
        end = datetime.fromisoformat(content["end"])
        values["when"] = period_text(start, end, zone, now)
        values["time"] = _time(end, zone)
    for key in TIME_KEYS:
        if key in content:
            values[key] = _time(datetime.fromisoformat(content[key]), zone)
    if "reason" in content:
        values["reason"] = CANCEL_REASONS.get(content["reason"], "")
    if "count" in content:
        _counts(content, values)
    if "retention" in content:
        values["retention"] = ", ".join(
            RETENTION_FIELDS[key].format(n=value)
            for key, value in content["retention"].items()
            if key in RETENTION_FIELDS
        )
    if "alert" in content:
        values["alert"] = SECURITY_ALERTS[content["alert"]].format(n=content.get("n", ""))
    template = (in_app and NOTIFICATIONS_IN_APP.get(kind)) or NOTIFICATIONS[kind]
    # The end of a booking: its usual last sentence, or what the next booking needs.
    values["tail"] = OVERSTAY_NEXT.get(content.get("next", ""), template.get("tail", ""))
    spec = KINDS[kind]
    actions = []
    for key, url in spec.actions:
        path = _path(url, values)
        if path is None or (key == "extend" and not content.get("extend")):
            continue
        actions.append(Action(key, ACTIONS[key], path))
    return Message(
        title=template["title"].format(**values),
        body=template["body"].format(**values).strip(),  # an empty reason leaves a space
        url=_path(spec.url, values) or "/",
        kind=spec,
        actions=tuple(actions),
    )


def unreadable() -> Message:
    return Message(
        title=NOTIFICATION_UNREADABLE["title"],
        body=NOTIFICATION_UNREADABLE["body"],
        url="/notifications",
        kind=Kind(url="/notifications"),
    )
