# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Retention in the tick: the heartbeat, the daily run, purging old rows and removing
residents who left (design 6.6 items 2 and 4, 7.1, 10.3).

``at(hour)`` counts from 10 December 2026, 00:00 UTC, which is 02:00 in Israel.
"""

import uuid
from datetime import datetime, time, timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.orm import Session

from app.api import internal
from app.db.base import Base
from app.models import (
    AuditLog,
    Availability,
    AvailabilityRule,
    Booking,
    Building,
    Invite,
    Notification,
    Profile,
    Role,
    Spot,
    SystemSetting,
)
from app.models.enums import BookingStatus, InviteKind, MemberRole, MemberStatus
from app.services import availability, members, retention
from app.services.members import MemberAction
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import at, tick
from tests.fake_gotrue import FakeGoTrue

pytestmark = pytest.mark.db

NOW = at(1)  # 03:00 in Israel


def make_building(db: Session, name: str, **settings: int) -> Building:
    building = Building(name=name, join_code=uuid.uuid4().hex[:8], settings=settings)
    db.add(building)
    db.commit()
    return building


def note(db: Session, user: Profile, building: Building | None, days_ago: float) -> uuid.UUID:
    row = Notification(
        recipient_id=user.user_id,
        building_id=building.id if building else None,
        kind="test",
        content={},
        created_at=NOW - timedelta(days=days_ago),
    )
    db.add(row)
    db.commit()
    return row.id


def audit(db: Session, building: Building | None, created_at: datetime) -> int:
    row = AuditLog(
        building_id=building.id if building else None,
        action="test",
        entity="test",
        created_at=created_at,
    )
    db.add(row)
    db.commit()
    return row.id


def booking(db: Session, spot: Spot, status: BookingStatus, ended_days_ago: float) -> uuid.UUID:
    end = NOW - timedelta(days=ended_days_ago)
    row = Booking(
        building_id=spot.building_id,
        spot_id=spot.id,
        period=Range(end - timedelta(hours=2), end, bounds="[)"),
        status=status,
    )
    db.add(row)
    db.commit()
    return row.id


def left(db: Session, building: Building, profile: Profile, days_ago: float) -> Role:
    member = make_member(db, building, profile, status=MemberStatus.LEFT)
    member.status_changed_at = NOW - timedelta(days=days_ago)
    db.commit()
    return member


def remaining(db: Session, model: type, ids: list) -> set:
    db.expire_all()
    return set(db.scalars(sa.select(model.id).where(model.id.in_(ids))))


def exists(db: Session, user: Profile) -> bool:
    user_id = user.user_id  # read before expiring: another session may have deleted it
    db.expire_all()
    return db.get(Profile, user_id) is not None


def roles(db: Session, user: Profile) -> list[uuid.UUID]:
    user_id = user.user_id  # read before expiring: another session may have deleted it
    db.expire_all()
    return list(db.scalars(sa.select(Role.building_id).where(Role.user_id == user_id)))


@pytest.fixture
def fake() -> FakeGoTrue:
    return FakeGoTrue()


def delete_path(user: Profile) -> str:
    return f"/admin/users/{user.user_id}"


# --- the tick --------------------------------------------------------------------------


def test_every_tick_records_when_it_ran(client: TestClient, db: Session, clock: Clock) -> None:
    assert retention.last_tick(db) is None
    tick(client)
    db.expire_all()
    assert retention.last_tick(db) == clock.now
    clock.now += timedelta(minutes=5)
    tick(client)
    db.expire_all()
    assert retention.last_tick(db) == clock.now


def test_the_daily_jobs_run_once_a_day_and_not_before_two(db: Session) -> None:
    assert not retention.claim_daily(db, at(-0.2))  # 01:48 in Israel
    assert retention.claim_daily(db, at(0))  # 02:00
    assert not retention.claim_daily(db, at(0))  # a second tick at the same time
    assert not retention.claim_daily(db, at(20))  # 22:00, the same day
    assert not retention.claim_daily(db, at(23.9))  # 01:54 the next day
    assert retention.claim_daily(db, at(24))  # 02:00 the next day


def test_the_tick_purges_once_a_day(
    client: TestClient, db: Session, clock: Clock, building: Building, resident: Profile
) -> None:
    old = note(db, resident, building, days_ago=30)
    clock.now = at(-0.5)  # 01:30 in Israel: not yet
    assert tick(client)["purged"] == 0
    assert remaining(db, Notification, [old]) == {old}
    clock.now = at(0.1)
    assert tick(client)["purged"] == 1
    assert remaining(db, Notification, [old]) == set()
    note(db, resident, building, days_ago=30)
    clock.now = at(5)
    assert tick(client)["purged"] == 0  # already ran today


def test_a_failing_job_does_not_stop_the_others(
    client: TestClient,
    db: Session,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-6: the other jobs run, the healthy heartbeat stays, and the system admins hear
    once an hour."""
    admin = make_profile(db, "system@example.org")
    admin.is_system_admin = True
    db.commit()
    assert "failed" not in tick(client).values()
    db.expire_all()
    healthy = retention.last_tick(db, retention.HEALTHY_KEY)
    assert healthy == clock.now

    def broken(db, now, auth):
        raise RuntimeError("bug")

    jobs = [(name, broken if name == "overstays" else job) for name, job in internal.TICK_JOBS]
    monkeypatch.setattr(internal, "TICK_JOBS", jobs)
    for _ in range(2):
        clock.now += timedelta(minutes=5)
        result = tick(client)
        assert result["overstays"] == "failed"
        assert result["notifications_sent"] == 0  # ran after it
    db.expire_all()
    assert retention.last_tick(db) == clock.now
    assert retention.last_tick(db, retention.HEALTHY_KEY) == healthy
    alerts = db.scalars(sa.select(Notification).where(Notification.kind == "tick_failed")).all()
    assert [(row.recipient_id, row.content) for row in alerts] == [
        (admin.user_id, {"jobs": "overstays"})
    ]
    assert alerts[0].delivery["state"] == "done"  # sent at once, not by a later job
    clock.now += timedelta(hours=1)
    tick(client)
    assert db.scalar(sa.select(sa.func.count()).where(Notification.kind == "tick_failed")) == 2


