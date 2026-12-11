# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Database roles for the server, the audit-log purge and the backup (design review DR-5).

The server stops connecting as the tables' owner, which may do anything, including
change or delete the audit log (design 6.2 and 6.3). Three roles, each without LOGIN and
without a password: the owner gives them both by hand (setup guide, step 6).

- ``app_rw``, the API: reads and writes every table, but may only add to and read the
  audit log, and only read ``alembic_version`` (the schema gate).
- ``app_retention``, the daily audit-log purge: reads and deletes ``audit_log``, nothing
  else.
- ``app_backup``, the weekly backup: reads every table and sequence.

RLS is on with no policies on every table (design 2.1), so a role that doesn't own the
tables sees no rows unless it has BYPASSRLS. All three get it. Supabase's browser roles
(``anon``, ``authenticated``) don't, and still see nothing. Grants are permissions, not
logic: the only rule in the database is still ``bookings_no_overlap`` (design 5.2).

Tables made later by the owner (the migrations) get the same grants, through default
privileges. ``ops/db-roles.sql`` repeats this part after a restore, whose tables come
back without grants, and adds Supabase's own schemas.

Roles belong to the whole cluster, not to this database. One that exists is kept as it
is: it may already have a password. The downgrade takes the grants back and leaves the
roles; drop them by hand if they're no longer wanted.

Revision ID: 0018
Revises: 0017
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLES = ("app_rw", "app_retention", "app_backup")


def upgrade() -> None:
    for role in ROLES:
        op.execute(
            f"""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN
                    CREATE ROLE {role} NOLOGIN BYPASSRLS;
                END IF;
            END
            $$
            """
        )
    op.execute("GRANT USAGE ON SCHEMA public TO app_rw, app_retention, app_backup")

    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_rw")
    op.execute("REVOKE UPDATE, DELETE ON audit_log FROM app_rw")
    op.execute("REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM app_rw")
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_rw"
    )

    op.execute("GRANT SELECT, DELETE ON audit_log TO app_retention")

    op.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO app_backup")
    op.execute("GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO app_backup")
    op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO app_backup")
    op.execute("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON SEQUENCES TO app_backup")


def downgrade() -> None:
    roles = ", ".join(ROLES)
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {roles}")
    op.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM {roles}")
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {roles}")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {roles}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {roles}")
