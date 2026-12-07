# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Publishing free time and recurring rules (design 7.5, 8.1, 10.3, 14.2).

The clock starts on Thursday 10 December 2026 at 06:00 UTC, which is 08:00 in Israel.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Availability, AvailabilityRule, Booking, Building, Profile, Spot
from app.models.enums import BookingStatus, MemberStatus
from app.services.spots import assign
from app.timeslots import Interval, union
from tests.auth_helpers import bearer
from tests.db.conftest import DAY, LONG_AGO, Clock, make_member, make_profile

pytestmark = pytest.mark.db

SECRET = {"X-Internal-Secret": "test-internal-route-secret-0123456789abcdef"}


def at(hour: float, day: int = 10, month: int = 12, year: int = 2026) -> datetime:
    """A UTC time, in hours from midnight."""
    return datetime(year, month, day, tzinfo=UTC) + timedelta(hours=hour)


def period(start: datetime, end: datetime) -> dict[str, str]:
    return {"start": start.isoformat(), "end": end.isoformat()}


@pytest.fixture(autouse=True)
def two_weeks_ahead(db: Session, building: Building) -> None:
    """These tests were written for a 14-day horizon; the default is 3 days since DR-1."""
    building.settings = {"max_days_ahead": 14}
    db.commit()


@pytest.fixture
def owner(db: Session, building: Building, spots: list[Spot]) -> Profile:
    """Assigned to spot 7."""
    profile = make_profile(db, "owner@example.org", name="נועה לוי")
    make_member(db, building, profile)
    assign(spots[0], profile.user_id, LONG_AGO)
    db.commit()
    return profile


@pytest.fixture
def neighbour(db: Session, building: Building) -> Profile:
    profile = make_profile(db, "neighbour@example.org", name="אבי מזרחי")
    make_member(db, building, profile)
    return profile


def publish(client: TestClient, user: Profile, spot: Spot, start: datetime, end: datetime):
    return client.post(
        "/api/availability",
        json={"spot_id": str(spot.id), **period(start, end)},
        headers=bearer(user.user_id),
    )


def rows(db: Session, spot: Spot) -> list[Availability]:
    db.expire_all()
    return list(
        db.scalars(
            sa.select(Availability)
            .where(Availability.spot_id == spot.id)
            .order_by(sa.func.lower(Availability.period), Availability.created_at)
        )
    )


def windows(db: Session, spot: Spot) -> list[Interval]:
    """The spot's published time: the union of its windows, whatever their sources."""
    return union(Interval.of(w.period) for w in rows(db, spot))


def book(db: Session, spot: Spot, start: datetime, end: datetime, status=BookingStatus.CONFIRMED):
    db.add(
        Booking(
            building_id=spot.building_id,
            spot_id=spot.id,
            period=Interval(start, end).as_range(),
            status=status,
        )
    )
    db.commit()


def withdraw(client: TestClient, user: Profile, spot: Spot, start: datetime, end: datetime):
    params = {"spot_id": str(spot.id), **period(start, end)}
    return client.delete("/api/availability", params=params, headers=bearer(user.user_id))


def add_rule(client: TestClient, user: Profile, spot: Spot, **fields):
    body = {"spot_id": str(spot.id), "weekdays": [1, 2, 3, 4, 5, 6, 7]}
    body.update({"start_time": "08:00", "end_time": "17:00"}, **fields)
    return client.post("/api/availability/rules", json=body, headers=bearer(user.user_id))


# --- windows -------------------------------------------------------------------------


