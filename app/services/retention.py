# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Retention: what is deleted, and when (design 6.6 items 2 and 4, 7.1).

Once a day, in the first tick after 02:00 in Israel:

- Each building's old rows go, by its effective retention values (the system admin's
  global value, then the building's, then the default): bookings that ended or were
  cancelled, closed building requests, notifications, guest links after they expire or
  are revoked. The audit log goes by the system admin's value alone (design review DR-4),
  on a connection of its own, as the database role app_retention (DR-5).
- Fixed times, in every building (design review DR-2): availability windows a day after
  they end, recurring rules a day after their last date, and invites 30 days after they
  were used or expired.
- A resident who left more than 30 days ago is removed from the building. Someone left
  with no building at all is deleted: their Supabase Auth user, then their profile. The
  database removes their notifications with it and unlinks their old bookings.
- An account with no role in any building is deleted 30 days after it lost its last one
  (CR-13): a rejected applicant, or someone who signed up and never joined.

Every tick also records that it ran, for the system admin's screen.

Rows that belong to no building (notifications about the account, entries of the setup
commands) use the global value, or the default.

``RETENTION`` lists every table with its rule; a test fails when a new table isn't in it.
"""

import calendar
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth.gotrue import AuthServiceError, AuthServiceUnavailable, GoTrueClient
from app.db import session as db_session
from app.models import (
    AuditLog,
    Availability,
    AvailabilityRule,
    Booking,
    Building,
    BuildingRequest,
    BuildingSettings,
    GuestPass,
    Invite,
    Notification,
    Profile,
    Role,
    SystemSetting,
)
from app.models.enums import BookingStatus, MemberStatus, RequestStatus
from app.services import attempts, deletion_journal, join_requests, security_events
from app.services.settings import audit_log_months, effective_settings, global_values
from app.timeslots import DEFAULT_TIMEZONE, local_today

log = logging.getLogger(__name__)

HEARTBEAT_KEY = "tick"  # updated_at: when the last tick ran
HEALTHY_KEY = "tick_ok"  # updated_at: when the last tick ran with every job passing
DAILY_KEY = "daily_jobs"  # value: the last local day the daily jobs ran, as an ordinal
DAILY_AFTER_HOUR = 2  # local time: a quiet hour, after the day's bookings ended
DAILY_RETRY = timedelta(hours=1)  # after the daily jobs failed
DEPARTED_DAYS = 30  # design 6.6 item 4
ORPHAN_DAYS = 30  # design 6.6 item 4: accounts with no role (CR-13)
WINDOW_DAYS = 1  # availability windows and rules, after they end (DR-2)
INVITE_DAYS = 30  # invites, after they were used or expired (DR-2)

# Every table, and how long its rows stay (design 6.6). A table missing here fails
# tests/db/test_retention.py, so a new table needs a rule, or a reason it has none.
RETENTION: dict[str, str] = {
    "bookings": "the building's retention_bookings_days after it ends or is cancelled",
    "building_requests": "the building's retention_requests_days after it closes",
    "notifications": "the building's retention_notifications_days; deleted with the account",
    "guest_passes": "the building's retention_guest_passes_days after it expires or is revoked",
    "audit_log": "the system admin's retention_audit_log_months (12 to 24)",
    "availability": f"{WINDOW_DAYS} day after the window ends",
    "availability_rules": f"{WINDOW_DAYS} day after valid_until; while live if it has none",
    "invites": f"{INVITE_DAYS} days after it was used or expired",
    "join_requests": f"{join_requests.KEEP.days} days after it was sent; gone once answered",
    "rate_hits": "until its window ends (services/attempts.py)",
    "security_events": f"{security_events.KEEP_DAYS} days; the user id stays after deletion",
    "deletion_journal": "9 weeks after the deletion, longer than the oldest backup (DR-6)",
    "roles": f"{DEPARTED_DAYS} days after the resident left; deleted with the account",
    "profiles": f"while the account lives; {ORPHAN_DAYS} days after its last role ends",
    "buildings": "exempt: while the building exists (no personal data)",
    "spots": "exempt: while the building exists; residents leave it with their role",
    "parking_maps": "exempt: while the building exists (no personal data)",
    "system_settings": "exempt: configuration (no personal data)",
}

ZONE = ZoneInfo(DEFAULT_TIMEZONE)

AuthAdmin = Callable[[], GoTrueClient]


def heartbeat(db: Session, now: datetime, key: str = HEARTBEAT_KEY) -> None:
    db.execute(
        insert(SystemSetting)
        .values(key=key, value=0, updated_at=now)
        .on_conflict_do_update(index_elements=["key"], set_={"updated_at": now})
    )
    db.commit()


def last_tick(db: Session, key: str = HEARTBEAT_KEY) -> datetime | None:
    row = db.get(SystemSetting, key)
    return row.updated_at if row else None


def claim_daily(db: Session, now: datetime) -> bool:
    """True once a local day, for the first tick after 02:00. Two ticks at once can't both
    win: the update runs only while the stored day is older. After a failed run
    (``release_daily``), the next try waits an hour."""
    if now.astimezone(ZONE).hour < DAILY_AFTER_HOUR:
        return False
    today = local_today(now, ZONE).toordinal()
    won = db.execute(
        insert(SystemSetting)
        .values(key=DAILY_KEY, value=today, updated_at=now)
        .on_conflict_do_update(
            index_elements=["key"],
            set_={"value": today, "updated_at": now},
            where=sa.and_(
                SystemSetting.value < today, SystemSetting.updated_at <= now - DAILY_RETRY
            ),
        )
        .returning(SystemSetting.key)
    ).first()
    db.commit()
    return won is not None


def release_daily(db: Session, now: datetime) -> None:
    """The daily jobs failed: they run again in an hour (CR-6), not tomorrow."""
    today = local_today(now, ZONE).toordinal()
    db.execute(
        sa.update(SystemSetting)
        .where(SystemSetting.key == DAILY_KEY, SystemSetting.value == today)
        .values(value=today - 1, updated_at=now)
    )
    db.commit()


def months_before(moment: datetime, months: int) -> datetime:
    index = moment.year * 12 + moment.month - 1 - months
    year, month = divmod(index, 12)
    day = min(moment.day, calendar.monthrange(year, month + 1)[1])
    return moment.replace(year=year, month=month + 1, day=day)


def _purge(
    db: Session,
    building_id: uuid.UUID | None,
    settings: BuildingSettings,
    now: datetime,
    *,
    with_building: bool,
) -> int:
    def days(count: int) -> datetime:
        return now - timedelta(days=count)

    def mine(column: sa.ColumnElement) -> sa.ColumnElement[bool]:
        return column == building_id if building_id else column.is_(None)

    deleted = 0
    if with_building:
        deleted += db.execute(
            sa.delete(Booking).where(
                Booking.building_id == building_id,
                Booking.status.in_([BookingStatus.COMPLETED, BookingStatus.CANCELLED]),
                sa.func.upper(Booking.period) < days(settings.retention_bookings_days),
            )
        ).rowcount
        deleted += db.execute(
            sa.delete(BuildingRequest).where(
                BuildingRequest.building_id == building_id,
                BuildingRequest.status != RequestStatus.OPEN,
                BuildingRequest.updated_at < days(settings.retention_requests_days),
            )
        ).rowcount
        cutoff = days(settings.retention_guest_passes_days)
        deleted += db.execute(
            sa.delete(GuestPass).where(
                GuestPass.building_id == building_id,
                sa.or_(GuestPass.expires_at < cutoff, GuestPass.revoked_at < cutoff),
            )
        ).rowcount
    deleted += db.execute(
        sa.delete(Notification).where(
            mine(Notification.building_id),
            Notification.created_at < days(settings.retention_notifications_days),
        )
    ).rowcount
    db.commit()
    return deleted


def purge_audit_log(now: datetime, months: int) -> int:
    """The audit log's old entries, in every building, by the system admin's value alone
    (DR-4). On a connection of its own, as app_retention: the server's role may only add
    to the log and read it (design 6.2, design review DR-5)."""
    with db_session.retention_session() as audit_db:
        deleted = audit_db.execute(
            sa.delete(AuditLog).where(AuditLog.created_at < months_before(now, months))
        ).rowcount
        audit_db.commit()
    return deleted


def _purge_fixed(db: Session, now: datetime) -> int:
    """What has a fixed retention time, in every building (DR-2). No row points at a
    window, and a window's ``rule_id`` is set to null when its rule goes."""
    deleted = db.execute(
        sa.delete(Availability).where(
            sa.func.upper(Availability.period) < now - timedelta(days=WINDOW_DAYS)
        )
    ).rowcount
    last_day = local_today(now, ZONE) - timedelta(days=WINDOW_DAYS)
    deleted += db.execute(
        sa.delete(AvailabilityRule).where(AvailabilityRule.valid_until < last_day)
    ).rowcount
    deleted += db.execute(
        sa.delete(Invite).where(
            sa.func.coalesce(Invite.used_at, Invite.expires_at) < now - timedelta(days=INVITE_DAYS)
        )
    ).rowcount
    deleted += join_requests.purge(db, now)
    deleted += security_events.purge(db, now)
    deleted += deletion_journal.purge(db, now)
    db.commit()
    return deleted


