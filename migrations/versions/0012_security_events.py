# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Security events, and room in system_settings for a time (design review DR-8).

Expand only. A new table, which the code before this revision never reads, and
``system_settings.value`` widened from integer to bigint, which the old code reads the
same. The global "sessions_ended_at" is Unix seconds, past 2038 too.

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "security_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("building_id", sa.UUID(), nullable=True),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("dedupe_key", sa.String(length=200), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security_events")),
        sa.UniqueConstraint("dedupe_key", name=op.f("uq_security_events_dedupe_key")),
    )
    op.create_index("ix_security_events_kind_created", "security_events", ["kind", "created_at"])
    op.execute("ALTER TABLE security_events ENABLE ROW LEVEL SECURITY")
    op.alter_column("system_settings", "value", type_=sa.BigInteger(), existing_type=sa.Integer())


def downgrade() -> None:
    # Only while no value is past the integer range (before 2038, nothing is).
    op.alter_column("system_settings", "value", type_=sa.Integer(), existing_type=sa.BigInteger())
    op.drop_index("ix_security_events_kind_created", table_name="security_events")
    op.drop_table("security_events")
