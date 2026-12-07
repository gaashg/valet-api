# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Search: free time = availability minus bookings (design 7.6, 9.2, 14.2).

The clock starts on Thursday 10 December 2026 at 06:00 UTC, which is 08:00 in Israel.
Spot 7 belongs to one owner, spot 12 to another, and spot 15 to the searcher.
"""

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Availability, Booking, Building, Profile, RateHit, SecurityEvent, Spot
from app.models.enums import BookingStatus, MemberStatus
from app.services import attempts
from app.services import security_events as events
from app.services.spots import assign
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, Clock, make_member, make_profile

pytestmark = pytest.mark.db


def at(hour: float, day: int = 10) -> datetime:
    return datetime(2026, 12, day, tzinfo=UTC) + timedelta(hours=hour)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    names = {"owner7": "נועה לוי", "owner12": "אבי מזרחי", "searcher": "דנה כהן"}
    people = {}
    for (key, name), spot in zip(names.items(), spots, strict=True):
        profile = make_profile(db, f"{key}@example.org", name=name)
        make_member(db, building, profile)
        assign(spot, profile.user_id, LONG_AGO)
        people[key] = profile
    db.commit()
    return people


def free(db: Session, spot: Spot, start: datetime, end: datetime) -> None:
    """Availability straight into the table, so search is tested on its own."""
    db.add(
        Availability(
            building_id=spot.building_id,
            spot_id=spot.id,
            period=Interval(start, end).as_range(),
            created_by="test",
        )
    )
    db.commit()


def book(
    db: Session,
    spot: Spot,
    start: datetime,
    end: datetime,
    status: BookingStatus = BookingStatus.CONFIRMED,
) -> None:
    db.add(
        Booking(
            building_id=spot.building_id,
            spot_id=spot.id,
            period=Interval(start, end).as_range(),
            status=status,
        )
    )
    db.commit()


def search(client: TestClient, user: Profile, start: datetime, end: datetime, quantity: int = 1):
    params = {"start": start.isoformat(), "end": end.isoformat(), "quantity": quantity}
    return client.get("/api/search", params=params, headers=bearer(user.user_id))


def numbers(response) -> list[str]:
    return [s["number"] for s in response.json()["spots"]]


def test_full_spots_come_first_then_partial_by_free_time(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[1], at(10), at(11))  # spot 12: two hours in two parts
    free(db, spots[1], at(13), at(14))
    free(db, spots[0], at(8), at(18))  # spot 7: the whole period

    response = search(client, people["searcher"], at(9), at(15), quantity=2)
    assert response.status_code == 200
    body = response.json()
    assert (body["start"], body["end"]) == (iso(at(9)), iso(at(15)))
    assert body["quantity"] == 2
    assert body["full_count"] == 1
    seven, twelve = body["spots"]
    assert seven == {
        "spot_id": str(spots[0].id),
        "number": "7",
        "floor": "-1",
        "entrance": None,
        "full": True,
        "free_minutes": 360,
        "free": [{"start": iso(at(9)), "end": iso(at(15))}],
    }
    assert (twelve["number"], twelve["full"], twelve["free_minutes"]) == ("12", False, 120)
    assert twelve["free"] == [
        {"start": iso(at(10)), "end": iso(at(11))},
        {"start": iso(at(13)), "end": iso(at(14))},
    ]


def test_bookings_are_subtracted(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(18))
    book(db, spots[0], at(11), at(12))
    book(db, spots[0], at(12), at(13), status=BookingStatus.CANCELLED)
    book(db, spots[0], at(13), at(14), status=BookingStatus.ACTIVE)
    book(db, spots[0], at(14), at(14.5), status=BookingStatus.OVERSTAY)

    spot = search(client, people["searcher"], at(9), at(15)).json()["spots"][0]
    assert spot["full"] is False
    assert spot["free"] == [
        {"start": iso(at(9)), "end": iso(at(11))},
        {"start": iso(at(12)), "end": iso(at(13))},
        {"start": iso(at(14.5)), "end": iso(at(15))},
    ]
    assert spot["free_minutes"] == 210


def test_a_fully_booked_spot_is_not_shown(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(18))
    book(db, spots[0], at(8), at(18))
    response = search(client, people["searcher"], at(9), at(15))
    assert response.json()["spots"] == []
    assert response.json()["full_count"] == 0


def test_touching_windows_count_as_one(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    # Publishing merges them, but search must not depend on it.
    free(db, spots[0], at(8), at(12))
    free(db, spots[0], at(12), at(16))
    spot = search(client, people["searcher"], at(10), at(14)).json()["spots"][0]
    assert spot["full"] is True
    assert spot["free"] == [{"start": iso(at(10)), "end": iso(at(14))}]


def test_back_to_back_booking_leaves_the_spot_free(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(18))
    book(db, spots[0], at(8), at(10))
    book(db, spots[0], at(14), at(16))
    spot = search(client, people["searcher"], at(10), at(14)).json()["spots"][0]
    assert spot["full"] is True


def test_across_midnight(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(20), at(6, day=11))
    spot = search(client, people["searcher"], at(22), at(2, day=11)).json()["spots"][0]
    assert spot["full"] is True
    assert spot["free_minutes"] == 240


def test_times_are_rounded_out_to_ten_minutes(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(9), at(10))
    body = search(client, people["searcher"], at(9 + 5 / 60), at(9 + 55 / 60)).json()
    assert (body["start"], body["end"]) == (iso(at(9)), iso(at(10)))
    assert body["spots"][0]["full"] is True


def test_a_search_from_now_starts_at_the_current_slot(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    clock.now = at(6 + 7 / 60)
    free(db, spots[0], at(6), at(8))
    body = search(client, people["searcher"], at(5), at(8)).json()
    assert body["start"] == iso(at(6))
    assert body["spots"][0]["full"] is True


def test_own_spots_are_left_out(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    for spot in spots:
        free(db, spot, at(8), at(18))
    assert numbers(search(client, people["searcher"], at(9), at(15))) == ["7", "12"]
    assert numbers(search(client, people["owner7"], at(9), at(15))) == ["12", "15"]


def test_inactive_spots_are_left_out(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(18))
    free(db, spots[1], at(8), at(18))
    spots[0].is_active = False
    db.commit()
    assert numbers(search(client, people["searcher"], at(9), at(15))) == ["12"]


def test_another_buildings_spots_never_show(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    other = Building(name="Other", join_code="other123")
    db.add(other)
    db.flush()
    foreign = Spot(building_id=other.id, number="3")
    db.add(foreign)
    db.commit()
    free(db, foreign, at(8), at(18))
    assert numbers(search(client, people["searcher"], at(9), at(15))) == []


def test_results_name_no_one(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(18))
    text = search(client, people["searcher"], at(9), at(15)).text
    owner = people["owner7"]
    for secret in (owner.full_name, str(owner.user_id), owner.phone, "owner7@"):
        assert secret not in text


def test_equal_spots_are_in_natural_number_order(
    client: TestClient,
    clock: Clock,
    db: Session,
    building: Building,
    people: dict[str, Profile],
    spots: list[Spot],
) -> None:
    extra = [Spot(building_id=building.id, number=n) for n in ("100", "9")]
    db.add_all(extra)
    db.commit()
    for spot in [*spots[:2], *extra]:
        free(db, spot, at(8), at(18))
    assert numbers(search(client, people["searcher"], at(9), at(15))) == ["7", "9", "12", "100"]


def test_search_limits(
    client: TestClient, clock: Clock, db: Session, building: Building, people: dict[str, Profile]
) -> None:
    building.settings = {"max_days_ahead": 14}
    db.commit()
    searcher = people["searcher"]
    cases = [
        ((at(12), at(10)), 422, "INVALID_RANGE"),
        ((at(2), at(5)), 422, "IN_THE_PAST"),
        ((at(8), at(20, day=10) + timedelta(minutes=10)), 422, "BOOKING_TOO_LONG"),
        ((at(8, day=24), at(9, day=24)), 422, "TOO_FAR_AHEAD"),
    ]
    for (start, end), status, code in cases:
        response = search(client, searcher, start, end)
        assert (response.status_code, response.json()["code"]) == (status, code)
    # Exactly 12 hours, ending exactly 14 days from now: allowed.
    assert search(client, searcher, at(8), at(20)).status_code == 200
    assert search(client, searcher, at(5, day=24), at(6, day=24)).status_code == 200

    assert search(client, searcher, at(9), at(10), quantity=0).json()["code"] == "VALIDATION_ERROR"
    assert search(client, searcher, at(9), at(10), quantity=21).status_code == 422
    params = {"start": "2026-12-10T09:00", "end": "2026-12-10T10:00"}
    response = client.get("/api/search", params=params, headers=bearer(searcher.user_id))
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_residents_search_three_days_ahead_by_default(
    client: TestClient, clock: Clock, people: dict[str, Profile]
) -> None:
    """Design review DR-1, open issue 20: the owner chose 3 days."""
    searcher = people["searcher"]
    assert search(client, searcher, at(5, day=13), at(6, day=13)).status_code == 200
    too_far = search(client, searcher, at(9, day=13), at(10, day=13))
    assert too_far.json()["code"] == "TOO_FAR_AHEAD"


def test_only_active_residents_search(
    client: TestClient, clock: Clock, db: Session, building: Building
) -> None:
    pending = make_profile(db, "pending@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)
    response = search(client, pending, at(9), at(10))
    assert (response.status_code, response.json()["code"]) == (403, "NOT_ACTIVE_MEMBER")
    response = client.get("/api/search", params={"start": iso(at(9)), "end": iso(at(10))})
    assert response.status_code == 401


def test_published_rule_time_is_found(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    """End to end: a rule's window is found by a neighbour, minus a booking."""
    body = {
        "spot_id": str(spots[0].id),
        "weekdays": [5],
        "start_time": "08:00",
        "end_time": "17:00",
    }
    owner = people["owner7"]
    response = client.post("/api/availability/rules", json=body, headers=bearer(owner.user_id))
    assert response.status_code == 200
    book(db, spots[0], at(6, day=11), at(8, day=11))
    spot = search(client, people["searcher"], at(6, day=11), at(12, day=11)).json()["spots"][0]
    assert spot["number"] == "7"
    assert spot["free"] == [{"start": iso(at(8, day=11)), "end": iso(at(12, day=11))}]