def purge(db: Session, now: datetime) -> int:
    """Delete what is past its retention time, in every building. Returns the row count."""
    deleted = 0
    audit_months = audit_log_months(db)
    for building in db.scalars(sa.select(Building).order_by(Building.created_at)):
        settings = effective_settings(db, building)
        deleted += _purge(db, building.id, settings, now, with_building=True)
    defaults = BuildingSettings.model_validate(BuildingSettings().model_dump() | global_values(db))
    deleted += _purge(db, None, defaults, now, with_building=False)
    deleted += _purge_fixed(db, now)
    deleted += attempts.purge(db, now)
    db.commit()
    return deleted + purge_audit_log(now, audit_months)


def remove_departed(db: Session, now: datetime, auth_admin: AuthAdmin) -> int:
    """Residents who left over 30 days ago lose their place in the building. Those left
    with no building are deleted. Returns how many people were deleted."""
    cutoff = now - timedelta(days=DEPARTED_DAYS)
    departed = sa.and_(Role.status == MemberStatus.LEFT, Role.status_changed_at < cutoff)
    people = list(db.scalars(sa.select(Role.user_id).where(departed).distinct()))
    deleted = 0
    for user_id in sorted(people):
        profile = db.get(Profile, user_id)
        staying = db.scalar(
            sa.select(Role.user_id).where(Role.user_id == user_id, sa.not_(departed)).limit(1)
        )
        if profile is None or profile.is_system_admin or staying:
            # Still has a place somewhere (or runs the system): only the old roles go.
            db.execute(sa.delete(Role).where(Role.user_id == user_id, departed))
            db.commit()
            continue
        outcome = _delete_account(db, user_id, auth_admin, "departed", now)
        if outcome is None:
            break
        deleted += outcome
    return deleted


