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


def test_the_code_knows_the_newest_migration(owner_engine: sa.Engine) -> None:
    with owner_engine.connect() as connection:
        script = ScriptDirectory.from_config(alembic_config(connection))
    assert script.get_current_head() == SCHEMA_HEAD


def test_behind_every_route_but_health_waits(
    client: TestClient, owner_engine: sa.Engine, clock: Clock, resident: Profile
) -> None:
    migrate(owner_engine, "0011", down=True)
    # Below 0018 the server's role has no grants at all, and the gate lets through what it
    # can't read. A database behind on a later migration still lets it read the version.
    with owner_engine.begin() as connection:
        connection.execute(sa.text("GRANT SELECT ON alembic_version TO app_rw"))
    try:
        refused = client.get("/api/me", headers=bearer(resident.user_id))
        assert (refused.status_code, refused.json()["code"]) == (503, "MAINTENANCE")
        assert refused.json()["message"] == "המערכת בעדכון. אפשר לנסות שוב בעוד כמה דקות."
        assert client.post("/api/internal/tick").status_code == 503
        assert client.get("/api/health").json() == {"status": "maintenance"}
    finally:
        migrate(owner_engine)
    clock.now += timedelta(seconds=50)
    assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 503
    clock.now += timedelta(seconds=10)  # a minute after the last check
    assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    assert client.get("/api/health").json() == {"status": "ok"}


def test_a_database_ahead_of_the_code_passes(
    client: TestClient, owner_engine: sa.Engine, resident: Profile
) -> None:
    with owner_engine.begin() as connection:
        connection.execute(sa.text("UPDATE alembic_version SET version_num = '9999'"))
    try:
        assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    finally:
        with owner_engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :head"), {"head": SCHEMA_HEAD}
            )


def test_once_it_passes_it_is_not_read_again(
    client: TestClient, owner_engine: sa.Engine, resident: Profile
) -> None:
    assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    with owner_engine.begin() as connection:
        connection.execute(sa.text("UPDATE alembic_version SET version_num = '0001'"))
    try:
        assert client.get("/api/me", headers=bearer(resident.user_id)).status_code == 200
    finally:
        with owner_engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = :head"), {"head": SCHEMA_HEAD}
            )


def test_no_migrations_at_all_is_behind(db: Session, owner_engine: sa.Engine) -> None:
    with owner_engine.begin() as connection:
        connection.execute(sa.text("ALTER TABLE alembic_version RENAME TO alembic_version_away"))
    try:
        assert _is_current(db) is False
    finally:
        with owner_engine.begin() as connection:
            connection.execute(
                sa.text("ALTER TABLE alembic_version_away RENAME TO alembic_version")
            )


def test_without_permission_to_read_it_requests_go_on(db: Session, owner_engine: sa.Engine) -> None:
    """A grant missing from the server's role never takes the site down (DR-9)."""
    with owner_engine.begin() as connection:
        connection.execute(sa.text("REVOKE SELECT ON alembic_version FROM app_rw"))
    try:
        assert _is_current(db) is None
    finally:
        with owner_engine.begin() as connection:
            connection.execute(sa.text("GRANT SELECT ON alembic_version TO app_rw"))
