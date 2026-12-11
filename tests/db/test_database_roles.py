# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The database roles of migration 0018 (design review DR-5, design 6.2 and 6.3).

Every DB test already runs as app_rw (``engine`` in conftest), so a grant it lacks fails
the test that needs it. These tests pin down the rest: what each role may NOT do, that
later tables get the same grants, and that ``ops/db-roles.sql`` repeats the migration.
"""

import os
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from psycopg import errors
from sqlalchemy.orm import Session

from app.models import AuditLog, Base
from app.services import retention
from devtools.portable_pg import find_bin_dir
from tests.db.conftest import API_ROOT

pytestmark = pytest.mark.db

ROLES = ("app_rw", "app_retention", "app_backup")
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
READ_WRITE = {"SELECT", "INSERT", "UPDATE", "DELETE"}


def expected(role: str, table: str) -> set[str]:
    if role == "app_rw":
        return {"audit_log": {"SELECT", "INSERT"}, "alembic_version": {"SELECT"}}.get(
            table, READ_WRITE
        )
    if role == "app_retention":
        return {"SELECT", "DELETE"} if table == "audit_log" else set()
    return {"SELECT"}  # app_backup


def granted(connection: sa.Connection, role: str, table: str) -> set[str]:
    return {
        privilege
        for privilege in PRIVILEGES
        if connection.scalar(
            sa.text("SELECT has_table_privilege(:role, :table, :privilege)"),
            {"role": role, "table": f"public.{table}", "privilege": privilege},
        )
    }


def public_tables(connection: sa.Connection) -> list[str]:
    return list(
        connection.scalars(
            sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        )
    )


def assert_grants(connection: sa.Connection) -> None:
    tables = public_tables(connection)
    assert set(tables) == {*Base.metadata.tables, "alembic_version"}
    for role in ROLES:
        for table in tables:
            assert granted(connection, role, table) == expected(role, table), (role, table)


def test_each_role_has_exactly_its_grants_on_every_table(owner_engine: sa.Engine) -> None:
    with owner_engine.connect() as connection:
        assert_grants(connection)


def test_the_roles_skip_rls_and_may_do_nothing_else(owner_engine: sa.Engine) -> None:
    """RLS is on with no policies, so without BYPASSRLS a role sees no row (DR-5). The
    roles get no LOGIN here: the owner gives it with each password (setup guide)."""
    with owner_engine.connect() as connection:
        rows = connection.execute(
            sa.text(
                "SELECT rolname, rolbypassrls, rolcanlogin, rolsuper, rolcreaterole,"
                " rolcreatedb, rolreplication, rolinherit FROM pg_roles"
                " WHERE rolname = ANY(:roles) ORDER BY 1"
            ),
            {"roles": list(ROLES)},
        ).all()
        assert [tuple(row) for row in rows] == [
            (role, True, False, False, False, False, False, True) for role in sorted(ROLES)
        ]
        # The browser's roles don't skip RLS, wherever they exist (Supabase).
        assert not connection.scalar(
            sa.text(
                "SELECT bool_or(rolbypassrls) FROM pg_roles"
                " WHERE rolname IN ('anon', 'authenticated')"
            )
        )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_log SET action = 'changed'",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
    ],
)
def test_the_server_cannot_change_or_delete_the_audit_log(
    db: Session, engine: sa.Engine, statement: str
) -> None:
    """Design 6.2: a bug or an injection in a request can't hide what an admin did."""
    db.add(AuditLog(action="member.remove", entity="profile"))
    db.commit()
    with engine.connect() as connection:
        with pytest.raises(sa.exc.ProgrammingError) as info:
            connection.execute(sa.text(statement))
        assert isinstance(info.value.orig, errors.InsufficientPrivilege)
    assert db.scalar(sa.select(AuditLog.action)) == "member.remove"


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE probe (id int)",
        "DROP TABLE bookings",
        "ALTER TABLE bookings DROP CONSTRAINT bookings_no_overlap",
        "ALTER TABLE bookings DISABLE ROW LEVEL SECURITY",
        "TRUNCATE bookings",
        "UPDATE alembic_version SET version_num = '9999'",
        "CREATE ROLE probe_role",
    ],
)
def test_the_server_cannot_change_the_schema(engine: sa.Engine, statement: str) -> None:
    with engine.connect() as connection:
        with pytest.raises(sa.exc.ProgrammingError) as info:
            connection.execute(sa.text(statement))
        assert isinstance(info.value.orig, errors.InsufficientPrivilege)


def test_a_later_table_gets_the_same_grants(owner_engine: sa.Engine) -> None:
    """A later migration's table, made by the owner, through the default privileges."""
    with owner_engine.connect() as connection:
        connection.execute(sa.text("CREATE TABLE later (id bigint GENERATED ALWAYS AS IDENTITY)"))
        assert granted(connection, "app_rw", "later") == READ_WRITE
        assert granted(connection, "app_retention", "later") == set()
        assert granted(connection, "app_backup", "later") == {"SELECT"}
        sequence = connection.scalar(sa.text("SELECT pg_get_serial_sequence('later', 'id')"))
        assert connection.scalar(
            sa.text("SELECT has_sequence_privilege('app_backup', :seq, 'SELECT')"),
            {"seq": sequence},
        )
        connection.rollback()


