# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The privacy policy version each person agreed to, and when (design review DR-16).

Expand only: three nullable columns that the code before this revision never reads.
Nobody has agreed yet, so the web app asks every member once.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("profiles", sa.Column("privacy_version", sa.Integer(), nullable=True))
    op.add_column(
        "profiles", sa.Column("privacy_accepted_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "profiles", sa.Column("adult_confirmed_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("profiles", "adult_confirmed_at")
    op.drop_column("profiles", "privacy_accepted_at")
    op.drop_column("profiles", "privacy_version")