def test_publish_rounds_out_and_merges_touching_windows(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    response = publish(client, owner, spots[0], at(10 + 3 / 60), at(11 + 57 / 60))
    assert response.status_code == 200
    assert windows(db, spots[0]) == [Interval(at(10), at(12))]

    assert publish(client, owner, spots[0], at(12), at(14)).status_code == 200
    assert windows(db, spots[0]) == [Interval(at(10), at(14))]

    assert publish(client, owner, spots[0], at(13), at(15)).status_code == 200
    assert publish(client, owner, spots[0], at(16), at(17)).status_code == 200
    assert windows(db, spots[0]) == [Interval(at(10), at(15)), Interval(at(16), at(17))]

    # Filling the gap joins everything into one window.
    assert publish(client, owner, spots[0], at(15), at(16)).status_code == 200
    assert windows(db, spots[0]) == [Interval(at(10), at(17))]

    mine = response.json()["spots"]
    assert [s["number"] for s in mine] == ["7"]


def test_publish_across_midnight(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    assert publish(client, owner, spots[0], at(20), at(24)).status_code == 200
    assert publish(client, owner, spots[0], at(24), at(30)).status_code == 200
    assert windows(db, spots[0]) == [Interval(at(20), at(6, day=11))]


def test_free_now_starts_at_the_current_slot(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    clock.now = at(6 + 7 / 60)  # 06:07
    assert publish(client, owner, spots[0], at(5), at(8)).status_code == 200
    assert windows(db, spots[0]) == [Interval(at(6), at(8))]


def test_publish_limits(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    cases = [
        ((at(10), at(10 + 20 / 60)), 422, "WINDOW_TOO_SHORT"),
        ((at(12), at(10)), 422, "INVALID_RANGE"),
        ((at(2), at(5)), 422, "IN_THE_PAST"),
        ((at(10), at(10) + timedelta(days=91)), 422, "TOO_FAR_AHEAD"),
    ]
    for (start, end), status, code in cases:
        response = publish(client, owner, spots[0], start, end)
        assert (response.status_code, response.json()["code"]) == (status, code)
    # 25 minutes is rounded out to 30, which is enough.
    assert publish(client, owner, spots[0], at(10 + 5 / 60), at(10.5)).status_code == 200

    naive = {"spot_id": str(spots[0].id), "start": "2026-12-10T10:00", "end": "2026-12-10T12:00"}
    response = client.post("/api/availability", json=naive, headers=bearer(owner.user_id))
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_only_assigned_residents_publish(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    neighbour: Profile,
    spots: list[Spot],
) -> None:
    response = publish(client, neighbour, spots[0], at(10), at(12))
    assert (response.status_code, response.json()["code"]) == (403, "NOT_YOUR_SPOT")

    other = Building(name="Other", join_code="other123")
    db.add(other)
    db.flush()
    foreign = Spot(building_id=other.id, number="1")
    assign(foreign, owner.user_id, LONG_AGO)
    db.add(foreign)
    db.commit()
    response = publish(client, owner, foreign, at(10), at(12))
    assert (response.status_code, response.json()["code"]) == (404, "SPOT_NOT_FOUND")
    assert windows(db, spots[0]) == windows(db, foreign) == []


def test_pending_or_inactive_cannot_publish(
    client: TestClient, clock: Clock, db: Session, building: Building, spots: list[Spot]
) -> None:
    pending = make_profile(db, "pending@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)
    assign(spots[1], pending.user_id, LONG_AGO)
    db.commit()
    response = publish(client, pending, spots[1], at(10), at(12))
    assert (response.status_code, response.json()["code"]) == (403, "NOT_ACTIVE_MEMBER")


def test_inactive_spot_cannot_be_published(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    spots[0].is_active = False
    db.commit()
    response = publish(client, owner, spots[0], at(10), at(12))
    assert (response.status_code, response.json()["code"]) == (409, "SPOT_INACTIVE")


def test_withdraw_splits_a_window(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    publish(client, owner, spots[0], at(8), at(18))
    response = withdraw(client, owner, spots[0], at(10), at(12))
    assert response.status_code == 200
    assert windows(db, spots[0]) == [Interval(at(8), at(10)), Interval(at(12), at(18))]
    assert [(w["start"], w["end"]) for w in response.json()["spots"][0]["windows"]] == [
        ("2026-12-10T08:00:00Z", "2026-12-10T10:00:00Z"),
        ("2026-12-10T12:00:00Z", "2026-12-10T18:00:00Z"),
    ]


def test_withdraw_refuses_a_booked_part(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    publish(client, owner, spots[0], at(8), at(18))
    book(db, spots[0], at(13), at(14))
    book(db, spots[0], at(15), at(16), status=BookingStatus.CANCELLED)

    def remove(start: datetime, end: datetime):
        return withdraw(client, owner, spots[0], start, end)

    response = remove(at(12), at(15))
    assert (response.status_code, response.json()["code"]) == (409, "HAS_BOOKINGS")
    assert remove(at(14), at(18)).status_code == 200  # touches the booking; cancelled is free
    assert windows(db, spots[0]) == [Interval(at(8), at(14))]


def test_neighbour_cannot_withdraw(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    neighbour: Profile,
    spots: list[Spot],
) -> None:
    publish(client, owner, spots[0], at(8), at(18))
    response = withdraw(client, neighbour, spots[0], at(8), at(18))
    assert response.json()["code"] == "NOT_YOUR_SPOT"
    assert windows(db, spots[0]) == [Interval(at(8), at(18))]


# --- rules ---------------------------------------------------------------------------


def test_rule_expands_up_to_the_booking_horizon(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    response = add_rule(client, owner, spots[0])
    assert response.status_code == 200
    found = windows(db, spots[0])
    # Today (from now, 08:00 local) through 14 days ahead: 15 windows.
    assert len(found) == 15
    assert found[0] == Interval(at(6), at(15))
    assert found[1] == Interval(at(6, day=11), at(15, day=11))
    assert found[-1] == Interval(at(6, day=24), at(15, day=24))
    rule = response.json()["spots"][0]["rules"][0]
    assert rule["valid_from"] == "2026-12-10"
    assert rule["start_time"] == "08:00:00"
    db.expire_all()
    assert db.scalar(sa.select(AvailabilityRule.expanded_until)) == date(2026, 12, 24)


def test_rule_weekdays_and_overnight_hours(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    # Fridays, 22:00 to 06:00 the next morning.
    response = add_rule(client, owner, spots[0], weekdays=[5], start_time="22:00", end_time="06:00")
    assert response.status_code == 200
    assert windows(db, spots[0]) == [
        Interval(at(20, day=11), at(4, day=12)),
        Interval(at(20, day=18), at(4, day=19)),
    ]


def test_rule_validity_period(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    add_rule(client, owner, spots[0], valid_from="2026-12-14", valid_until="2026-12-15")
    assert windows(db, spots[0]) == [
        Interval(at(6, day=14), at(15, day=14)),
        Interval(at(6, day=15), at(15, day=15)),
    ]


def test_rule_window_merges_with_a_touching_manual_window(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    publish(client, owner, spots[0], at(15), at(16))  # 17:00-18:00 local
    body = add_rule(client, owner, spots[0]).json()
    found = body["spots"][0]["windows"]
    assert (found[0]["start"], found[0]["end"]) == ("2026-12-10T06:00:00Z", "2026-12-10T16:00:00Z")
    assert found[0]["rule_id"] is None  # partly by hand
    assert found[1]["rule_id"] == body["spots"][0]["rules"][0]["id"]


def test_rule_validation(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    neighbour: Profile,
    spots: list[Spot],
) -> None:
    def code(response) -> tuple[int, str]:
        return response.status_code, response.json()["code"]

    assert code(add_rule(client, owner, spots[0], weekdays=[0])) == (422, "VALIDATION_ERROR")
    assert code(add_rule(client, owner, spots[0], weekdays=[])) == (422, "VALIDATION_ERROR")
    assert code(add_rule(client, owner, spots[0], start_time="08:00+02:00")) == (
        422,
        "VALIDATION_ERROR",
    )
    assert code(add_rule(client, owner, spots[0], end_time="08:20")) == (422, "WINDOW_TOO_SHORT")
    assert code(
        add_rule(client, owner, spots[0], valid_from="2026-12-20", valid_until="2026-12-19")
    ) == (422, "INVALID_RANGE")
    assert code(add_rule(client, neighbour, spots[0])) == (403, "NOT_YOUR_SPOT")
    assert windows(db, spots[0]) == []


def test_rules_per_spot_are_limited(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    for _ in range(10):
        assert add_rule(client, owner, spots[0], weekdays=[1]).status_code == 200
    response = add_rule(client, owner, spots[0], weekdays=[1])
    assert (response.status_code, response.json()["code"]) == (429, "LIMIT_REACHED")


def test_skip_a_date(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    rule_id = add_rule(client, owner, spots[0]).json()["spots"][0]["rules"][0]["id"]
    response = client.post(
        f"/api/availability/rules/{rule_id}/skip",
        json={"date": "2026-12-12"},
        headers=bearer(owner.user_id),
    )
    assert response.status_code == 200
    assert response.json()["spots"][0]["rules"][0]["skip_dates"] == ["2026-12-12"]
    found = windows(db, spots[0])
    assert len(found) == 14
    assert Interval(at(6, day=12), at(15, day=12)) not in found

    # A date beyond the horizon is remembered, and the tick doesn't create it.
    client.post(
        f"/api/availability/rules/{rule_id}/skip",
        json={"date": "2026-12-26"},
        headers=bearer(owner.user_id),
    )
    clock.now = at(6, day=13)
    assert client.post("/api/internal/tick", headers=SECRET).json()["rules_expanded"] == 1
    found = windows(db, spots[0])
    assert Interval(at(6, day=26), at(15, day=26)) not in found
    assert Interval(at(6, day=27), at(15, day=27)) in found


def test_skip_refuses_a_booked_date_and_the_past(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    rule_id = add_rule(client, owner, spots[0]).json()["spots"][0]["rules"][0]["id"]
    book(db, spots[0], at(9, day=11), at(10, day=11))

    def skip(day: str):
        return client.post(
            f"/api/availability/rules/{rule_id}/skip",
            json={"date": day},
            headers=bearer(owner.user_id),
        )

    assert skip("2026-12-11").json()["code"] == "HAS_BOOKINGS"
    assert skip("2026-12-09").json()["code"] == "IN_THE_PAST"
    assert len(windows(db, spots[0])) == 15


def test_delete_rule_keeps_booked_time(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    rule_id = add_rule(client, owner, spots[0]).json()["spots"][0]["rules"][0]["id"]
    publish(client, owner, spots[0], at(20, day=20), at(22, day=20))  # by hand: stays
    book(db, spots[0], at(9, day=11), at(10, day=11))

    response = client.delete(f"/api/availability/rules/{rule_id}", headers=bearer(owner.user_id))
    assert response.status_code == 200
    assert response.json()["kept_bookings"] == 1
    assert response.json()["spots"][0]["rules"] == []
    assert windows(db, spots[0]) == [
        Interval(at(9, day=11), at(10, day=11)),
        Interval(at(20, day=20), at(22, day=20)),
    ]


def skip(client: TestClient, user: Profile, rule_id: str, day: str, **extra):
    return client.post(
        f"/api/availability/rules/{rule_id}/skip",
        json={"date": day, **extra},
        headers=bearer(user.user_id),
    )


def delete_rule(client: TestClient, user: Profile, rule_id: str):
    return client.delete(f"/api/availability/rules/{rule_id}", headers=bearer(user.user_id))


def test_deleting_one_of_two_touching_rules_withdraws_its_time(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    """CR-12: 08:00-17:00 and 17:00-20:00 touch every day, and stay two sources."""
    add_rule(client, owner, spots[0])
    body = add_rule(client, owner, spots[0], start_time="17:00", end_time="20:00").json()
    evening = body["spots"][0]["rules"][1]["id"]
    shown = body["spots"][0]["windows"][1]
    assert (shown["start"], shown["end"]) == ("2026-12-11T06:00:00Z", "2026-12-11T18:00:00Z")
    assert shown["rule_id"] is None  # shown as one stretch, from two rules

    assert delete_rule(client, owner, evening).json()["kept_bookings"] == 0
    found = windows(db, spots[0])
    assert Interval(at(6, day=11), at(15, day=11)) in found  # 08:00-17:00 local
    assert all(w.end <= at(15, day=w.start.day) for w in found)  # nothing after 17:00


def test_deleting_a_rule_keeps_one_off_time_on_the_same_hours(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    publish(client, owner, spots[0], at(10, day=11), at(17, day=11))  # overlaps the rule
    rule_id = add_rule(client, owner, spots[0]).json()["spots"][0]["rules"][0]["id"]
    assert windows(db, spots[0])[1] == Interval(at(6, day=11), at(17, day=11))

    delete_rule(client, owner, rule_id)
    assert windows(db, spots[0]) == [Interval(at(10, day=11), at(17, day=11))]


def test_skipping_a_date_keeps_one_off_time_and_its_bookings(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    rule_id = add_rule(client, owner, spots[0]).json()["spots"][0]["rules"][0]["id"]
    publish(client, owner, spots[0], at(10, day=11), at(12, day=11))
    book(db, spots[0], at(10, day=11), at(11, day=11))  # inside the one-off time

    assert skip(client, owner, rule_id, "2026-12-11").status_code == 200  # no reason needed
    day = [w for w in windows(db, spots[0]) if w.start.day == 11]
    assert day == [Interval(at(10, day=11), at(12, day=11))]
    assert db.scalar(sa.select(Booking.status)) == BookingStatus.CONFIRMED

    # A booking outside the one-off time still needs a reason, and is cancelled.
    book(db, spots[0], at(7, day=12), at(8, day=12))
    publish(client, owner, spots[0], at(10, day=12), at(12, day=12))
    assert skip(client, owner, rule_id, "2026-12-12").json()["code"] == "HAS_BOOKINGS"
    response = skip(client, owner, rule_id, "2026-12-12", reason="owner_needs_spot")
    assert response.json()["cancelled_bookings"] == 1
    assert [w for w in windows(db, spots[0]) if w.start.day == 12] == [
        Interval(at(10, day=12), at(12, day=12))
    ]


@pytest.mark.parametrize("by", ["withdraw", "cancel"])
def test_the_owner_taking_time_back_cuts_every_source(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot], by: str
) -> None:
    """Withdrawing, or the owner cancelling a booking, means "not free then": a rule's
    window under one-off time must not keep it bookable."""
    add_rule(client, owner, spots[0])
    publish(client, owner, spots[0], at(10, day=11), at(12, day=11))
    if by == "withdraw":
        assert withdraw(client, owner, spots[0], at(9, day=11), at(13, day=11)).status_code == 200
    else:
        book(db, spots[0], at(9, day=11), at(13, day=11))
        booking = db.scalar(sa.select(Booking.id))
        response = client.post(
            f"/api/bookings/{booking}/cancel",
            json={"reason": "owner_needs_spot"},
            headers=bearer(owner.user_id),
        )
        assert response.status_code == 200, response.json()
    assert [w for w in windows(db, spots[0]) if w.start.day == 11] == [
        Interval(at(6, day=11), at(9, day=11)),
        Interval(at(13, day=11), at(15, day=11)),
    ]


def test_one_off_time_stays_apart_per_person_on_a_shared_spot(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    neighbour: Profile,
    spots: list[Spot],
) -> None:
    """CR-11 needs to find one person's one-off time after others publish next to it."""
    assign(spots[0], neighbour.user_id, LONG_AGO)
    db.commit()
    publish(client, owner, spots[0], at(10), at(12))
    publish(client, neighbour, spots[0], at(12), at(14))
    publish(client, owner, spots[0], at(11), at(13))
    found = [(Interval.of(w.period), w.created_by) for w in rows(db, spots[0])]
    assert found == [
        (Interval(at(10), at(13)), str(owner.user_id)),
        (Interval(at(12), at(14)), str(neighbour.user_id)),
    ]
    shown = client.get("/api/availability", headers=bearer(owner.user_id)).json()
    assert [(w["start"], w["end"]) for w in shown["spots"][0]["windows"]] == [
        ("2026-12-10T10:00:00Z", "2026-12-10T14:00:00Z")
    ]


def test_another_users_rule_is_not_theirs(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    neighbour: Profile,
    spots: list[Spot],
) -> None:
    rule_id = add_rule(client, owner, spots[0]).json()["spots"][0]["rules"][0]["id"]
    url = f"/api/availability/rules/{rule_id}"
    response = client.delete(url, headers=bearer(neighbour.user_id))
    assert response.json()["code"] == "NOT_YOUR_SPOT"
    missing = "00000000-0000-0000-0000-000000000000"
    response = client.delete(f"/api/availability/rules/{missing}", headers=bearer(owner.user_id))
    assert (response.status_code, response.json()["code"]) == (404, "RULE_NOT_FOUND")
    assert len(windows(db, spots[0])) == 15


def test_my_availability_lists_only_my_spots(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    neighbour: Profile,
    spots: list[Spot],
) -> None:
    assign(spots[1], neighbour.user_id, LONG_AGO)
    db.commit()
    publish(client, owner, spots[0], at(8), at(10))
    publish(client, neighbour, spots[1], at(8), at(10))
    clock.now = at(12)  # the 8-10 window has passed
    publish(client, owner, spots[0], at(14), at(16))

    body = client.get("/api/availability", headers=bearer(owner.user_id)).json()
    assert [s["number"] for s in body["spots"]] == ["7"]
    assert [(w["start"], w["end"]) for w in body["spots"][0]["windows"]] == [
        ("2026-12-10T14:00:00Z", "2026-12-10T16:00:00Z")
    ]


# --- the tick ------------------------------------------------------------------------


def test_tick_needs_the_secret(client: TestClient, clock: Clock) -> None:
    assert client.post("/api/internal/tick").status_code == 401
    assert client.post("/api/internal/tick", headers={"X-Internal-Secret": "x"}).status_code == 401
    assert client.post("/api/internal/tick", headers=SECRET).status_code == 200


def test_tick_expands_one_day_at_a_time_and_is_idempotent(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    add_rule(client, owner, spots[0])
    assert client.post("/api/internal/tick", headers=SECRET).json()["rules_expanded"] == 0
    clock.now = at(6, day=12)
    assert client.post("/api/internal/tick", headers=SECRET).json()["rules_expanded"] == 1
    assert client.post("/api/internal/tick", headers=SECRET).json()["rules_expanded"] == 0
    found = windows(db, spots[0])
    # Day 11 to day 26. The daily job deleted day 10's window: it ended over a day ago (DR-2).
    assert len(found) == 16
    assert found[0] == Interval(at(6, day=11), at(15, day=11))
    assert found[-1] == Interval(at(6, day=26), at(15, day=26))


def test_tick_keeps_time_the_owner_withdrew(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    add_rule(client, owner, spots[0])
    withdraw(client, owner, spots[0], at(6, day=15), at(15, day=15))
    clock.now = at(6, day=11)
    client.post("/api/internal/tick", headers=SECRET)
    assert Interval(at(6, day=15), at(15, day=15)) not in windows(db, spots[0])


def test_tick_skips_inactive_spots(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    add_rule(client, owner, spots[0])
    spots[0].is_active = False
    db.commit()
    clock.now = at(6, day=12)
    assert client.post("/api/internal/tick", headers=SECRET).json()["rules_expanded"] == 0


@pytest.mark.parametrize(
    ("now", "day", "expected"),
    [
        # Spring 2027: summer time starts on Friday 26 March, at 02:00 local.
        (at(10, day=20, month=3, year=2027), 25, (6, 15)),
        (at(10, day=20, month=3, year=2027), 26, (5, 14)),
        # Autumn 2027: winter time is back on Sunday 31 October, at 02:00 local.
        (at(10, day=25, month=10, year=2027), 30, (5, 14)),
        (at(10, day=25, month=10, year=2027), 31, (6, 15)),
    ],
)
def test_rule_hours_stay_local_across_clock_changes(
    client: TestClient,
    clock: Clock,
    db: Session,
    owner: Profile,
    spots: list[Spot],
    now: datetime,
    day: int,
    expected: tuple[int, int],
) -> None:
    clock.now = now
    assert add_rule(client, owner, spots[0]).status_code == 200
    month, year = now.month, now.year
    window = Interval(
        at(expected[0], day=day, month=month, year=year),
        at(expected[1], day=day, month=month, year=year),
    )
    assert window in windows(db, spots[0])


def test_overnight_rule_across_the_spring_change(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    clock.now = at(10, day=20, month=3, year=2027)
    add_rule(client, owner, spots[0], weekdays=[4], start_time="22:00", end_time="06:00")
    # Thursday 25 March 22:00 (UTC+2) to Friday 06:00 (UTC+3): seven hours.
    assert windows(db, spots[0])[0] == Interval(
        at(20, day=25, month=3, year=2027), at(3, day=26, month=3, year=2027)
    )


def test_day_boundary_follows_israel_not_utc(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    # 23:30 UTC on 10 December is already Friday 11 December in Israel.
    clock.now = at(23.5)
    add_rule(client, owner, spots[0], weekdays=[5])
    assert windows(db, spots[0])[0] == Interval(at(6, day=11), at(15, day=11))


def test_whole_day_rule_is_one_window(
    client: TestClient, clock: Clock, db: Session, owner: Profile, spots: list[Spot]
) -> None:
    clock.now = DAY + timedelta(hours=-2)  # midnight local, 10 December
    add_rule(client, owner, spots[0], start_time="00:00", end_time="00:00")
    found = windows(db, spots[0])
    # Every day touches the next, so they merge into one long window.
    assert found == [Interval(at(-2), at(-2, day=25))]
