# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The day's email budget (CR-21): one Gmail account sends every email."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Building
from app.services import mail_budget
from tests.db.conftest import Clock, emails_counted

pytestmark = pytest.mark.db


def test_other_emails_leave_room_for_auth_emails(db: Session, clock: Clock) -> None:
    emails_counted(db, 349, clock.now)
    assert mail_budget.spend(db, mail_budget.OTHER, clock.now)
    assert not mail_budget.spend(db, mail_budget.OTHER, clock.now)
    assert mail_budget.spend(db, mail_budget.AUTH, clock.now)
    assert mail_budget.counted(db, clock.now) == 351


def test_auth_emails_stop_at_450_until_the_oldest_is_a_day_old(db: Session, clock: Clock) -> None:
    emails_counted(db, 1, clock.now - timedelta(hours=23))
    emails_counted(db, 449, clock.now)
    assert not mail_budget.spend(db, mail_budget.AUTH, clock.now)
    assert mail_budget.counted(db, clock.now) == 450
    later = clock.now + timedelta(hours=1, seconds=1)
    assert mail_budget.spend(db, mail_budget.AUTH, later)


def test_parallel_senders_never_pass_the_budget(
    engine: sa.Engine, db: Session, clock: Clock
) -> None:
    emails_counted(db, 445, clock.now)
    barrier = threading.Barrier(20)

    def one(_: int) -> bool:
        with Session(engine) as own:
            barrier.wait()
            return mail_budget.spend(own, mail_budget.AUTH, clock.now)

    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(one, range(20)))
    assert results.count(True) == 5
    assert mail_budget.counted(db, clock.now) == 450


def test_invite_emails_stop_at_30_a_building(db: Session, clock: Clock, building: Building) -> None:
    emails_counted(db, 29, clock.now, "mail:invite", f"building:{building.id}")
    assert mail_budget.spend_invite(db, building.id, clock.now)
    assert not mail_budget.spend_invite(db, building.id, clock.now)
    assert mail_budget.counted(db, clock.now) == 1  # the refused one counts nothing
