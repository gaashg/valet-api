# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Security events, their alerts and the kill switch (design review DR-8)."""

import time
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import internal
from app.auth.access import ALL_SESSIONS_ENDED_KEY
from app.auth.gotrue import get_gotrue
from app.cli import main as cli_main
from app.models import Building, Notification, Profile, SecurityEvent, SystemSetting
from app.services import retention
from app.services import security_events as events
from app.services.accounts import alias_of
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import tick
from tests.fake_gotrue import FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

EMAIL = "dana@example.org"
PASSWORD = "correct horse battery"


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


@pytest.fixture
def system_admin(db: Session) -> Profile:
    admin = make_profile(db, "system@example.org")
    admin.is_system_admin = True
    db.commit()
    return admin


def rows(db: Session, kind: str | None = None) -> list[SecurityEvent]:
    db.expire_all()
    query = sa.select(SecurityEvent).order_by(SecurityEvent.id)
    if kind is not None:
        query = query.where(SecurityEvent.kind == kind)
    return list(db.scalars(query))


def signed_up(db: Session, gotrue: FakeGoTrue) -> Profile:
    profile = make_profile(db, EMAIL)
    gotrue.users[str(profile.user_id)] = FakeUser(
        str(profile.user_id), alias_of(profile), PASSWORD, confirmed=True
    )
    return profile


# --- what is written ---------------------------------------------------------------------


def test_a_wrong_password_is_written_without_the_email(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    signed_up(db, gotrue)
    wrong = client.post("/api/auth/login", json={"email": EMAIL, "password": "not it at all"})
    assert wrong.status_code == 401
    client.post("/api/auth/login", json={"email": EMAIL, "password": "not it either"})
    found = rows(db)
    assert [(e.kind, e.user_id, e.detail) for e in found] == [
        (events.LOGIN_FAILED, None, {"route": "/api/auth/login", "code": "INVALID_CREDENTIALS"})
    ] * 2  # each wrong guess counts
    assert EMAIL not in str([e.detail for e in found])
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).is_success
    assert len(rows(db)) == 2


def test_a_refused_request_is_one_row_per_person_and_route_in_ten_minutes(
    client: TestClient, db: Session, building: Building, resident: Profile, clock: Clock
) -> None:
    make_member(db, building, resident)
    headers = bearer(resident.user_id, aal="aal2")
    for _ in range(3):
        assert client.get("/api/admin/members", headers=headers).status_code == 403
    assert client.get("/api/admin/invites", headers=headers).status_code == 403
    found = rows(db, events.FORBIDDEN)
    assert [(e.user_id, e.building_id, e.detail["route"]) for e in found] == [
        (resident.user_id, building.id, "/api/admin/members"),
        (resident.user_id, building.id, "/api/admin/invites"),
    ]
    assert found[0].detail["code"] == "FORBIDDEN"
    clock.now += timedelta(minutes=10)
    client.get("/api/admin/members", headers=headers)
    assert len(rows(db, events.FORBIDDEN)) == 3


def test_a_route_template_is_written_never_the_path(
    client: TestClient, db: Session, building: Building, resident: Profile
) -> None:
    make_member(db, building, resident)
    booking_id = uuid.uuid4()
    answer = client.post(
        f"/api/admin/bookings/{booking_id}/cancel", headers=bearer(resident.user_id, aal="aal2")
    )
    assert answer.status_code == 403
    [found] = rows(db, events.FORBIDDEN)
    assert found.detail["route"] == "/api/admin/bookings/{booking_id}/cancel"


