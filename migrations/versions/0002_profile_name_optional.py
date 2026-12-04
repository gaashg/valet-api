"""Profile name is optional until the resident joins a building.

Signup asks only for an email (and a password, unless using a magic link). The name
and phone come with the building code or the invite (design 7.3).

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("profiles", "full_name_enc", existing_type=sa.LargeBinary(), nullable=True)


def downgrade() -> None:
    # Fails if a profile has no name yet. That is intended: nothing is deleted silently.
    op.alter_column("profiles", "full_name_enc", existing_type=sa.LargeBinary(), nullable=False)
