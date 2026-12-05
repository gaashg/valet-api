# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The residents list inside each spot: two entry formats, and times kept (CR-23)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.models import Building, Spot
from app.services import spots as service
from tests.db.conftest import make_member, make_profile

pytestmark = pytest.mark.db

SINCE = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def timed(user_id: uuid.UUID) -> dict[str, str]:
    return {"user": str(user_id), "since": SINCE.isoformat()}


@pytest.fixture
def two(db: Session, building: Building) -> tuple[uuid.UUID, uuid.UUID]:
    ids = []
    for n in range(2):
        profile = make_profile(db, f"r{n}@example.org")
        make_member(db, building, profile)
        ids.append(profile.user_id)
    return ids[0], ids[1]


def test_both_formats_are_read(db: Session, spots: list[Spot], two: tuple) -> None:
    old, new = two
    spots[0].assigned_residents = [str(old), timed(new)]
    db.commit()
    db.expire_all()
    assert service.residents_of(spots[0]) == {old, new}
    assert service.assigned_since(spots[0], old) is None
    assert service.assigned_since(spots[0], new) == SINCE


def test_changes_keep_each_remaining_resident_time(
    db: Session, building: Building, spots: list[Spot], two: tuple
) -> None:
    first, second = two
    spot = spots[0]
    spot.assigned_residents = [timed(first)]
    db.commit()

    later = SINCE + timedelta(days=3)
    service.assign(spot, first, later)  # already there
    assert spot.assigned_residents == [timed(first)]

    service.set_residents(db, building.id, first, spot.id, [first, second], later)
    db.commit()
    db.expire_all()
    assert service.assigned_since(spot, first) == SINCE
    assert service.assigned_since(spot, second) == later
    assert service.residents_of(spot) == {first, second}

    service.unassign(spot, second)
    assert spot.assigned_residents == [timed(first)]
    service.unassign(spot, first)
    assert spot.assigned_residents is None
