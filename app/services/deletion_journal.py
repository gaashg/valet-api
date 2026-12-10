# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The deletion journal: every deleted account, so a restore can delete it again (DR-6).

A backup restored after someone deleted their account brings the account back. Each
deletion (``delete_account``, and retention's ``remove_departed`` and ``remove_orphans``)
writes a row here, and the tick sends the system admin one Telegram line for it:
``deleted: <id> <yyyy-mm-dd>``, with no name, building or reason. The table covers a
restore while the database still exists; the Telegram lines cover a lost database.
``python -m app.cli reapply-deletions`` takes both (the restore steps live with the
backup, in a private repo).

A send that fails doesn't touch the deletion. The row stays unsent, the tick tries again,
and the first failure writes a security event, which alerts the system admin.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import DeletionJournal, Profile
from app.notify import channels as channel_config
from app.notify.telegram import TelegramResult
from app.services import security_events

log = logging.getLogger(__name__)

KEEP = timedelta(weeks=9)  # longer than the oldest backup (8 weeks)
LINES_PER_MESSAGE = 50  # well under Telegram's 4,096 characters


def record(db: Session, user_id: uuid.UUID, now: datetime) -> None:
    """In the deletion's transaction. The caller commits."""
    db.execute(
        insert(DeletionJournal)
        .values(user_id=user_id, deleted_at=now)
        .on_conflict_do_update(
            index_elements=["user_id"],
            set_={"deleted_at": now, "notified_at": None, "failed_at": None},
        )
    )


def line(row: DeletionJournal) -> str:
    """The same in Telegram and in ``list-deletions``: reapply-deletions reads both."""
    return f"deleted: {row.user_id} {row.deleted_at.astimezone(UTC):%Y-%m-%d}"


def send_due(db: Session, now: datetime) -> int:
    """Send the unsent rows to every system admin with Telegram. Commits. Returns how
    many rows were sent."""
    rows = list(
        db.scalars(
            sa.select(DeletionJournal)
            .where(DeletionJournal.notified_at.is_(None))
            .order_by(DeletionJournal.deleted_at, DeletionJournal.user_id)
        )
    )
    if not rows:
        return 0
    bot = channel_config.get_channels().telegram
    admins = [
        admin
        for admin in db.scalars(sa.select(Profile).where(Profile.is_system_admin))
        if admin.telegram_chat_id
    ]
    sent = 0
    for first in range(0, len(rows), LINES_PER_MESSAGE):
        chunk = rows[first : first + LINES_PER_MESSAGE]
        text = "\n".join(line(row) for row in chunk)
        delivered = False
        for admin in admins if bot else []:
            result = bot.send(admin.telegram_chat_id, text, quiet=True)
            if result == TelegramResult.GONE:
                admin.telegram_chat_id = None  # blocked the bot: unlink, as notifications do
            delivered = delivered or result == TelegramResult.SENT
        if delivered:
            for row in chunk:
                row.notified_at = now
            sent += len(chunk)
    new_failures = [row for row in rows if row.notified_at is None and row.failed_at is None]
    for row in new_failures:
        row.failed_at = now
    if new_failures:
        reason = "no_telegram" if bot is None or not admins else "send_failed"
        log.warning("deletion journal: %d lines not sent (%s)", len(new_failures), reason)
        security_events.record(
            db,
            security_events.DELETION_UNSENT,
            now,
            detail={"count": len(new_failures), "reason": reason},
        )
    db.commit()
    return sent


def ids(db: Session) -> list[uuid.UUID]:
    return list(db.scalars(sa.select(DeletionJournal.user_id)))


def lines(db: Session) -> list[str]:
    rows = db.scalars(
        sa.select(DeletionJournal).order_by(DeletionJournal.deleted_at, DeletionJournal.user_id)
    )
    return [line(row) for row in rows]


def purge(db: Session, now: datetime) -> int:
    """Rows older than KEEP, sent or not. The caller commits."""
    return db.execute(
        sa.delete(DeletionJournal).where(DeletionJournal.deleted_at < now - KEEP)
    ).rowcount
