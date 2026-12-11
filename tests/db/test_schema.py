# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The migration, RLS and the model/migration match (design 2.1, 5)."""

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from psycopg import errors

from app.models import Base
from tests.db.conftest import migrate

pytestmark = pytest.mark.db

ALL_TABLES = {*Base.metadata.tables, "alembic_version"}


def public_tables(connection: sa.Connection) -> dict[str, bool]:
    rows = connection.execute(
        sa.text(
            "SELECT c.relname, c.relrowsecurity FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')"
        )
    )
    return {name: rls for name, rls in rows}


def test_eighteen_tables() -> None:
    """The 14 of design 5.1, plus rate_hits (migration 0006), security_events (0012),
    deletion_journal (0013) and join_requests (0016)."""
    assert len(Base.metadata.tables) == 18


def test_models_match_migrations(owner_engine: sa.Engine) -> None:
    """A model change without a migration fails here."""
    with owner_engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []


def test_rls_enabled_on_every_table_without_policies(owner_engine: sa.Engine) -> None:
    with owner_engine.connect() as connection:
        tables = public_tables(connection)
        assert set(tables) == ALL_TABLES
        assert [name for name, rls in tables.items() if not rls] == []
        policies = connection.execute(
            sa.text("SELECT count(*) FROM pg_policies WHERE schemaname = 'public'")
        ).scalar_one()
        assert policies == 0


def test_rls_blocks_a_role_that_has_table_grants(owner_engine: sa.Engine) -> None:
    """Like Supabase's anon/authenticated roles: even with grants they read and write nothing."""
    with owner_engine.connect() as connection:
        connection.execute(
            sa.text("INSERT INTO buildings (name, join_code) VALUES ('B', 'rls-probe')")
        )
        connection.execute(sa.text("CREATE ROLE rls_probe NOLOGIN"))
        connection.execute(sa.text("GRANT USAGE ON SCHEMA public TO rls_probe"))
        connection.execute(sa.text("GRANT SELECT, INSERT ON buildings TO rls_probe"))
        connection.execute(sa.text("SET LOCAL ROLE rls_probe"))

        assert connection.execute(sa.text("SELECT count(*) FROM buildings")).scalar_one() == 0
        with pytest.raises(sa.exc.ProgrammingError) as info:
            connection.execute(
                sa.text("INSERT INTO buildings (name, join_code) VALUES ('X', 'rls-probe-2')")
            )
        assert isinstance(info.value.orig, errors.InsufficientPrivilege)
        connection.rollback()  # also drops the role: CREATE ROLE is transactional


def test_btree_gist_installed(owner_engine: sa.Engine) -> None:
    with owner_engine.connect() as connection:
        found = connection.execute(
            sa.text("SELECT 1 FROM pg_extension WHERE extname = 'btree_gist'")
        ).scalar()
        assert found == 1


def test_downgrade_and_upgrade_again(owner_engine: sa.Engine) -> None:
    migrate(owner_engine, "base", down=True)
    with owner_engine.connect() as connection:
        assert set(public_tables(connection)) == {"alembic_version"}
    migrate(owner_engine)
    with owner_engine.connect() as connection:
        assert set(public_tables(connection)) == ALL_TABLES