def test_wrong_two_factor_codes_name_the_account(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    profile = signed_up(db, gotrue)
    session = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    factor_id = client.post("/api/auth/mfa/enroll", headers=headers).json()["factor_id"]
    body = {"factor_id": factor_id, "code": "000000"}
    assert client.post("/api/auth/mfa/verify", json=body, headers=headers).status_code == 400
    assert [(e.kind, e.user_id) for e in rows(db)] == [
        (events.MFA_ENROLLED, profile.user_id),
        (events.MFA_FAILED, profile.user_id),
    ]


def test_logging_out_everywhere_is_written(
    client: TestClient, db: Session, gotrue: FakeGoTrue
) -> None:
    profile = signed_up(db, gotrue)
    session = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    client.post("/api/auth/logout", json={"scope": "local"}, headers=headers)
    assert rows(db) == []
    client.post("/api/auth/logout", json={"scope": "global"}, headers=headers)
    assert [(e.kind, e.user_id) for e in rows(db)] == [(events.SESSIONS_ENDED, profile.user_id)]


def test_a_new_password_is_written(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    profile = signed_up(db, gotrue)
    client.post("/api/auth/recover", json={"email": EMAIL})
    body = {"type": "recovery", "token_hash": gotrue.last_email().token_hash}
    session = client.post("/api/auth/verify", json=body).json()
    headers = {"Authorization": f"Bearer {session['access_token']}"}
    new = {"password": "a new long password"}
    assert client.post("/api/auth/password", json=new, headers=headers).status_code == 204
    assert [(e.kind, e.user_id) for e in rows(db)] == [(events.PASSWORD_CHANGED, profile.user_id)]


def test_a_wrong_guest_link_is_written(client: TestClient, db: Session) -> None:
    for _ in range(2):
        answer = client.post("/api/pass/view", json={"token": "x" * 43, "device": None})
        assert answer.status_code == 404
    found = rows(db)
    assert [e.kind for e in found] == [events.GUEST_LINK_INVALID] * 2
    assert "x" * 43 not in str(found[0].detail)


def test_a_failure_to_write_never_changes_the_answer(
    client: TestClient, db: Session, building: Building, resident: Profile, monkeypatch
) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(events, "record", broken)
    make_member(db, building, resident)
    answer = client.get("/api/admin/members", headers=bearer(resident.user_id, aal="aal2"))
    assert (answer.status_code, answer.json()["code"]) == (403, "FORBIDDEN")


# --- the tick ----------------------------------------------------------------------------


def add(db: Session, kind: str, count: int, clock: Clock, **values) -> None:
    for _ in range(count):
        events.record(db, kind, clock.now - timedelta(minutes=30), **values)
    db.commit()


def alerts(db: Session) -> list[dict]:
    db.expire_all()
    query = sa.select(Notification).where(Notification.kind == "security_alert")
    return sorted((n.content for n in db.scalars(query)), key=lambda c: c["alert"])


def test_the_tick_tells_the_system_admin_once_an_hour_per_alert(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile
) -> None:
    add(db, events.LOGIN_FAILED, 19, clock)
    add(db, events.GUEST_LINK_INVALID, 20, clock)
    tick(client)
    assert alerts(db) == [{"alert": "guest_links", "n": 20}]
    add(db, events.LOGIN_FAILED, 1, clock)
    clock.now += timedelta(minutes=5)
    assert tick(client)["security_checked"] == 2
    assert alerts(db) == [{"alert": "failed_logins", "n": 20}, {"alert": "guest_links", "n": 20}]
    clock.now += timedelta(minutes=5)
    tick(client)
    assert len(alerts(db)) == 2  # once an hour


def test_two_factor_codes_count_per_account(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile
) -> None:
    for _ in range(4):
        add(db, events.MFA_FAILED, 1, clock, user_id=uuid.uuid4())
    tick(client)
    assert alerts(db) == []
    add(db, events.MFA_FAILED, 5, clock, user_id=system_admin.user_id)
    clock.now += timedelta(minutes=5)
    tick(client)
    assert alerts(db) == [{"alert": "mfa_codes", "n": 5}]
    note = db.scalars(sa.select(Notification).where(Notification.kind == "security_alert")).one()
    assert str(system_admin.user_id) not in str(note.content)


def test_one_search_limit_hit_is_an_alert(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile
) -> None:
    add(db, events.RATE_LIMITED, 3, clock, detail={"route": "/api/auth/login"})
    tick(client)
    assert alerts(db) == []
    add(db, events.RATE_LIMITED, 1, clock, detail={"route": "/api/search"})
    clock.now += timedelta(minutes=5)
    tick(client)
    assert alerts(db) == [{"alert": "search_limit", "n": 1}]


def test_only_the_last_hour_counts(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile
) -> None:
    for _ in range(20):
        events.record(db, events.LOGIN_FAILED, clock.now - timedelta(minutes=61))
    db.commit()
    tick(client)
    assert alerts(db) == []


def test_a_failed_job_keeps_its_class_and_line_not_its_message(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile, monkeypatch
) -> None:
    def broken(db, now, auth):
        raise RuntimeError("row (dana@example.org) is bad")

    jobs = [(name, broken if name == "overstays" else job) for name, job in internal.TICK_JOBS]
    monkeypatch.setattr(internal, "TICK_JOBS", jobs)
    tick(client)
    [failure] = rows(db, events.TICK_FAILED)
    assert failure.detail["job"] == "overstays"
    assert failure.detail["error"] == "RuntimeError"
    assert failure.detail["at"].startswith("app/api/internal.py:")  # the last app frame
    assert "dana" not in str(failure.detail)
    note = db.scalars(sa.select(Notification).where(Notification.kind == "tick_failed")).one()
    assert "Vercel" not in str(note.content)


def test_an_app_frame_is_named_before_a_library_one() -> None:
    try:
        events.record(None, "no such kind", None)  # type: ignore[arg-type]
    except ValueError as error:
        assert events.where(error).startswith("app/services/security_events.py:")


def test_events_are_kept_ninety_days(db: Session, clock: Clock) -> None:
    events.record(db, events.LOGIN_FAILED, clock.now - timedelta(days=91))
    events.record(db, events.LOGIN_FAILED, clock.now - timedelta(days=89))
    db.commit()
    retention.daily(db, clock.now.replace(hour=1), lambda: None)
    assert [e.created_at for e in rows(db)] == [clock.now - timedelta(days=89)]


# --- the system screen ---------------------------------------------------------------


def test_only_the_system_admin_reads_them(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile, resident: Profile
) -> None:
    add(db, events.LOGIN_FAILED, 1, clock)
    add(db, events.TICK_FAILED, 1, clock, detail={"job": "reminders", "error": "KeyError"})
    assert (
        client.get("/api/system/security-events", headers=bearer(resident.user_id)).status_code
        == 403
    )
    headers = bearer(system_admin.user_id, aal="aal2")
    found = client.get("/api/system/security-events", headers=headers).json()
    assert [e["kind"] for e in found] == [events.FORBIDDEN, events.TICK_FAILED, events.LOGIN_FAILED]
    one = client.get("/api/system/security-events?kind=tick_failed", headers=headers).json()
    assert [e["detail"]["job"] for e in one] == ["reminders"]


# --- the kill switch (DR-8 item 6) ---------------------------------------------------


def run_cli(engine: sa.Engine, capsys) -> str:
    assert cli_main(["end-all-sessions"], session=lambda: Session(engine)) == 0
    return capsys.readouterr().out


def test_the_kill_switch_refuses_sessions_that_began_before_it(
    client: TestClient, db: Session, engine: sa.Engine, resident: Profile, capsys
) -> None:
    earlier = int(time.time()) - 600
    old = bearer(resident.user_id, amr=[{"method": "password", "timestamp": earlier}])
    assert client.get("/api/me", headers=old).status_code == 200
    out = run_cli(engine, capsys)
    assert "Deleting auth.sessions failed" in out  # no auth schema in the test database
    # A refreshed token of that session: new "iat", the same login time.
    assert client.get("/api/me", headers=old).status_code == 401
    later = int(time.time()) + 5
    new = bearer(resident.user_id, amr=[{"method": "password", "timestamp": later}])
    assert client.get("/api/me", headers=new).status_code == 200
    db.expire_all()
    assert db.get(SystemSetting, ALL_SESSIONS_ENDED_KEY).value >= earlier + 600
    assert [e.kind for e in rows(db)] == [events.ALL_SESSIONS_ENDED]


def test_without_a_login_time_the_tokens_own_time_is_compared(
    client: TestClient, engine: sa.Engine, resident: Profile, capsys
) -> None:
    run_cli(engine, capsys)
    issued_before = bearer(resident.user_id, iat=int(time.time()) - 60, amr=None)
    assert client.get("/api/me", headers=issued_before).status_code == 401
    issued_after = bearer(resident.user_id, iat=int(time.time()) + 5, amr=None)
    assert client.get("/api/me", headers=issued_after).status_code == 200


def test_the_kill_switch_deletes_auth_sessions_where_it_may(
    db: Session, owner_engine: sa.Engine, capsys
) -> None:
    # The owner runs it with the owner's connection (../docs/incident-procedure.md).
    with owner_engine.begin() as connection:
        connection.execute(sa.text("CREATE SCHEMA auth"))
        connection.execute(sa.text("CREATE TABLE auth.sessions (id uuid)"))
        connection.execute(sa.text("INSERT INTO auth.sessions VALUES (gen_random_uuid())"))
    try:
        out = run_cli(owner_engine, capsys)
        assert "1 deleted in auth.sessions" in out
        with owner_engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT count(*) FROM auth.sessions")) == 0
    finally:
        with owner_engine.begin() as connection:
            connection.execute(sa.text("DROP SCHEMA auth CASCADE"))
