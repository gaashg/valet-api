# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The deletion journal, its Telegram lines and reapply-deletions (design review DR-6).

The clock starts at 06:00 UTC on 2026-12-10. Spot 7 belongs to owner7, spot 12 to owner12
and spot 15 to the booker. The system admin has Telegram, chat "900".
"""

import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.cli import main
from app.models import (
    Booking,
    Building,
    DeletionJournal,
    Notification,
    Profile,
    SecurityEvent,
    Spot,
)
from app.models.enums import BookingStatus, MemberStatus
from app.services import deletion_journal, retention
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import at, book, free, make_people, tick
from tests.fake_channels import FakeChannels
from tests.fake_gotrue import FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

CHAT = "900"


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


@pytest.fixture
def people(
    db: Session, building: Building, spots: list[Spot], clock: Clock, gotrue: FakeGoTrue
) -> dict[str, Profile]:
    people = make_people(db, building, spots)
    system = make_profile(db, "system@example.org", name="מנהל המערכת")
    system.is_system_admin = True
    system.telegram_chat_id = CHAT
    db.commit()
    people["system"] = system
    for profile in people.values():
        key = str(profile.user_id)
        gotrue.users[key] = FakeUser(key, "alias@test.invalid", "x" * 10, confirmed=True)
    return people


def lines(channels: FakeChannels) -> list[str]:
    return [t for t in channels.telegram_api.to(CHAT) if t.startswith("deleted:")]


def journal(db: Session) -> dict:
    db.expire_all()
    return {row.user_id: row for row in db.scalars(sa.select(DeletionJournal))}


def events(db: Session) -> list[SecurityEvent]:
    return list(db.scalars(sa.select(SecurityEvent).where(SecurityEvent.kind == "deletion_unsent")))


def test_the_journal_holds_no_personal_data() -> None:
    assert set(DeletionJournal.__table__.columns.keys()) == {
        "user_id",
        "deleted_at",
        "notified_at",
        "failed_at",
    }


def test_a_deletion_is_journaled_and_sent_once(
    client: TestClient, db: Session, people: dict, clock: Clock, channels: FakeChannels
) -> None:
    owner7 = people["owner7"]
    user_id = owner7.user_id
    assert client.delete("/api/me", headers=bearer(user_id)).status_code == 204
    row = journal(db)[user_id]
    assert row.deleted_at == clock.now and row.notified_at is None

    assert tick(client)["deletions_noted"] == 1
    # Only the id and the date: no name, building or reason.
    assert lines(channels) == [f"deleted: {user_id} 2026-12-10"]
    assert journal(db)[user_id].notified_at == clock.now

    clock.now += timedelta(minutes=5)
    assert tick(client)["deletions_noted"] == 0
    assert len(lines(channels)) == 1


@pytest.mark.parametrize("job", ["departed", "orphans"])
def test_the_daily_deletions_are_journaled(
    db: Session, building: Building, gotrue: FakeGoTrue, job: str
) -> None:
    person = make_profile(db, "gone@example.org")
    now = at(1)
    if job == "orphans":
        person.orphaned_at = now - timedelta(days=retention.ORPHAN_DAYS + 1)
        db.commit()
        assert retention.remove_orphans(db, now, lambda: gotrue.client) == 1
    else:
        role = make_member(db, building, person, status=MemberStatus.LEFT)
        role.status_changed_at = now - timedelta(days=retention.DEPARTED_DAYS + 1)
        db.commit()
        assert retention.remove_departed(db, now, lambda: gotrue.client) == 1
    assert journal(db)[person.user_id].deleted_at == now


def test_a_failed_send_alerts_once_and_tries_again(
    client: TestClient, db: Session, people: dict, clock: Clock, channels: FakeChannels
) -> None:
    user_id = people["owner7"].user_id
    channels.telegram_api.status[CHAT] = 500
    assert client.delete("/api/me", headers=bearer(user_id)).status_code == 204

    assert tick(client)["deletions_noted"] == 0
    assert lines(channels) == []
    [event] = events(db)
    assert event.detail == {"count": 1, "reason": "send_failed"}
    alerts = db.scalars(
        sa.select(Notification).where(
            Notification.recipient_id == people["system"].user_id,
            Notification.kind == "security_alert",
        )
    ).all()
    assert [a.content["alert"] for a in alerts] == ["deletion_lines"]

    clock.now += timedelta(minutes=15)
    tick(client)
    assert len(events(db)) == 1  # written once, at the first failure

    del channels.telegram_api.status[CHAT]
    clock.now += timedelta(minutes=5)
    assert tick(client)["deletions_noted"] == 1
    assert lines(channels) == [f"deleted: {user_id} 2026-12-10"]


def test_no_telegram_is_a_failure_too(
    client: TestClient, db: Session, people: dict, channels: FakeChannels
) -> None:
    people["system"].telegram_chat_id = None
    db.commit()
    assert client.delete("/api/me", headers=bearer(people["owner7"].user_id)).status_code == 204
    assert tick(client)["deletions_noted"] == 0
    [event] = events(db)
    assert event.detail == {"count": 1, "reason": "no_telegram"}


def test_many_deletions_share_a_message(db: Session, people: dict, channels: FakeChannels) -> None:
    now = at(0)
    for _ in range(deletion_journal.LINES_PER_MESSAGE + 1):
        deletion_journal.record(db, uuid.uuid4(), now)
    db.commit()
    assert deletion_journal.send_due(db, now) == deletion_journal.LINES_PER_MESSAGE + 1
    texts = [t for t in channels.telegram_api.to(CHAT) if t.startswith("deleted:")]
    assert [t.count("\n") + 1 for t in texts] == [deletion_journal.LINES_PER_MESSAGE, 1]


def test_the_journal_is_kept_nine_weeks(db: Session) -> None:
    now = at(1)
    old, recent = uuid.uuid4(), uuid.uuid4()
    deletion_journal.record(db, old, now - timedelta(weeks=9, minutes=10))
    deletion_journal.record(db, recent, now - timedelta(weeks=9) + timedelta(minutes=10))
    db.commit()
    retention.purge(db, now)
    assert set(journal(db)) == {recent}


# --- the commands ----------------------------------------------------------------------


@pytest.fixture
def run(engine: sa.Engine, gotrue: FakeGoTrue):
    def run(*argv: str) -> int:
        return main(
            list(argv),
            session=lambda: Session(engine, expire_on_commit=False),
            gotrue=lambda: gotrue.client,
        )

    return run


def test_list_deletions_prints_the_telegram_lines(
    run, db: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("list-deletions") == 0
    assert capsys.readouterr().out.strip() == "the deletion journal is empty"
    first, second = uuid.uuid4(), uuid.uuid4()
    deletion_journal.record(db, first, at(0))
    deletion_journal.record(db, second, at(1))
    db.commit()
    assert run("list-deletions") == 0
    assert capsys.readouterr().out.split("\n")[:2] == [
        f"deleted: {first} 2026-12-10",
        f"deleted: {second} 2026-12-10",
    ]


def test_reapply_deletions_after_a_restore(
    run,
    client: TestClient,
    db: Session,
    people: dict,
    spots: list[Spot],
    gotrue: FakeGoTrue,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The restored database still has owner7 (deleted after the backup, as the Telegram
    line says) and owner12 (in this database's own journal). Both go again, and no one
    is told: the booker's booking on spot 7 ends quietly."""
    spot7 = spots[0]
    owner7, owner12, booker, system = (
        people["owner7"],
        people["owner12"],
        people["booker"],
        people["system"],
    )
    gone7, gone12, admin_id = owner7.user_id, owner12.user_id, system.user_id
    # The command reads the real clock; pin it, so the booking stays in the future.
    monkeypatch.setattr("app.cli.utc_now", lambda: at(1))
    free(db, spot7, at(10), at(12))
    later = book(client, booker, spot7, at(10), at(12))
    deletion_journal.record(db, owner12.user_id, at(0))
    db.commit()
    staying = Notification.recipient_id.in_([booker.user_id, system.user_id])
    notes_before = db.scalar(sa.select(sa.func.count()).where(staying))
    pasted = tmp_path / "telegram.txt"
    pasted.write_text(
        f"Shchenia bot, [12/12 09:00]\ndeleted: {gone7} 2026-12-12\n"
        f"deleted: {system.user_id} 2026-12-12\n",
        encoding="utf-8",
    )

    assert run("reapply-deletions", str(pasted)) == 0
    out = capsys.readouterr().out
    assert "3 ids: 2 deleted, 0 already gone, 1 skipped" in out
    db.expire_all()
    assert db.get(Profile, gone7) is None
    assert db.get(Profile, gone12) is None
    assert db.get(Profile, admin_id) is not None  # the system admin: revoke first
    assert str(gone7) not in gotrue.users
    assert db.get_one(Booking, later).status == BookingStatus.CANCELLED
    # Quiet: the people who stay hear nothing.
    assert db.scalar(sa.select(sa.func.count()).where(staying)) == notes_before
    assert {gone7, gone12} <= set(journal(db))

    assert run("reapply-deletions", str(pasted)) == 0
    assert "0 deleted, 2 already gone" in capsys.readouterr().out


def test_reapply_deletions_with_no_file_uses_the_journal(
    run, db: Session, people: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    deletion_journal.record(db, people["booker"].user_id, at(0))
    db.commit()
    assert run("reapply-deletions") == 0
    out = capsys.readouterr().out
    assert "1 ids: 1 deleted" in out
    assert "run again" not in out