def test_failed_daily_jobs_run_again_an_hour_later(
    client: TestClient, db: Session, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = []
    real = retention.remove_departed

    def flaky(*args):
        runs.append(clock.now)
        if len(runs) == 1:
            raise RuntimeError("Supabase Auth is down")
        return real(*args)

    monkeypatch.setattr(retention, "remove_departed", flaky)
    clock.now = at(0.1)
    assert tick(client)["purged"] == "failed"
    clock.now = at(0.5)
    tick(client)  # not every 5 minutes
    clock.now = at(1.1)
    assert tick(client)["purged"] == 0
    clock.now = at(5)
    tick(client)  # and still once a day
    assert runs == [at(0.1), at(1.1)]


# --- purging ---------------------------------------------------------------------------


def test_each_building_keeps_rows_by_its_own_values(db: Session, resident: Profile) -> None:
    long = make_building(db, "Long", retention_notifications_days=30)
    short = make_building(db, "Short")  # the default: 14 days
    kept = [note(db, resident, long, days_ago=20), note(db, resident, short, days_ago=10)]
    gone = [note(db, resident, long, days_ago=31), note(db, resident, short, days_ago=15)]
    retention.purge(db, NOW)
    assert remaining(db, Notification, kept + gone) == set(kept)


def test_the_system_admins_value_wins_over_the_buildings(db: Session, resident: Profile) -> None:
    long = make_building(db, "Long", retention_notifications_days=30)
    db.add(SystemSetting(key="retention_notifications_days", value=20))
    db.commit()
    kept = [note(db, resident, long, days_ago=19), note(db, resident, None, days_ago=19)]
    gone = [note(db, resident, long, days_ago=21), note(db, resident, None, days_ago=21)]
    retention.purge(db, NOW)
    assert remaining(db, Notification, kept + gone) == set(kept)


def test_rows_without_a_building_use_the_defaults(db: Session, resident: Profile) -> None:
    # A building's own audit value, from before DR-4, is ignored.
    make_building(db, "Long", retention_notifications_days=30, retention_audit_log_months=24)
    notes_kept = [note(db, resident, None, days_ago=13)]
    notes_gone = [note(db, resident, None, days_ago=20)]  # 14 days, not the building's 30
    audit_kept = [audit(db, None, datetime(2026, 1, 1, tzinfo=NOW.tzinfo))]
    audit_gone = [audit(db, None, datetime(2025, 12, 1, tzinfo=NOW.tzinfo))]  # over 12 months
    retention.purge(db, NOW)
    assert remaining(db, Notification, notes_kept + notes_gone) == set(notes_kept)
    assert remaining(db, AuditLog, audit_kept + audit_gone) == set(audit_kept)


def test_only_finished_bookings_past_their_time_go(
    db: Session, building: Building, spots: list[Spot]
) -> None:
    kept = [
        booking(db, spots[0], BookingStatus.COMPLETED, ended_days_ago=80),
        booking(db, spots[1], BookingStatus.CONFIRMED, ended_days_ago=100),  # never closed
    ]
    gone = [
        booking(db, spots[0], BookingStatus.COMPLETED, ended_days_ago=91),
        booking(db, spots[2], BookingStatus.CANCELLED, ended_days_ago=120),
    ]
    retention.purge(db, NOW)
    assert remaining(db, Booking, kept + gone) == set(kept)


def test_the_audit_log_follows_the_system_admins_value(db: Session, building: Building) -> None:
    db.add(SystemSetting(key="retention_audit_log_months", value=24))
    db.commit()
    kept = [audit(db, building, datetime(2025, 1, 1, tzinfo=NOW.tzinfo))]  # 23 months
    gone = [audit(db, building, datetime(2024, 11, 1, tzinfo=NOW.tzinfo))]  # 25 months
    retention.purge(db, NOW)
    assert remaining(db, AuditLog, kept + gone) == set(kept)


# --- fixed times: windows, rules and invites (DR-2) -----------------------------------


def window(db: Session, spot: Spot, ended_hours_ago: float, rule: AvailabilityRule | None = None):
    end = NOW - timedelta(hours=ended_hours_ago)
    row = Availability(
        building_id=spot.building_id,
        spot_id=spot.id,
        period=Range(end - timedelta(hours=3), end, bounds="[)"),
        rule_id=rule.id if rule else None,
        created_by=str(uuid.uuid4()),
    )
    db.add(row)
    db.commit()
    return row.id


def rule(db: Session, spot: Spot, valid_until_days_ago: int | None) -> AvailabilityRule:
    today = NOW.astimezone(retention.ZONE).date()
    row = AvailabilityRule(
        building_id=spot.building_id,
        spot_id=spot.id,
        created_by=str(uuid.uuid4()),
        weekdays=[1, 2, 3, 4, 5, 6, 7],
        start_time=time(8),
        end_time=time(12),
        valid_from=today - timedelta(days=60),
        valid_until=None
        if valid_until_days_ago is None
        else today - timedelta(days=valid_until_days_ago),
        expanded_until=today + timedelta(days=13),
    )
    db.add(row)
    db.commit()
    return row


def invite(db: Session, building: Building, *, used_days_ago=None, expired_days_ago=1.0):
    row = Invite(
        building_id=building.id,
        kind=InviteKind.ADD,
        token_hash=uuid.uuid4().bytes,
        expires_at=NOW - timedelta(days=expired_days_ago),
        used_at=None if used_days_ago is None else NOW - timedelta(days=used_days_ago),
    )
    db.add(row)
    db.commit()
    return row.id


def test_windows_go_a_day_after_they_end(db: Session, spots: list[Spot]) -> None:
    kept = [window(db, spots[0], ended_hours_ago=23), window(db, spots[1], ended_hours_ago=-5)]
    gone = [window(db, spots[0], ended_hours_ago=25), window(db, spots[2], ended_hours_ago=400)]
    retention.purge(db, NOW)
    assert remaining(db, Availability, kept + gone) == set(kept)


def test_rules_go_a_day_after_their_last_date(db: Session, spots: list[Spot]) -> None:
    live = rule(db, spots[0], valid_until_days_ago=None)  # no end: stays while it lives
    last_day_yesterday = rule(db, spots[1], valid_until_days_ago=1)
    ended = rule(db, spots[2], valid_until_days_ago=2)
    its_window = window(db, spots[2], ended_hours_ago=-1, rule=ended)  # still running
    retention.purge(db, NOW)
    kept = {live.id, last_day_yesterday.id}
    assert remaining(db, AvailabilityRule, [*kept, ended.id]) == kept
    # The window outlives its rule; only the link goes.
    assert db.get(Availability, its_window).rule_id is None


def test_purged_windows_of_a_live_rule_come_not_back(db: Session, spots: list[Spot]) -> None:
    live = rule(db, spots[0], valid_until_days_ago=None)
    window(db, spots[0], ended_hours_ago=50, rule=live)
    retention.purge(db, NOW)
    availability.expand_due_rules(db, NOW)
    ends = db.scalars(sa.select(sa.func.upper(Availability.period))).all()
    assert all(end > NOW - timedelta(days=1) for end in ends)


def test_invites_go_30_days_after_use_or_expiry(db: Session, building: Building) -> None:
    kept = [
        invite(db, building, expired_days_ago=29),
        invite(db, building, used_days_ago=29, expired_days_ago=40),  # used counts, not expiry
        invite(db, building, expired_days_ago=-3),  # still open
    ]
    gone = [
        invite(db, building, expired_days_ago=31),
        invite(db, building, used_days_ago=31, expired_days_ago=-1),
    ]
    retention.purge(db, NOW)
    assert remaining(db, Invite, kept + gone) == set(kept)


def test_every_table_has_a_retention_rule() -> None:
    """A new table needs a line in ``retention.RETENTION``: a rule, or why it has none."""
    assert set(retention.RETENTION) == set(Base.metadata.tables)


def test_months_before_keeps_the_day_when_it_can() -> None:
    assert retention.months_before(datetime(2026, 3, 31), 1) == datetime(2026, 2, 28)
    assert retention.months_before(datetime(2026, 1, 15), 13) == datetime(2024, 12, 15)


# --- residents who left ----------------------------------------------------------------


def test_a_resident_who_left_over_30_days_ago_is_deleted(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    left(db, building, resident, days_ago=31)
    note(db, resident, building, days_ago=1)
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 1
    assert fake.paths() == [delete_path(resident)]
    assert not exists(db, resident)
    assert roles(db, resident) == []
    assert db.scalar(sa.select(sa.func.count()).select_from(Notification)) == 0


def test_a_resident_who_left_29_days_ago_stays(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    left(db, building, resident, days_ago=29)
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 0
    assert fake.paths() == []
    assert roles(db, resident) == [building.id]


def test_someone_still_in_another_building_loses_only_the_old_place(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    other = make_building(db, "Other")
    left(db, building, resident, days_ago=40)
    make_member(db, other, resident)
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 0
    assert fake.paths() == []
    assert exists(db, resident)
    assert roles(db, resident) == [other.id]


def test_someone_who_left_two_buildings_recently_and_long_ago_waits(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    other = make_building(db, "Other")
    left(db, building, resident, days_ago=40)
    left(db, other, resident, days_ago=5)
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 0
    assert fake.paths() == []
    assert roles(db, resident) == [other.id]


def test_the_system_admin_is_never_deleted(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    resident.is_system_admin = True
    db.commit()
    left(db, building, resident, days_ago=40)
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 0
    assert fake.paths() == []
    assert exists(db, resident)
    assert roles(db, resident) == []


def test_when_supabase_auth_is_down_nothing_changes_and_the_next_day_retries(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    left(db, building, resident, days_ago=31)
    fake.down = True
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 0
    assert exists(db, resident)
    assert roles(db, resident) == [building.id]
    fake.down = False
    assert retention.remove_departed(db, NOW + timedelta(days=1), lambda: fake.client) == 1
    assert not exists(db, resident)


def test_an_auth_error_skips_that_person_only(
    db: Session, building: Building, fake: FakeGoTrue
) -> None:
    first = make_profile(db, "first@example.org")
    second = make_profile(db, "second@example.org")
    left(db, building, first, days_ago=31)
    left(db, building, second, days_ago=31)
    failing = min(first, second, key=lambda p: p.user_id)  # handled first
    fine = second if failing is first else first
    fake.fail[delete_path(failing)] = (403, {"error_code": "not_admin"})
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 1
    assert exists(db, failing)
    assert roles(db, failing) == [building.id]
    assert not exists(db, fine)


def test_a_user_already_gone_from_auth_is_deleted_here_too(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    left(db, building, resident, days_ago=31)
    fake.fail[delete_path(resident)] = (404, {"error_code": "user_not_found"})
    assert retention.remove_departed(db, NOW, lambda: fake.client) == 1
    assert not exists(db, resident)


def test_the_tick_removes_departed_residents_through_supabase_auth(
    app: FastAPI,
    client: TestClient,
    db: Session,
    clock: Clock,
    building: Building,
    resident: Profile,
    fake: FakeGoTrue,
) -> None:
    app.dependency_overrides[internal.auth_admin] = lambda: lambda: fake.client
    left(db, building, resident, days_ago=31)
    clock.now = NOW
    assert tick(client)["purged"] == 1
    assert fake.paths() == [delete_path(resident)]
    assert not exists(db, resident)


# --- accounts with no role (CR-13) -------------------------------------------------------


def orphaned(db: Session, user: Profile, days_ago: float) -> None:
    user.orphaned_at = NOW - timedelta(days=days_ago)
    db.commit()


def orphaned_at(db: Session, user: Profile) -> datetime | None:
    user_id = user.user_id
    db.expire_all()
    return db.get_one(Profile, user_id).orphaned_at


def test_an_account_with_no_role_goes_30_days_after_it_lost_the_last_one(
    db: Session, resident: Profile, fake: FakeGoTrue
) -> None:
    orphaned(db, resident, days_ago=30.01)
    note(db, resident, None, days_ago=1)
    assert retention.remove_orphans(db, NOW, lambda: fake.client) == 1
    assert fake.paths() == [delete_path(resident)]
    assert not exists(db, resident)
    assert db.scalar(sa.select(sa.func.count()).select_from(Notification)) == 0


def test_the_days_count_from_losing_the_role_not_from_signing_up(
    db: Session, resident: Profile, fake: FakeGoTrue
) -> None:
    """Signed up long ago and never joined: the first run starts the clock."""
    db.execute(
        sa.update(Profile)
        .where(Profile.user_id == resident.user_id)
        .values(created_at=NOW - timedelta(days=400))
    )
    db.commit()
    assert retention.remove_orphans(db, NOW, lambda: fake.client) == 0
    assert orphaned_at(db, resident) == NOW
    assert retention.remove_orphans(db, NOW + timedelta(days=29), lambda: fake.client) == 0
    later = NOW + timedelta(days=30, minutes=10)
    assert retention.remove_orphans(db, later, lambda: fake.client) == 1
    assert not exists(db, resident)


def test_a_rejected_applicant_goes_30_days_after_the_rejection(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    admin = make_profile(db, "admin@example.org")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    make_member(db, building, resident, status=MemberStatus.PENDING)
    members.change_status(
        db, building.id, admin.user_id, resident.user_id, MemberAction.REJECT, NOW
    )
    db.commit()
    assert retention.remove_orphans(db, NOW + timedelta(days=29), lambda: fake.client) == 0
    assert orphaned_at(db, resident) == NOW
    assert retention.remove_orphans(db, NOW + timedelta(days=31), lambda: fake.client) == 1
    assert fake.paths() == [delete_path(resident)]
    assert exists(db, admin)


def test_joining_again_stops_the_clock(
    db: Session, building: Building, resident: Profile, fake: FakeGoTrue
) -> None:
    orphaned(db, resident, days_ago=40)
    make_member(db, building, resident, status=MemberStatus.PENDING)
    assert retention.remove_orphans(db, NOW, lambda: fake.client) == 0
    assert exists(db, resident)
    assert orphaned_at(db, resident) is None


def test_the_system_admin_with_no_building_is_never_deleted(
    db: Session, resident: Profile, fake: FakeGoTrue
) -> None:
    resident.is_system_admin = True
    orphaned(db, resident, days_ago=400)
    assert retention.remove_orphans(db, NOW, lambda: fake.client) == 0
    assert fake.paths() == []
    assert exists(db, resident)


def test_orphans_wait_while_supabase_auth_is_down(
    db: Session, resident: Profile, fake: FakeGoTrue
) -> None:
    orphaned(db, resident, days_ago=31)
    fake.down = True
    assert retention.remove_orphans(db, NOW, lambda: fake.client) == 0
    assert exists(db, resident)
    fake.down = False
    assert retention.remove_orphans(db, NOW + timedelta(days=1), lambda: fake.client) == 1
    assert not exists(db, resident)
