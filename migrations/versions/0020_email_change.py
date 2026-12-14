# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""Changing an account's email address (decision 30, 2026-12-14).

Expand only: three nullable columns on profiles that the code before this revision never
reads. When the address last changed (a person may change it again 7 days later), and the
hash and end of the one-time link a building admin makes for someone who lost the address.

Revision ID: 0020
Revises: 0019
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "profiles", sa.Column("email_changed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("profiles", sa.Column("email_link_hash", sa.LargeBinary(), nullable=True))
    op.add_column(
        "profiles", sa.Column("email_link_expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index("ix_profiles_email_link_hash", "profiles", ["email_link_hash"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_profiles_email_link_hash", table_name="profiles")
    op.drop_column("profiles", "email_link_expires_at")
    op.drop_column("profiles", "email_link_hash")
    op.drop_column("profiles", "email_changed_at")
