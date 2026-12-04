# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Spot entrance, and plain spot ids on invites.

- ``spots.entrance``: which garage entrance a spot is reached from (decision 2026-12-03).
- ``invites.spot_ids``: the invite's spots as plain ids (decision 2026-12-03, open issue 2).
  This is the expand step: ``invites.spots_enc`` becomes nullable and is no longer
  written. A later release drops it. Invites created before this migration keep their
  spots only in ``spots_enc``; none exist outside development databases.

Revision ID: 0003
Revises: 0002
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("spots", sa.Column("entrance", sa.String(length=32), nullable=True))
    op.add_column(
        "invites",
        sa.Column(
            "spot_ids",
            postgresql.ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
    )
    op.alter_column("invites", "spots_enc", existing_type=sa.LargeBinary(), nullable=True)


def downgrade() -> None:
    # Fails if an invite was created after the upgrade. That is intended: nothing is
    # deleted silently.
    op.alter_column("invites", "spots_enc", existing_type=sa.LargeBinary(), nullable=False)
    op.drop_column("invites", "spot_ids")
    op.drop_column("spots", "entrance")
