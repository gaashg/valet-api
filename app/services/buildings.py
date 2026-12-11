# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The building's name (2026-12-11).

The system admin gives a working name on creating a building. Its building admin keeps or
changes it on first opening the admin area, and can rename it later. The name shows in
emails ("השכנייה של ..."), notifications, the join screen and the guest page.
"""

import unicodedata
import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, StringConstraints
from sqlalchemy.orm import Session

from app.models import Building
from app.services import audit

MIN_NAME = 2
MAX_NAME = 60


def clean_building_name(value: str) -> str:
    """NFC, one space between words, 2 to 60 characters.

    Control, format, private and unassigned characters are refused, not removed: the name
    goes into email subjects, so a line break must never reach them, and a direction
    override could make it read as something else.
    """
    text = unicodedata.normalize("NFC", value)
    if any(unicodedata.category(char).startswith("C") for char in text):
        raise ValueError("the name has a control or format character")
    text = " ".join(text.split())
    if not MIN_NAME <= len(text) <= MAX_NAME:
        raise ValueError(f"the name has {MIN_NAME} to {MAX_NAME} characters")
    return text


BuildingName = Annotated[
    str, StringConstraints(max_length=200), AfterValidator(clean_building_name)
]


def save_name(
    db: Session, building: Building, actor_id: uuid.UUID, name: str, now: datetime
) -> None:
    """Name the building, or rename it. Saving the same name again only marks it named."""
    if name == building.name and building.named_at is not None:
        return
    building.name = name
    if building.named_at is None:
        building.named_at = now
    audit.record(
        db,
        action="building.name",
        entity="building",
        entity_id=building.id,
        building_id=building.id,
        actor_id=actor_id,
        change={"building_name": name},
    )
