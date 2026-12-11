# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Migration 0011: stored settings move into the ranges of DR-4 and DR-18."""

import json
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Building, BuildingSettings
from tests.db.conftest import migrate

pytestmark = pytest.mark.db

OLD = {
    "retention_bookings_days": 3650,
    "retention_requests_days": 1,
    "retention_notifications_days": 20,
    "retention_audit_log_months": 1,
    "reminder_minutes_before_end": 7,
    "overstay_grace_minutes": 13,
    "max_days_ahead": 30,
}


def test_stored_values_are_clamped_and_rounded(owner_engine: sa.Engine, db: Session) -> None:
    migrate(owner_engine, "0010", down=True)
    building_id = uuid.uuid4()
    with owner_engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO buildings (id, name, join_code, settings) "
                "VALUES (:id, 'Old', 'old0011', CAST(:settings AS jsonb))"
            ),
            {"id": building_id, "settings": json.dumps(OLD)},
        )
        connection.execute(
            sa.text(
                "INSERT INTO system_settings (key, value) VALUES "
                "('retention_bookings_days', 1), ('retention_audit_log_months', 120), "
                "('retention_requests_days', -1)"
            )
        )
    migrate(owner_engine)

    building = db.get(Building, building_id)
    assert building is not None
    assert building.settings == {
        "retention_bookings_days": 180,
        "retention_requests_days": 7,
        "retention_notifications_days": 20,
        "reminder_minutes_before_end": 5,
        "overstay_grace_minutes": 15,
        "max_days_ahead": 30,
    }
    BuildingSettings.model_validate(building.settings)  # the new code loads it
    values = dict(db.execute(sa.text("SELECT key, value FROM system_settings")).all())
    assert values == {
        "retention_bookings_days": 30,
        "retention_audit_log_months": 24,
        "retention_requests_days": -1,  # not set stays not set
    }
