# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The database against the free quota: the largest tables and the daily alert (DR-14)."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Notification, Profile
from app.services import database_size
from app.services.notifications import message_of
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_profile
from tests.db.notify_helpers import tick

pytestmark = pytest.mark.db


@pytest.fixture
def system_admin(db: Session) -> Profile:
    admin = make_profile(db, "system@example.org")
    admin.is_system_admin = True
    db.commit()
    return admin


def alerts(db: Session) -> list[Notification]:
    db.expire_all()
    query = sa.select(Notification).where(Notification.kind == "database_size")
    return list(db.scalars(query.order_by(Notification.id)))


def test_the_largest_tables_come_from_every_schema_largest_first(db: Session) -> None:
    rows = "SELECT repeat('x', 500) AS t FROM generate_series(1, 4000)"
    db.execute(sa.text(f"CREATE TEMP TABLE big_one AS {rows}"))
    tables = database_size.largest_tables(db)
    assert tables is not None and len(tables) == database_size.LARGEST
    sizes = [t.bytes for t in tables]
    assert sizes == sorted(sizes, reverse=True)
    assert tables[0].name.endswith(".big_one")  # outside public: with its schema
    public = {t.name for t in database_size.largest_tables(db, 200) or []}
    assert "bookings" in public  # public tables: the bare name


def test_the_usage_screen_shows_the_largest_tables_and_the_alert_line(
    client: TestClient, system_admin: Profile
) -> None:
    headers = bearer(system_admin.user_id, aal="aal2")
    body = client.get("/api/system/usage", headers=headers).json()
    assert body["database_limit_bytes"] == 500 * 1024 * 1024
    assert body["database_alert_bytes"] == 300 * 1024 * 1024
    assert len(body["largest_tables"]) == 5
    assert {"name", "bytes"} == set(body["largest_tables"][0])


def test_over_the_alert_line_the_system_admin_hears_once_a_day_in_the_daytime(
    client: TestClient,
    db: Session,
    clock: Clock,
    system_admin: Profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    used = database_size.database_bytes(db)
    monkeypatch.setattr(database_size, "LIMIT", int(used / 0.65))  # about 65% used
    assert tick(client)["database_checked"] == 1  # 08:00 in Israel: not yet
    assert alerts(db) == []

    clock.now += timedelta(hours=1)  # 09:00
    tick(client)
    [alert] = alerts(db)
    assert alert.recipient_id == system_admin.user_id
    assert 60 <= alert.content["percent"] <= 70
    text = message_of(db, alert, clock.now)
    assert text.title == "בסיס הנתונים מתמלא"
    assert f"({alert.content['percent']}%)" in text.body
    assert text.url == "/system"

    clock.now += timedelta(hours=14)  # 23:00, the same day
    tick(client)
    assert len(alerts(db)) == 1
    clock.now += timedelta(hours=10)  # 09:00 the next day
    tick(client)
    assert len(alerts(db)) == 2


def test_under_the_alert_line_nothing_is_sent(
    client: TestClient, db: Session, clock: Clock, system_admin: Profile
) -> None:
    clock.now += timedelta(hours=4)
    assert tick(client)["database_checked"] == 0
    assert alerts(db) == []
