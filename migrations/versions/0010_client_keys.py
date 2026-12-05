# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Idempotency keys on bookings and parking requests (web CR-4).

A booking, an offer or a request whose answer was lost is sent again with the same
key, and the server answers with the rows the first one made. Expand only: nullable
columns, each with an index on the rows that have a key.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("bookings", "building_requests")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("client_key", sa.LargeBinary(), nullable=True))
        op.create_index(
            f"ix_{table}_client_key",
            table,
            ["client_key"],
            postgresql_where=sa.text("client_key IS NOT NULL"),
        )


def downgrade() -> None:
    for table in TABLES:
        op.drop_index(f"ix_{table}_client_key", table_name=table)
        op.drop_column(table, "client_key")
