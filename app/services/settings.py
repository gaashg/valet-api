# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building settings and the system admin's global values (design 7.1).

A global value set by the system admin wins over the building's value, and the building
admin sees that field locked. ``-1`` in ``system_settings`` means "not set".
"""

import uuid
from typing import Any

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import NOT_SET, RETENTION_KEYS, Building, BuildingSettings, SystemSetting
from app.services import audit

_DEFAULTS = BuildingSettings()


def global_values(db: Session) -> dict[str, int]:
    """The retention values the system admin set. Keys that are not set are left out."""
    rows = db.scalars(sa.select(SystemSetting).where(SystemSetting.key.in_(RETENTION_KEYS)))
    return {row.key: row.value for row in rows if row.value != NOT_SET}


def effective_settings(db: Session, building: Building) -> BuildingSettings:
    """What the building runs with: global values, then the building's, then defaults."""
    values = building.effective_settings().model_dump()
    values.update(global_values(db))
    return BuildingSettings.model_validate(values)


def update_building_settings(
    db: Session, building: Building, admin_id: uuid.UUID, changes: dict[str, Any]
) -> None:
    """Apply an admin's changes. A field the system admin set globally can't be changed."""
    locked = set(global_values(db))
    if locked & set(changes):
        raise ApiError(409, "SETTING_LOCKED")
    merged = building.effective_settings().model_dump() | changes
    try:
        validated = BuildingSettings.model_validate(merged)
    except ValidationError:
        raise ApiError(422, "VALIDATION_ERROR") from None
    # Store only what differs from the defaults, so a later change to a default applies.
    stored = {
        key: value
        for key, value in validated.model_dump().items()
        if value != getattr(_DEFAULTS, key)
    }
    before = building.settings or {}
    building.settings = stored
    changed = sorted(k for k in set(before) | set(stored) if before.get(k) != stored.get(k))
    if changed:
        audit.record(
            db,
            action="building.settings",
            entity="building",
            entity_id=building.id,
            building_id=building.id,
            actor_id=admin_id,
            change={"fields": changed},
        )


def system_values(db: Session) -> dict[str, int]:
    """Every retention key, with -1 where the system admin set nothing."""
    values = dict.fromkeys(RETENTION_KEYS, NOT_SET)
    values.update(global_values(db))
    return values


def set_system_values(db: Session, admin_id: uuid.UUID, changes: dict[str, int]) -> None:
    rows = {
        row.key: row
        for row in db.scalars(
            sa.select(SystemSetting).where(SystemSetting.key.in_(changes)).with_for_update()
        )
    }
    for key, value in changes.items():
        row = rows.get(key)
        if row is None:
            row = SystemSetting(key=key)
            db.add(row)
        row.value = value
        row.updated_by = admin_id
        row.updated_at = sa.func.now()
    audit.record(db, action="system.settings", entity="system", actor_id=admin_id, change=changes)
