# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""One-time Telegram link token on the profile (design 10.4).

The bot's start link carries a random token. Only its SHA-256 is stored, with an
expiry 10 minutes ahead. Linking clears both.

Revision ID: 0004
Revises: 0003
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("profiles", sa.Column("telegram_link_hash", sa.LargeBinary(), nullable=True))
    op.add_column(
        "profiles",
        sa.Column("telegram_link_expires_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("profiles", "telegram_link_expires_at")
    op.drop_column("profiles", "telegram_link_hash")
