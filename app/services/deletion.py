# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Deleting an account from the profile screen (design 6.6, item 3).

The person leaves every building at once, as when an admin marks them as left: future
bookings, guest links and open requests end, and their spots are released. Then the
profile goes, with its roles, notifications and channels (the foreign keys cascade).
Past bookings stay, with no link to the person, until their retention time ends.

The system admin can't delete their own account: first move the flag to someone else
(``python -m app.cli revoke-system-admin``). A building admin needs two-factor login,
like every admin action.
"""

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.auth.gotrue import AuthServiceError, AuthServiceUnavailable, GoTrueClient
from app.errors import ApiError
from app.models import Profile, Role
from app.models.enums import MemberRole, MemberStatus
from app.services import audit, deletion_journal, join_requests, members, notifications

log = logging.getLogger(__name__)


def delete_account(
    db: Session, user_id: uuid.UUID, *, has_mfa: bool, gotrue: GoTrueClient, now: datetime
) -> None:
    """Delete the account, here and in Supabase Auth. Commits.

    Supabase Auth goes first, inside the transaction: if it fails, nothing here changes
    and the person can try again.
    """
    profile = db.get(Profile, user_id, with_for_update=True)
    if profile is None:
        return
    if profile.is_system_admin:
        raise ApiError(409, "SYSTEM_ADMIN_ACCOUNT")
    admin_role = db.scalar(
        sa.select(Role.user_id)
        .where(
            Role.user_id == user_id,
            Role.role == MemberRole.BUILDING_ADMIN,
            Role.status != MemberStatus.LEFT,
        )
        .limit(1)
    )
    if admin_role is not None and not has_mfa:
        raise ApiError(403, "MFA_REQUIRED")

    buildings = members.leave_all(db, user_id, reason="deleted", now=now)
    audit.record(
        db,
        action="account.deleted",
        entity="profile",
        entity_id=user_id,
        actor_id=user_id,
        change={"buildings": buildings},
    )
    email = profile.email
    db.execute(sa.delete(Profile).where(Profile.user_id == user_id))  # roles cascade
    join_requests.forget_email(db, email)  # any sent before the account existed
    deletion_journal.record(db, user_id, now)  # DR-6: a restore deletes it again
    db.flush()

    try:
        gotrue.admin_delete_user(user_id)
    except AuthServiceError as error:
        if error.status_code != 404:  # 404: already gone there
            db.rollback()
            log.warning("account deletion: auth delete failed: %s", error.status_code)
            raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    except AuthServiceUnavailable:
        db.rollback()
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    try:
        db.commit()
    except Exception:
        # Rare: the auth user is gone but the profile stayed. Nobody can log in to it;
        # the system admin removes the row by hand.
        log.error("account deletion: commit failed after the auth user was deleted")
        raise


@dataclass
class Reapplied:
    deleted: int = 0
    gone: int = 0  # no profile here: deleted before the backup, or never existed
    skipped: int = 0  # the system admin: revoke the flag first, then run again
    failed: int = 0  # Supabase Auth refused or was down: run again


def reapply(
    db: Session, user_ids: Iterable[uuid.UUID], *, gotrue: GoTrueClient, now: datetime
) -> Reapplied:
    """After a restore: delete again each account deleted since the backup (DR-6). The
    same path as deleting from the profile, with no notifications: the people were told
    the first time. Each account commits on its own, so a run that stops can be repeated.
    """
    result = Reapplied()
    for user_id in sorted(set(user_ids)):
        if db.get(Profile, user_id) is None:
            result.gone += 1
            continue
        try:
            with notifications.muted(db):
                delete_account(db, user_id, has_mfa=True, gotrue=gotrue, now=now)
        except ApiError as error:
            db.rollback()
            if error.code == "SYSTEM_ADMIN_ACCOUNT":
                result.skipped += 1
            else:
                result.failed += 1
            continue
        result.deleted += 1
    return result
