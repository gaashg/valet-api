# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Stored settings move into the narrower ranges (design review DR-4 and DR-18).

Data only. Each building's stored values, and the system admin's global values, are
clamped into the new ranges. The reminder and the grace time are rounded to the nearest
5 minutes. The audit log's retention leaves the buildings: only the system admin sets it.

The code before this revision accepts every value it writes, since its ranges were wider.
Run it before the code with the new ranges goes live: that code can't load a building
whose stored value is out of range. There is no downgrade: the old values are gone, and
the old code reads the new ones.

Revision ID: 0011
Revises: 0010
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOT_SET = -1
AUDIT_KEY = "retention_audit_log_months"
# The ranges as of this revision; a copy, since migrations don't import the app.
RANGES = {
    "retention_bookings_days": (30, 180),
    "retention_requests_days": (7, 90),
    "retention_notifications_days": (7, 30),
    "retention_guest_passes_days": (1, 30),
}
SYSTEM_RANGES = RANGES | {AUDIT_KEY: (12, 24)}
FIVES = ("reminder_minutes_before_end", "overstay_grace_minutes")


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def nearest_five(value: int) -> int:
    return (value + 2) // 5 * 5


def building_settings(settings: dict) -> dict:
    """A building's stored settings, in the new ranges."""
    fixed = {k: v for k, v in settings.items() if k != AUDIT_KEY}
    for key, (low, high) in RANGES.items():
        if isinstance(fixed.get(key), int):
            fixed[key] = clamp(fixed[key], low, high)
    for key in FIVES:
        if isinstance(fixed.get(key), int):
            fixed[key] = clamp(nearest_five(fixed[key]), 0, 120)
    return fixed


def upgrade() -> None:
    connection = op.get_bind()
    buildings = connection.execute(sa.text("SELECT id, settings FROM buildings")).all()
    for building_id, settings in buildings:
        fixed = building_settings(settings or {})
        if fixed != (settings or {}):
            connection.execute(
                sa.text("UPDATE buildings SET settings = CAST(:settings AS jsonb) WHERE id = :id"),
                {"settings": json.dumps(fixed), "id": building_id},
            )
    for key, (low, high) in SYSTEM_RANGES.items():
        connection.execute(
            sa.text(
                "UPDATE system_settings SET value = GREATEST(:low, LEAST(:high, value)) "
                "WHERE key = :key AND value <> :not_set"
            ),
            {"key": key, "low": low, "high": high, "not_set": NOT_SET},
        )


def downgrade() -> None:
    pass  # data only: the old code accepts the new values
