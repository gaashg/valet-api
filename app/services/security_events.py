# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Security events: what happened, and the alerts the tick raises (design review DR-8).

Written by the server only, kept 90 days. Each row says what happened, when, and to whom
if known (an internal id), with a small ``detail`` that is never personal: a route
template, an error code, an exception class and a code line. No addresses, emails,
tokens or messages.

- A wrong guess (a password, an email code, a two-factor code, a guest link) is one row
  each, so the tick can count them. ``app/api/watch.py`` writes them, and the 403s and
  429s, from the error a route raised.
- A 403 or a 429 is at most one row per person (or per route, with no person) and route
  in 10 minutes, so a client in a loop can't fill the table.
- A password change, a two-factor setup, "log out everywhere", an email change, an
  account blocked by "not me", a data export, the kill switch and a failed tick job are
  written where they happen. A blocked account also alerts the system admin at once.

The in-memory limit on every route (``app/middleware.py``) isn't written: it is there to
keep floods away from the database.
"""

import logging
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import SecurityEvent
from app.services import notifications

log = logging.getLogger(__name__)

KEEP_DAYS = 90
DEDUPE_SECONDS = 10 * 60

LOGIN_FAILED = "login_failed"  # a wrong password or email code
MFA_FAILED = "mfa_failed"
GUEST_LINK_INVALID = "guest_link_invalid"
FORBIDDEN = "forbidden"  # any 403
RATE_LIMITED = "rate_limited"  # any 429 a route answered
PASSWORD_CHANGED = "password_changed"  # noqa: S105  # an event name
MFA_ENROLLED = "mfa_enrolled"
SESSIONS_ENDED = "sessions_ended"  # one person's "log out everywhere"
EMAIL_CHANGED = "email_changed"  # an account's email address changed (decision 30)
ACCOUNT_BLOCKED = "account_blocked"  # the old address's "not me" link (decision 31)
ALL_SESSIONS_ENDED = "all_sessions_ended"  # the kill switch (app/cli.py)
DATA_EXPORT = "data_export"  # DR-12
TICK_FAILED = "tick_failed"
DELETION_UNSENT = "deletion_unsent"  # a deletion journal line Telegram didn't take (DR-6)
AUTH_HOLD = "auth_hold"  # Supabase Auth's 429 paused every sign-in (app/services/auth_hold)

KINDS = frozenset(
    {
        LOGIN_FAILED,
        MFA_FAILED,
        GUEST_LINK_INVALID,
        FORBIDDEN,
        RATE_LIMITED,
        PASSWORD_CHANGED,
        MFA_ENROLLED,
        SESSIONS_ENDED,
        EMAIL_CHANGED,
        ACCOUNT_BLOCKED,
        ALL_SESSIONS_ENDED,
        DATA_EXPORT,
        TICK_FAILED,
        DELETION_UNSENT,
        AUTH_HOLD,
    }
)

# An error code that means a wrong guess, and its event.
WRONG_GUESSES = {
    "INVALID_CREDENTIALS": LOGIN_FAILED,
    "INVALID_LINK": LOGIN_FAILED,
    "MFA_INVALID_CODE": MFA_FAILED,
    "PASS_INVALID": GUEST_LINK_INVALID,
}

SEARCH_ROUTES = ("/api/search", "/api/search/count")

_APP = Path(__file__).resolve().parents[1]  # the app package
_ROOT = _APP.parent


def record(
    db: Session,
    kind: str,
    now: datetime,
    *,
    user_id: uuid.UUID | None = None,
    building_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
    dedupe: str | None = None,
) -> None:
    """Add an event. The caller commits. With ``dedupe``, a second event of this kind
    with the same ``dedupe`` in the same 10 minutes is dropped."""
    if kind not in KINDS:
        raise ValueError(f"unknown security event {kind}")
    values: dict[str, Any] = {
        "kind": kind,
        "created_at": now,
        "user_id": user_id,
        "building_id": building_id,
        "detail": detail,
    }
    if dedupe is not None:
        slot = int(now.timestamp()) // DEDUPE_SECONDS
        values["dedupe_key"] = f"{kind}:{dedupe}:{slot}"
    db.execute(insert(SecurityEvent).values(**values).on_conflict_do_nothing())


def where(error: BaseException) -> str | None:
    """The file and line that raised, inside the app if any frame is: "app/x.py:12".

    Never the message or the source line: both can hold values.
    """
    frames = traceback.extract_tb(error.__traceback__)
    if not frames:
        return None
    ours = [f for f in frames if Path(f.filename).resolve().is_relative_to(_APP)]
    frame = (ours or frames)[-1]
    path = Path(frame.filename).resolve()
    name = path.relative_to(_ROOT).as_posix() if path.is_relative_to(_ROOT) else path.name
    return f"{name}:{frame.lineno}"


def tick_failed(db: Session, job: str, error: BaseException, now: datetime) -> None:
    """Keep what the system screen shows about a failed job. The caller commits."""
    detail = {"job": job, "error": type(error).__name__, "at": where(error)}
    record(db, TICK_FAILED, now, detail=detail)


# --- alerts (DR-8 item 3) ------------------------------------------------------------


@dataclass(frozen=True)
class Alert:
    name: str  # the key in app/strings.py SECURITY_ALERTS, and in the dedupe key
    kind: str
    threshold: int
    per_user: bool = False  # the most on one account, not the total
    routes: tuple[str, ...] = ()  # only events on these routes


ALERTS = (
    Alert("failed_logins", LOGIN_FAILED, 20),
    Alert("mfa_codes", MFA_FAILED, 5, per_user=True),
    Alert("search_limit", RATE_LIMITED, 1, routes=SEARCH_ROUTES),  # DR-1
    Alert("guest_links", GUEST_LINK_INVALID, 20),
    Alert("deletion_lines", DELETION_UNSENT, 1),  # DR-6
    Alert("auth_hold", AUTH_HOLD, 1),  # open issue 10
)
WINDOW = timedelta(hours=1)


def _count(db: Session, alert: Alert, now: datetime) -> int:
    query = sa.select(sa.func.count()).where(
        SecurityEvent.kind == alert.kind, SecurityEvent.created_at > now - WINDOW
    )
    if alert.routes:
        query = query.where(SecurityEvent.detail["route"].astext.in_(alert.routes))
    if not alert.per_user:
        return db.scalar(query) or 0
    per_user = query.where(SecurityEvent.user_id.is_not(None)).group_by(SecurityEvent.user_id)
    return db.scalar(sa.select(sa.func.max(per_user.subquery().c[0]))) or 0


def check(db: Session, now: datetime) -> int:
    """Tell the system admins about each threshold crossed in the last hour, at most once
    an hour for each. Returns the number crossed. The tick sends them."""
    crossed = 0
    for alert in ALERTS:
        count = _count(db, alert, now)
        if count >= alert.threshold:
            crossed += 1
            notifications.notify_system_admins(
                db, "security_alert", {"alert": alert.name, "n": count}, now, key=alert.name
            )
    db.commit()
    return crossed


def purge(db: Session, now: datetime) -> int:
    """Delete events older than KEEP_DAYS. The caller commits."""
    cutoff = now - timedelta(days=KEEP_DAYS)
    return db.execute(sa.delete(SecurityEvent).where(SecurityEvent.created_at < cutoff)).rowcount