def remove_orphans(db: Session, now: datetime, auth_admin: AuthAdmin) -> int:
    """Accounts with no role in any building are deleted ORPHAN_DAYS after they lost
    their last one (CR-13). The time is ``profiles.orphaned_at``: a rejection sets it, and
    this job sets it for an account it finds with no role and no time (one that signed up
    and never joined). Joining again clears it. Returns how many were deleted."""
    has_role = sa.exists().where(Role.user_id == Profile.user_id)
    db.execute(
        sa.update(Profile)
        .where(has_role, Profile.orphaned_at.is_not(None))
        .values(orphaned_at=None)
    )
    db.execute(
        sa.update(Profile).where(~has_role, Profile.orphaned_at.is_(None)).values(orphaned_at=now)
    )
    db.commit()
    due = sa.and_(
        ~has_role,
        Profile.orphaned_at < now - timedelta(days=ORPHAN_DAYS),
        Profile.is_system_admin.is_(False),
    )
    deleted = 0
    for user_id in sorted(db.scalars(sa.select(Profile.user_id).where(due))):
        # Checked again under a lock: a join that commits first keeps the account, and one
        # that comes later waits for this transaction, then finds no profile.
        if (
            db.scalar(
                sa.select(Profile.user_id).where(Profile.user_id == user_id, due).with_for_update()
            )
            is None
        ):
            db.rollback()
            continue
        outcome = _delete_account(db, user_id, auth_admin, "orphans", now)
        if outcome is None:
            break
        deleted += outcome
    return deleted


def _delete_account(
    db: Session, user_id: uuid.UUID, auth_admin: AuthAdmin, job: str, now: datetime
) -> bool | None:
    """Delete the person's Supabase Auth user, then their profile, and commit. Roles,
    notifications and the like go with the profile. True: deleted. False: Auth refused,
    and tomorrow finds them again. None: Auth is down, so the job stops for today."""
    # Auth first: if it fails, nothing here changed.
    try:
        auth_admin().admin_delete_user(user_id)
    except RuntimeError:
        pass  # Supabase Auth isn't set up here (local or tests): the profile only
    except AuthServiceError as error:
        if error.status_code != 404:  # 404: already gone
            log.warning("%s: auth delete failed: %s", job, error.status_code)
            db.rollback()
            return False
    except AuthServiceUnavailable:
        log.warning("%s: auth service unavailable", job)
        db.rollback()
        return None
    db.execute(sa.delete(Profile).where(Profile.user_id == user_id))
    deletion_journal.record(db, user_id, now)  # DR-6: a restore deletes it again
    db.commit()
    return True


def daily(db: Session, now: datetime, auth_admin: AuthAdmin) -> int:
    """Run the daily jobs if this tick is the day's first after 02:00. Returns the number
    of rows and people deleted, or 0 when it isn't time."""
    if not claim_daily(db, now):
        return 0
    try:
        return (
            purge(db, now)
            + remove_departed(db, now, auth_admin)
            + remove_orphans(db, now, auth_admin)
        )
    except Exception:
        db.rollback()
        release_daily(db, now)
        raise