# --- per-user limits (design review DR-1) ---------------------------------------------


def used(db: Session, user: Profile, limit: attempts.Limit, count: int, at: datetime) -> None:
    key = attempts._key(attempts.user_key(user.user_id))
    db.add_all(RateHit(bucket=limit.bucket, key=key, at=at) for _ in range(count))
    db.commit()


def count(client: TestClient, user: Profile, start: datetime, end: datetime):
    params = {"start": start.isoformat(), "end": end.isoformat()}
    return client.get("/api/search/count", params=params, headers=bearer(user.user_id))


def test_a_hundred_and_twenty_searches_an_hour(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile]
) -> None:
    searcher, other = people["searcher"], people["owner7"]
    used(db, searcher, attempts.SEARCH_USER, 119, clock.now - timedelta(minutes=30))
    assert search(client, searcher, at(9), at(10)).status_code == 200
    refused = search(client, searcher, at(9), at(10))
    assert (refused.status_code, refused.json()["code"]) == (429, "RATE_LIMITED")
    assert int(refused.headers["Retry-After"]) == 30 * 60
    assert search(client, other, at(9), at(10)).status_code == 200  # per user
    assert count(client, searcher, at(9), at(10)).status_code == 200  # its own limit
    [event] = db.scalars(sa.select(SecurityEvent)).all()
    assert (event.kind, event.user_id, event.detail["route"]) == (
        events.RATE_LIMITED,
        searcher.user_id,
        "/api/search",
    )
    clock.now += timedelta(minutes=31)
    assert search(client, searcher, at(9, day=11), at(10, day=11)).status_code == 200


def test_six_hundred_searches_a_day(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile]
) -> None:
    searcher = people["searcher"]
    used(db, searcher, attempts.SEARCH_USER_DAY, 600, clock.now - timedelta(hours=5))
    assert search(client, searcher, at(9), at(10)).json()["code"] == "RATE_LIMITED"
    clock.now += timedelta(hours=19, minutes=1)
    assert search(client, searcher, at(9, day=11), at(10, day=11)).status_code == 200


def test_the_count_says_only_how_many_are_free(
    client: TestClient, clock: Clock, db: Session, people: dict[str, Profile], spots: list[Spot]
) -> None:
    for spot in spots:  # the searcher's own spot 15 never counts
        free(db, spot, at(8), at(12))
    assert count(client, people["searcher"], at(9), at(10)).json() == {"full_count": 2}
    assert count(client, people["searcher"], at(9), at(13)).json() == {"full_count": 0}
    used(db, people["searcher"], attempts.COUNT_USER, 118, clock.now)
    assert count(client, people["searcher"], at(9), at(10)).status_code == 429
    assert search(client, people["searcher"], at(9), at(10)).status_code == 200
