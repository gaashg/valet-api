# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The "not me" link in the old address's notice (decision 31, 2026-12-15).

Expand only: two nullable columns on profiles that the code before this revision never
reads. SHA-256 of the link the old address gets after a change, good for 7 days from
the change; and when the account was blocked through it, until a building admin's
one-time link opens it again.

Revision ID: 0021
Revises: 0020
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("profiles", sa.Column("not_me_hash", sa.LargeBinary(), nullable=True))
    op.add_column("profiles", sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_profiles_not_me_hash", "profiles", ["not_me_hash"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_profiles_not_me_hash", table_name="profiles")
    op.drop_column("profiles", "blocked_at")
    op.drop_column("profiles", "not_me_hash")
