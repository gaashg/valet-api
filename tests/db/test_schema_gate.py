# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""503 MAINTENANCE while the database is behind the code (design review DR-9)."""

from datetime import timedelta

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.schema_gate import SCHEMA_HEAD, _is_current
from app.models import Profile
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, alembic_config, migrate

pytestmark = pytest.mark.db


def test_the_code_knows_the_newest_migration(engine: sa.Engine) -> None:
    with engine.connect() as connection:
        script = ScriptDirectory.from_config(alembic_config(connection))
    assert script.get_current_head() == SCHEMA_HEAD


def test_behind_every_route_but_health_waits(
    client: TestClient, engine: sa.Engine, clock: Clock, resident: Profile
) -> None:
    migrate(engine, "0011", down=True)
    try:
        refused = client.get("/api/me", headers=bearer(resident.user_id))
        assert (refused.status_code, refused.json()["code"]) == (503, "MAINTENANCE")
        assert refused.json()["message"] == "המערכת בעדכון. אפשר לנסות שוב בעוד כמה דקות."
        assert client.post("/api/internal/tick").status_code == 503
        assert client.get("/api/health").json() == {"status": "maintenance"}
    finally:
        migrate(engine)
    clock.now += timedelta(seconds=50)
    assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 503
    clock.now += timedelta(seconds=10)  # a minute after the last check
    assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    assert client.get("/api/health").json() == {"status": "ok"}


def test_a_database_ahead_of_the_code_passes(
    client: TestClient, engine: sa.Engine, resident: Profile
) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE alembic_version SET version_num = '9999'"))
    try:
        assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :head"), {"head": SCHEMA_HEAD}
            )


def test_once_it_passes_it_is_not_read_again(
    client: TestClient, engine: sa.Engine, resident: Profile
) -> None:
    assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE alembic_version SET version_num = '0001'"))
    try:
        assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :head"), {"head": SCHEMA_HEAD}
            )


def test_no_migrations_at_all_is_behind(db: Session) -> None:
    db.execute(sa.text("ALTER TABLE alembic_version RENAME TO alembic_version_away"))
    db.commit()  # the check rolls back what it finds open
    try:
        assert _is_current(db) is False
    finally:
        db.execute(sa.text("ALTER TABLE alembic_version_away RENAME TO alembic_version"))
        db.commit()


def test_without_permission_to_read_it_requests_go_on(db: Session) -> None:
    db.execute(sa.text("CREATE ROLE gate_reader_test NOLOGIN"))
    db.commit()  # the check rolls back what it finds open
    db.execute(sa.text("SET ROLE gate_reader_test"))
    try:
        assert _is_current(db) is None
    finally:
        db.execute(sa.text("RESET ROLE"))
        db.execute(sa.text("DROP ROLE gate_reader_test"))
        db.commit()