def test_the_purge_deletes_the_audit_log_as_its_own_role(
    db: Session,
    engine: sa.Engine,
    retention_engine: sa.Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = db.scalar(sa.select(sa.func.now()))
    old = AuditLog(action="test", entity="test", created_at=now - timedelta(days=800))
    db.add(old)
    db.commit()

    # On the server's own connection, the purge is refused (design 6.2).
    monkeypatch.setattr("app.db.session.get_retention_engine", lambda: engine)
    with pytest.raises(sa.exc.ProgrammingError) as info:
        retention.purge_audit_log(now, 12)
    assert isinstance(info.value.orig, errors.InsufficientPrivilege)

    monkeypatch.setattr("app.db.session.get_retention_engine", lambda: retention_engine)
    assert retention.purge_audit_log(now, 12) == 1
    db.expire_all()
    assert db.scalar(sa.select(sa.func.count()).select_from(AuditLog)) == 0


def acls(connection: sa.Connection) -> set[tuple[str, ...]]:
    """Every grant to the three roles in schema public: on the schema, its tables and
    sequences, and the default privileges for later ones."""
    rows = connection.execute(
        sa.text(
            """
            SELECT 'schema', n.nspname, a.privilege_type, r.rolname
              FROM pg_namespace n, aclexplode(n.nspacl) a JOIN pg_roles r ON r.oid = a.grantee
             WHERE n.nspname = 'public'
            UNION ALL
            SELECT 'relation', c.relname, a.privilege_type, r.rolname
              FROM pg_class c, aclexplode(c.relacl) a JOIN pg_roles r ON r.oid = a.grantee
             WHERE c.relnamespace = 'public'::regnamespace
            UNION ALL
            SELECT 'default ' || d.defaclobjtype::text, '', a.privilege_type, r.rolname
              FROM pg_default_acl d, aclexplode(d.defaclacl) a JOIN pg_roles r ON r.oid = a.grantee
             WHERE d.defaclnamespace = 'public'::regnamespace
            """
        )
    ).all()
    return {tuple(row) for row in rows if row[3] in ROLES}


def run_ops_file(connection: sa.Connection) -> list[tuple[str, bool | None]]:
    """``ops/db-roles.sql`` as the SQL editor runs it: one script, many statements."""
    script = (API_ROOT / "ops" / "db-roles.sql").read_text(encoding="utf-8")
    cursor = connection.connection.driver_connection.execute(script)
    while cursor.nextset():  # to the last statement's result: the checks
        pass
    return [tuple(row) for row in cursor.fetchall()]


def test_the_ops_file_brings_back_the_grants_after_a_restore(owner_engine: sa.Engine) -> None:
    """A restore brings the tables back without grants (the backup's --no-privileges):
    the owner runs ``ops/db-roles.sql``, and gets what migration 0018 gave."""
    roles = ", ".join(ROLES)
    with owner_engine.connect() as connection:
        after_migration = acls(connection)
        for statement in (
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {roles}",
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM {roles}",
            f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {roles}",
            f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {roles}",
        ):
            connection.execute(sa.text(statement))
        assert granted(connection, "app_rw", "bookings") == set()

        checks = run_ops_file(connection)
        assert len(checks) == 9
        assert [what for what, ok in checks if ok is False] == []
        assert acls(connection) == after_migration  # the same as migration 0018
        assert_grants(connection)
        connection.execute(sa.text("CREATE TABLE later (id int)"))
        assert granted(connection, "app_rw", "later") == READ_WRITE
        connection.rollback()


def test_the_ops_file_changes_nothing_when_run_again(owner_engine: sa.Engine) -> None:
    with owner_engine.connect() as connection:
        checks = run_ops_file(connection)
        assert [what for what, ok in checks if ok is False] == []
        # Not on Supabase: its own schemas' rows say null.
        assert sum(ok is None for _, ok in checks) == 2
        assert_grants(connection)
        connection.rollback()


def test_the_backup_role_can_dump_the_tables(owner_engine: sa.Engine, tmp_path: Path) -> None:
    """The weekly backup runs ``pg_dump`` as app_backup (parking-backup's workflow). RLS is
    on in every table, and pg_dump refuses a table whose rows its role can't all see."""
    bin_dir = find_bin_dir()
    if bin_dir is None or os.environ.get("TEST_DATABASE_URL"):
        pytest.skip("needs the portable PostgreSQL's pg_dump, of the server's version")
    url = owner_engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    output = tmp_path / "public.dump"
    done = subprocess.run(
        [
            str(bin_dir / "pg_dump"),
            f"--dbname={url}",
            "--role=app_backup",
            "--format=custom",
            "--schema=public",
            "--no-owner",
            "--no-privileges",
            f"--file={output}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert output.stat().st_size > 0
