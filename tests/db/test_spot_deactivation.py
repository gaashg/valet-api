# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The building admin turns a spot off and on (CR-17, open issue 14).

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7.
"""

import uuid
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AuditLog, Availability, AvailabilityRule, Booking, Building, Profile, Spot
from app.models.enums import BookingStatus, CancelReason
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import Clock
from tests.db.notify_helpers import at, book, free, iso, kinds, make_people, tick

pytestmark = pytest.mark.db


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot], clock: Clock) -> dict[str, Profile]:
    return make_people(db, building, spots)


def admin_headers(people: dict[str, Profile]) -> dict[str, str]:
    return bearer(people["admin"].user_id, aal="aal2")


def windows(db: Session, spot: Spot) -> list[tuple]:
    db.expire_all()
    found = db.scalars(
        sa.select(Availability)
        .where(Availability.spot_id == spot.id)
        .order_by(sa.func.lower(Availability.period))
    )
    return [(Interval.of(w.period).start, Interval.of(w.period).end) for w in found]


def found(client: TestClient, people: dict[str, Profile], start: datetime, end: datetime) -> bool:
    """Whether the booker's search finds any free time for the period."""
    response = client.get(
        "/api/search",
        params={"start": iso(start), "end": iso(end)},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 200, response.text
    return bool(response.json()["spots"])


def listed(client: TestClient, people: dict[str, Profile], spot: Spot) -> dict:
    spots = client.get("/api/admin/spots", headers=admin_headers(people)).json()
    return next(s for s in spots if s["id"] == str(spot.id))


def test_turning_a_spot_off_asks_then_cancels_what_has_not_started(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    spot7 = spots[0]
    free(db, spot7, at(6), at(14))
    started = book(client, people["booker"], spot7, at(6), at(8))
    clock.now = at(6.5)
    tick(client)
    later = book(client, people["booker"], spot7, at(10), at(12))
    rule = {"spot_id": str(spot7.id), "weekdays": [1, 2, 3, 4, 5, 6, 7]}
    response = client.post(
        "/api/availability/rules",
        json=rule | {"start_time": "20:00", "end_time": "22:00"},
        headers=bearer(people["owner7"].user_id),
    )
    assert response.status_code == 200, response.text

    # Only the booking that hasn't started counts.
    assert listed(client, people, spot7)["future_bookings"] == 1
    before = windows(db, spot7)
    assert found(client, people, at(18), at(20))
    [rule_row] = db.scalars(sa.select(AvailabilityRule)).all()
    expanded_until = rule_row.expanded_until
    url = f"/api/admin/spots/{spot7.id}"
    response = client.patch(url, json={"is_active": False}, headers=admin_headers(people))
    assert (response.status_code, response.json()["code"]) == (409, "SPOT_HAS_BOOKINGS")
    db.expire_all()
    assert db.get_one(Spot, spot7.id).is_active  # nothing changed

    response = client.patch(
        url, json={"is_active": False, "cancel_bookings": True}, headers=admin_headers(people)
    )
    assert response.status_code == 200, response.text
    assert (response.json()["is_active"], response.json()["future_bookings"]) == (False, 0)

    db.expire_all()
    assert db.get_one(Booking, uuid.UUID(started)).status == BookingStatus.ACTIVE
    row = db.get_one(Booking, uuid.UUID(later))
    assert (row.status, row.cancel_reason) == (BookingStatus.CANCELLED, CancelReason.MAINTENANCE)
    # The windows and the rule stay as they were: an inactive spot's can't be used.
    assert windows(db, spot7) == before
    [kept] = db.scalars(sa.select(AvailabilityRule)).all()
    assert kept.expanded_until == expanded_until
    assert "booking_cancelled" in kinds(client, people["booker"])
    owner_kinds = kinds(client, people["owner7"])
    assert owner_kinds.count("spot_deactivated") == 1
    assert "spot_booking_cancelled" not in owner_kinds
    [change] = [
        r.change for r in db.scalars(sa.select(AuditLog).where(AuditLog.action == "spot.edit"))
    ]
    assert change == {"fields": ["is_active"], "cancelled": 1}

    # Publishing fails while the spot is off, and the kept windows can't be found.
    body = {"spot_id": str(spot7.id), "start": iso(at(30)), "end": iso(at(32))}
    response = client.post("/api/availability", json=body, headers=bearer(people["owner7"].user_id))
    assert (response.status_code, response.json()["code"]) == (409, "SPOT_INACTIVE")
    assert not found(client, people, at(10), at(12))
    assert not found(client, people, at(18), at(20))


def test_turning_a_spot_on_continues_its_rules(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    """Off and on again: what the owner withdrew from a rule's day stays withdrawn, and
    only the days that came into the horizon meanwhile are added (CR-17)."""
    spot7 = spots[0]
    db.get(Building, spot7.building_id).settings = {"max_days_ahead": 14}
    db.commit()
    owner = bearer(people["owner7"].user_id)
    rule = {"spot_id": str(spot7.id), "weekdays": [1, 2, 3, 4, 5, 6, 7]}
    response = client.post(
        "/api/availability/rules",
        json=rule | {"start_time": "08:00", "end_time": "20:00"},
        headers=owner,
    )
    assert response.status_code == 200, response.text
    # Next Tuesday (the test day is a Thursday), 14:00-17:00 in Israel: part of a day.
    tuesday = 5 * 24
    gap = {"spot_id": str(spot7.id), "start": iso(at(tuesday + 12)), "end": iso(at(tuesday + 15))}
    response = client.delete("/api/availability", params=gap, headers=owner)
    assert response.status_code == 200, response.text
    before = windows(db, spot7)
    assert (at(tuesday + 6), at(tuesday + 12)) in before
    assert (at(tuesday + 15), at(tuesday + 18)) in before

    url = f"/api/admin/spots/{spot7.id}"
    # No bookings: no confirmation needed.
    response = client.patch(url, json={"is_active": False}, headers=admin_headers(people))
    assert response.status_code == 200, response.text
    clock.now += timedelta(days=2)
    tick(client)  # the tick doesn't expand an inactive spot's rules
    # The daily job deleted the windows that ended over a day ago (DR-2).
    before = [w for w in before if w[1] > clock.now - timedelta(days=1)]
    assert windows(db, spot7) == before

    response = client.patch(url, json={"is_active": True}, headers=admin_headers(people))
    assert response.status_code == 200, response.text
    after = windows(db, spot7)
    # Tuesday's withdrawn hours stay unpublished, and nothing before is doubled.
    assert after[: len(before)] == before
    # The two days that came into the horizon while the spot was off are added.
    last = before[-1][0]
    assert after[len(before) :] == [
        (last + timedelta(days=1), last + timedelta(days=1, hours=12)),
        (last + timedelta(days=2), last + timedelta(days=2, hours=12)),
    ]
    assert "spot_reactivated" in kinds(client, people["owner7"])
