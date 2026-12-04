"""Who reported and who answered an "my spot is taken" report, encrypted (design 5.4, 7.8).

An occupied report names a spot. Storing the reporter in plain text next to it would
link a person to a spot, so the reporter and the answers go in one encrypted column,
and ``requester_id`` stays empty on these rows. Expand only: nothing is dropped.

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("building_requests", sa.Column("people_enc", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    op.drop_column("building_requests", "people_enc")
