# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Bookings: book, cancel, vacate ("פיניתי"), extend, and the two lists (design 7.6, 8.2,
8.3, 9.2, 14.2).

The clock starts on Thursday 10 December 2026 at 06:00 UTC, which is 08:00 in Israel.
Spot 7 belongs to owner7, spot 12 to owner12, and spot 15 to the booker.
"""

import contextlib
import dataclasses
import hashlib
import threading
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AuditLog, Availability, Booking, Building, Profile, Spot
from app.models.enums import BookingStatus, MemberRole, MemberStatus
from app.services import bookings as service
from app.services.spots import assign
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, Clock, make_member, make_profile

pytestmark = pytest.mark.db

SECRET = {"X-Internal-Secret": "test-internal-route-secret-0123456789abcdef"}


def at(hour: float, day: int = 10) -> datetime:
    return datetime(2026, 12, day, tzinfo=UTC) + timedelta(hours=hour)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    names = {"owner7": "נועה לוי", "owner12": "אבי מזרחי", "booker": "דנה כהן"}
    people = {}
    for (key, name), spot in zip(names.items(), spots, strict=True):
        profile = make_profile(db, f"{key}@example.org", name=name)
        make_member(db, building, profile)
        assign(spot, profile.user_id, LONG_AGO)
        people[key] = profile
    neighbour = make_profile(db, "neighbour@example.org", name="רון שלום")
    make_member(db, building, neighbour)
    people["neighbour"] = neighbour
    db.commit()
    return people


def free(db: Session, spot: Spot, start: datetime, end: datetime) -> None:
    db.add(
        Availability(
            building_id=spot.building_id,
            spot_id=spot.id,
            period=Interval(start, end).as_range(),
            created_by="test",
        )
    )
    db.commit()


def taken(db: Session, spot: Spot, start: datetime, end: datetime, user: Profile | None = None):
    """Someone else's booking, straight into the table."""
    booking = Booking(
        building_id=spot.building_id,
        spot_id=spot.id,
        user_id=user.user_id if user else None,
        period=Interval(start, end).as_range(),
        status=BookingStatus.CONFIRMED,
    )
    db.add(booking)
    db.commit()
    return booking


def windows(db: Session, spot: Spot) -> list[Interval]:
    db.expire_all()
    rows = db.scalars(
        sa.select(Availability.period)
        .where(Availability.spot_id == spot.id)
        .order_by(sa.func.lower(Availability.period))
    )
    return [Interval.of(p) for p in rows]


def stored(db: Session, booking_id: str) -> Booking:
    db.expire_all()
    return db.get_one(Booking, booking_id)


def book(
    client: TestClient,
    user: Profile,
    start: datetime,
    end: datetime,
    *chosen: Spot,
    quantity: int | None = None,
    headers: dict[str, str] | None = None,
):
    body = {
        "start": iso(start),
        "end": iso(end),
        "quantity": quantity or max(len(chosen), 1),
        "spot_ids": [str(spot.id) for spot in chosen],
    }
    return client.post("/api/bookings", json=body, headers=bearer(user.user_id) | (headers or {}))


def booked_id(response) -> str:
    assert response.status_code == 200, response.text
    return response.json()["bookings"][0]["id"]


def act(client: TestClient, user: Profile, booking_id: str, action: str, **body):
    return client.post(
        f"/api/bookings/{booking_id}/{action}", json=body, headers=bearer(user.user_id, aal="aal2")
    )


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


# --- booking -------------------------------------------------------------------------


def test_book_one_spot(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(12))

    response = book(client, people["booker"], at(9) + timedelta(minutes=5), at(9.9), spots[0])

    assert response.status_code == 200
    body = response.json()
    assert (body["requested"], body["start"], body["end"]) == (1, iso(at(9)), iso(at(10)))
    [booking] = body["bookings"]
    assert booking["number"] == "7"
    assert booking["status"] == "confirmed"
    assert booking["owners"] == [{"first_name": "נועה", "phone": "+972541234567"}]
    assert booking["extend_until"] == iso(at(12))
    row = stored(db, booking["id"])
    assert row.user_id == people["booker"].user_id
    assert Interval.of(row.period) == Interval(at(9), at(10))


def test_a_booking_that_starts_now_is_active(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    clock.now = at(8) + timedelta(minutes=7)
    free(db, spots[0], at(8), at(12))

    response = book(client, people["booker"], at(7), at(9), spots[0])

    [booking] = response.json()["bookings"]
    assert (booking["start"], booking["status"]) == (iso(at(8)), "active")


def test_several_spots_fall_back_and_may_be_partial(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    """Design 8.2: a taken choice is replaced by another free spot; fewer is a success."""
    for spot in spots:
        free(db, spot, at(8), at(12))
    taken(db, spots[0], at(9), at(10), people["neighbour"])

    response = book(client, people["booker"], at(9), at(11), spots[0], quantity=3)

    assert response.status_code == 200
    body = response.json()
    assert body["requested"] == 3
    assert [b["number"] for b in body["bookings"]] == ["12"]  # 15 is the booker's own


def test_chosen_spots_come_first(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))

    response = book(client, people["neighbour"], at(9), at(10), spots[1], quantity=2)

    assert [b["number"] for b in response.json()["bookings"]] == ["12", "7"]


def test_no_spot_is_booked(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    booker = people["booker"]
    assert error(book(client, booker, at(9), at(10), spots[0])) == (422, "OUTSIDE_AVAILABILITY")
    assert error(book(client, booker, at(9), at(10))) == (409, "SPOT_TAKEN")

    free(db, spots[0], at(8), at(12))
    taken(db, spots[0], at(9), at(10))
    assert error(book(client, booker, at(9), at(10), spots[0])) == (409, "SPOT_TAKEN")
    # Only part of the time is published.
    assert error(book(client, booker, at(11), at(13), spots[0])) == (
        422,
        "OUTSIDE_AVAILABILITY",
    )
    assert db.scalar(sa.select(sa.func.count()).select_from(Booking)) == 1


def test_own_or_inactive_spot_is_not_booked(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[2], at(8), at(12))
    response = book(client, people["booker"], at(9), at(10), spots[2])
    assert error(response) == (422, "OUTSIDE_AVAILABILITY")

    free(db, spots[0], at(8), at(12))
    spots[0].is_active = False
    db.commit()
    response = book(client, people["booker"], at(9), at(10), spots[0])
    assert error(response) == (422, "OUTSIDE_AVAILABILITY")
    assert db.scalar(sa.select(sa.func.count()).select_from(Booking)) == 0


def test_booking_limits(
    client: TestClient,
    clock: Clock,
    db: Session,
    building: Building,
    people: dict,
    spots: list[Spot],
) -> None:
    building.settings = {"max_future_bookings": 2, "max_booking_minutes": 180}
    db.commit()
    free(db, spots[0], at(0), at(24, day=30))
    free(db, spots[1], at(0), at(24, day=30))
    booker = people["booker"]

    assert error(book(client, booker, at(9), at(12) + timedelta(minutes=10))) == (
        422,
        "BOOKING_TOO_LONG",
    )
    assert error(book(client, booker, at(9, day=24), at(10, day=24))) == (422, "TOO_FAR_AHEAD")
    assert error(book(client, booker, at(4), at(5))) == (422, "IN_THE_PAST")

    first = book(client, booker, at(9), at(10))
    assert first.status_code == 200 and first.json()["limited"] is False
    # One more is allowed: two asked for, one booked (design 7.6 item 3, CR-16).
    capped = book(client, booker, at(11), at(12), quantity=2).json()
    assert (len(capped["bookings"]), capped["requested"], capped["limited"]) == (1, 2, True)
    assert error(book(client, booker, at(13), at(14))) == (429, "LIMIT_REACHED")

    clock.now = at(10)  # the first booking is over; it no longer counts
    assert book(client, booker, at(13), at(14)).status_code == 200


def test_booking_request_validation(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
) -> None:
    free(db, spots[0], at(8), at(12))
    booker = people["booker"]
    headers = bearer(booker.user_id)

    def post(**body):
        body = {"start": iso(at(9)), "end": iso(at(10))} | body
        return client.post("/api/bookings", json=body, headers=headers)

    spot = str(spots[0].id)
    assert error(post(quantity=0)) == (422, "VALIDATION_ERROR")
    assert error(post(quantity=21)) == (422, "VALIDATION_ERROR")
    assert error(post(spot_ids=[spot, str(spots[1].id)])) == (422, "VALIDATION_ERROR")
    assert error(post(quantity=2, spot_ids=[spot, spot])) == (422, "VALIDATION_ERROR")
    assert error(post(spot_ids=["00000000-0000-0000-0000-000000000000"])) == (
        404,
        "SPOT_NOT_FOUND",
    )


def test_a_spot_of_another_building_is_not_found(
    client: TestClient, clock: Clock, db: Session, people: dict
) -> None:
    other = Building(name="Other", join_code="OTHER123")
    db.add(other)
    db.flush()
    spot = Spot(building_id=other.id, number="1")
    db.add(spot)
    db.commit()
    free(db, spot, at(8), at(12))

    assert error(book(client, people["booker"], at(9), at(10), spot)) == (404, "SPOT_NOT_FOUND")


def test_only_active_members_book(
    client: TestClient, clock: Clock, db: Session, building: Building, spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(12))
    pending = make_profile(db, "pending@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)

    assert book(client, pending, at(9), at(10), spots[0]).status_code == 403


# --- two layers against double booking ------------------------------------------------


def test_a_spot_the_constraint_rejects_is_skipped(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the read under the lock ever misses a booking, the savepoint still saves the rest."""
    real = service.occupancy

    def blind(*args, **kwargs):
        return dataclasses.replace(real(*args, **kwargs), booked=defaultdict(list))

    monkeypatch.setattr(service, "occupancy", blind)
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))
    taken(db, spots[0], at(9), at(10), people["neighbour"])

    response = book(client, people["booker"], at(9), at(10), spots[0], spots[1])

    assert response.status_code == 200
    assert [b["number"] for b in response.json()["bookings"]] == ["12"]
    assert error(book(client, people["booker"], at(9), at(10), spots[0])) == (409, "SPOT_TAKEN")


def _race(app: FastAPI, bookers: list[Profile], body: dict, extra: dict | None = None) -> list:
    barrier = threading.Barrier(len(bookers))
    results: list = []
    lock = threading.Lock()

    def attempt(user: Profile) -> None:
        client = TestClient(app)
        headers = bearer(user.user_id) | (extra or {})
        barrier.wait()
        try:
            response = client.post("/api/bookings", json=body, headers=headers)
            outcome = (response.status_code, response.json())
        except Exception as error:  # surfaced through the results
            outcome = (0, repr(error))
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=attempt, args=(user,)) for user in bookers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results


def _bookers(db: Session, building: Building, count: int) -> list[Profile]:
    bookers = []
    for n in range(count):
        profile = make_profile(db, f"racer{n}@example.org")
        make_member(db, building, profile)
        bookers.append(profile)
    return bookers


def test_concurrent_bookings_of_one_spot_let_exactly_one_win(
    app: FastAPI, clock: Clock, db: Session, building: Building, spots: list[Spot]
) -> None:
    """Design 14.2: of concurrent bookings for the same spot, only one succeeds."""
    free(db, spots[0], at(8), at(12))
    body = {"start": iso(at(9)), "end": iso(at(10)), "spot_ids": [str(spots[0].id)]}

    results = _race(app, _bookers(db, building, 6), body)

    assert Counter(status for status, _ in results) == {200: 1, 409: 5}, results
    assert {b["code"] for status, b in results if status == 409} == {"SPOT_TAKEN"}
    rows = db.scalars(sa.select(Booking).where(Booking.spot_id == spots[0].id)).all()
    assert len(rows) == 1


def test_concurrent_bookings_fall_back_to_the_next_free_spot(
    app: FastAPI, clock: Clock, db: Session, building: Building, spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))
    body = {"start": iso(at(9)), "end": iso(at(10)), "spot_ids": [str(spots[0].id)]}

    results = _race(app, _bookers(db, building, 4), body)

    assert Counter(status for status, _ in results) == {200: 2, 409: 2}, results
    numbers = sorted(b["bookings"][0]["number"] for status, b in results if status == 200)
    assert numbers == ["12", "7"]


def test_one_person_cannot_pass_the_limit_with_parallel_requests(
    app: FastAPI,
    clock: Clock,
    db: Session,
    building: Building,
    people: dict,
    spots: list[Spot],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two requests of one person: without a lock, both would count zero and both book."""
    real_count = service.open_booking_count
    both_counted = threading.Barrier(2)

    def slow_count(*args, **kwargs):
        count = real_count(*args, **kwargs)
        # Unlocked, both get here before either books. Locked, the second counts only
        # after the first has committed, so the first's wait times out.
        with contextlib.suppress(threading.BrokenBarrierError):
            both_counted.wait(timeout=2)
        return count

    monkeypatch.setattr(service, "open_booking_count", slow_count)
    building.settings = {"max_future_bookings": 1}
    db.commit()
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))
    body = {"start": iso(at(9)), "end": iso(at(10))}

    results = _race(app, [people["neighbour"]] * 2, body)

    assert sorted(status for status, _ in results) == [200, 429], results


# --- a repeat whose answer was lost (web CR-4) ---------------------------------------


def test_a_repeat_with_the_same_key_answers_the_first_booking(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    """Without the key, the repeat finds spot 7 taken and books spot 12 too."""
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))
    key = uuid.uuid4()
    headers = {"Idempotency-Key": str(key)}

    first = book(client, people["neighbour"], at(9), at(10), spots[0], headers=headers)
    again = book(client, people["neighbour"], at(9), at(10), spots[0], headers=headers)

    assert first.status_code == again.status_code == 200, again.text
    assert again.json() == first.json()
    mine = db.scalars(sa.select(Booking).where(Booking.user_id == people["neighbour"].user_id))
    [row] = mine.all()
    # Only a hash is kept, and it is the caller's: another person's same key is new.
    assert row.client_key == hashlib.sha256(people["neighbour"].user_id.bytes + key.bytes).digest()
    other = book(client, people["owner7"], at(9), at(10), spots[1], headers=headers)
    assert [b["number"] for b in other.json()["bookings"]] == ["12"]


def test_parallel_repeats_with_the_same_key_book_once(
    app: FastAPI, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))
    body = {"start": iso(at(9)), "end": iso(at(10)), "spot_ids": [str(spots[0].id)]}
    headers = {"Idempotency-Key": str(uuid.uuid4())}

    results = _race(app, [people["neighbour"]] * 2, body, headers)

    assert [status for status, _ in results] == [200, 200], results
    assert len({answer["bookings"][0]["id"] for _, answer in results}) == 1
    rows = db.scalars(sa.select(Booking).where(Booking.user_id == people["neighbour"].user_id))
    assert len(rows.all()) == 1


def test_the_key_must_be_a_uuid(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(8), at(12))
    response = book(
        client, people["neighbour"], at(9), at(10), spots[0], headers={"Idempotency-Key": "x"}
    )
    assert error(response) == (422, "VALIDATION_ERROR")


# --- cancel --------------------------------------------------------------------------


@pytest.fixture
def booking(client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]):
    """The booker holds spot 7 from 09:00 to 10:00; spot 7 is published 08:00-12:00."""
    free(db, spots[0], at(8), at(12))
    return booked_id(book(client, people["booker"], at(9), at(10), spots[0]))


def test_the_booker_cancels_before_the_start(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    response = act(client, people["booker"], booking, "cancel")

    assert response.status_code == 200
    assert (response.json()["status"], response.json()["cancel_reason"]) == (
        "cancelled",
        "booker",
    )
    assert windows(db, spots[0]) == [Interval(at(8), at(12))]  # the owner's time is kept
    assert book(client, people["neighbour"], at(9), at(10), spots[0]).status_code == 200
    assert error(act(client, people["booker"], booking, "cancel")) == (409, "BOOKING_CLOSED")


def test_a_started_booking_is_not_cancelled(
    client: TestClient, clock: Clock, people: dict, booking: str
) -> None:
    clock.now = at(9)
    assert error(act(client, people["booker"], booking, "cancel")) == (409, "BOOKING_STARTED")
    owner = people["owner7"]
    assert error(act(client, owner, booking, "cancel", reason="other")) == (
        409,
        "BOOKING_STARTED",
    )


def test_the_booker_undoes_a_booking_that_has_started_within_30_seconds(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    """The undo toast after booking (design 11.1.6, open issue 19)."""
    clock.now = at(9)
    free(db, spots[0], at(8), at(12))
    booking = booked_id(book(client, people["booker"], at(9), at(10), spots[0]))
    assert stored(db, booking).status == BookingStatus.ACTIVE
    # The owner gets no such grace.
    owner = act(client, people["owner7"], booking, "cancel", reason="other")
    assert error(owner) == (409, "BOOKING_STARTED")

    clock.now = at(9) + timedelta(seconds=30)
    response = act(client, people["booker"], booking, "cancel")
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["cancel_reason"]) == (
        "cancelled",
        "booker",
    )
    assert windows(db, spots[0]) == [Interval(at(8), at(12))]
    assert book(client, people["neighbour"], at(9), at(10), spots[0]).status_code == 200


def test_after_30_seconds_a_started_booking_is_not_undone(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    clock.now = at(9)
    free(db, spots[0], at(8), at(12))
    booking = booked_id(book(client, people["booker"], at(9), at(10), spots[0]))
    clock.now = at(9) + timedelta(seconds=31)
    assert error(act(client, people["booker"], booking, "cancel")) == (409, "BOOKING_STARTED")
    assert stored(db, booking).status == BookingStatus.ACTIVE


def test_the_owner_cancels_with_a_reason_and_takes_the_time_back(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    owner = people["owner7"]
    assert error(act(client, owner, booking, "cancel")) == (422, "REASON_REQUIRED")
    assert error(act(client, owner, booking, "cancel", reason="booker")) == (
        422,
        "VALIDATION_ERROR",
    )

    response = act(client, owner, booking, "cancel", reason="owner_needs_spot")

    assert response.status_code == 200
    assert stored(db, booking).cancel_reason == "owner_needs_spot"
    assert windows(db, spots[0]) == [Interval(at(8), at(9)), Interval(at(10), at(12))]
    entry = db.scalar(sa.select(AuditLog).where(AuditLog.action == "booking.cancel"))
    assert entry.actor_id == owner.user_id
    assert entry.change == {"by": "owner", "reason": "owner_needs_spot"}


def test_others_do_not_see_the_booking(
    client: TestClient, clock: Clock, people: dict, booking: str
) -> None:
    for user in (people["neighbour"], people["owner12"]):
        for action in ("cancel", "vacate", "extend"):
            body = {"end": iso(at(11))} if action == "extend" else {}
            assert error(act(client, user, booking, action, **body)) == (
                404,
                "BOOKING_NOT_FOUND",
            )


def test_the_admin_finds_one_spots_bookings_on_one_day_with_no_names(
    client: TestClient,
    clock: Clock,
    db: Session,
    building: Building,
    spots: list[Spot],
    people: dict,
) -> None:
    """Open issue 22: one spot, one Israel day, open bookings only, and each look audited."""
    admin = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    booker = people["booker"]
    morning = taken(db, spots[0], at(8), at(10), booker)
    # 23:00-01:00 in Israel: on the 10th and on the 11th.
    night = taken(db, spots[0], at(21), at(23), booker)
    night.for_guest = True
    taken(db, spots[0], at(23), at(24), booker)  # the 11th, 01:00 in Israel
    taken(db, spots[1], at(12), at(13), booker)  # another spot
    gone = taken(db, spots[0], at(12), at(13), booker)
    gone.status = BookingStatus.CANCELLED
    db.commit()

    def look(spot: object, day: str, aal: str = "aal2"):
        return client.get(
            "/api/admin/bookings",
            params={"spot": str(spot), "date": day},
            headers=bearer(admin.user_id, aal=aal),
        )

    assert error(look(spots[0].id, "2026-12-10", aal="aal1")) == (403, "MFA_REQUIRED")
    resident = client.get(
        "/api/admin/bookings",
        params={"spot": str(spots[0].id), "date": "2026-12-10"},
        headers=bearer(booker.user_id, aal="aal2"),
    )
    assert error(resident) == (403, "FORBIDDEN")
    assert error(look(uuid.uuid4(), "2026-12-10")) == (404, "SPOT_NOT_FOUND")
    assert look(spots[0].id, "10.12.2026").status_code == 422

    response = look(spots[0].id, "2026-12-10")
    assert response.status_code == 200
    found = response.json()["bookings"]
    assert [b["id"] for b in found] == [str(morning.id), str(night.id)]
    assert found[1] == {
        "id": str(night.id),
        "start": "2026-12-10T21:00:00Z",
        "end": "2026-12-10T23:00:00Z",
        "status": "confirmed",
        "for_guest": True,
    }
    assert str(booker.user_id) not in response.text
    assert "דנה" not in response.text
    assert len(look(spots[0].id, "2026-12-11").json()["bookings"]) == 2

    db.expire_all()
    looks = db.scalars(
        sa.select(AuditLog).where(AuditLog.action == "booking.list").order_by(AuditLog.id)
    ).all()
    assert [(e.entity, e.entity_id, e.change) for e in looks] == [
        ("spot", str(spots[0].id), {"number": "7", "date": "2026-12-10"}),
        ("spot", str(spots[0].id), {"number": "7", "date": "2026-12-11"}),
    ]
    log = client.get("/api/admin/audit", headers=bearer(admin.user_id, aal="aal2")).json()
    assert log["items"][0]["details"] == {"number": "7", "date": "2026-12-11"}


def test_the_admin_cancels_with_two_factor_and_a_reason(
    client: TestClient,
    clock: Clock,
    db: Session,
    building: Building,
    spots: list[Spot],
    booking: str,
) -> None:
    admin = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    url = f"/api/admin/bookings/{booking}/cancel"
    body = {"reason": "maintenance"}

    assert error(client.post(url, json=body, headers=bearer(admin.user_id))) == (
        403,
        "MFA_REQUIRED",
    )
    as_admin = bearer(admin.user_id, aal="aal2")
    assert client.post(url, json={}, headers=as_admin).status_code == 422
    response = client.post(url, json=body, headers=as_admin)

    assert response.status_code == 200
    assert response.json()["cancel_reason"] == "maintenance"
    assert windows(db, spots[0]) == [Interval(at(8), at(12))]
    entry = db.scalar(sa.select(AuditLog).where(AuditLog.action == "booking.cancel"))
    assert entry.change == {"by": "admin", "reason": "maintenance"}
    # A resident's own cancel route gives an admin no extra power.
    assert error(act(client, admin, booking, "cancel", reason="other")) == (
        404,
        "BOOKING_NOT_FOUND",
    )


def test_withdrawing_booked_time_needs_a_reason_and_cancels_the_booking(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    owner = people["owner7"]
    params = {"spot_id": str(spots[0].id), "start": iso(at(8)), "end": iso(at(12))}

    def withdraw(**extra):
        return client.delete(
            "/api/availability", params=params | extra, headers=bearer(owner.user_id)
        )

    assert error(withdraw()) == (409, "HAS_BOOKINGS")
    response = withdraw(reason="owner_needs_spot")

    assert response.status_code == 200
    assert response.json()["cancelled_bookings"] == 1
    assert stored(db, booking).status == BookingStatus.CANCELLED
    assert windows(db, spots[0]) == []


def test_withdrawing_a_started_booking_is_refused(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    clock.now = at(9.5)
    params = {
        "spot_id": str(spots[0].id),
        "start": iso(at(8)),
        "end": iso(at(12)),
        "reason": "other",
    }
    response = client.delete(
        "/api/availability", params=params, headers=bearer(people["owner7"].user_id)
    )
    assert error(response) == (409, "BOOKING_STARTED")
    assert stored(db, booking).status == BookingStatus.CONFIRMED


def test_skipping_a_booked_date_needs_a_reason_and_cancels_the_booking(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    owner = bearer(people["owner7"].user_id)
    body = {"spot_id": str(spots[0].id), "weekdays": [1, 2, 3, 4, 5, 6, 7]}
    body |= {"start_time": "08:00", "end_time": "17:00"}
    response = client.post("/api/availability/rules", json=body, headers=owner)
    rule_id = response.json()["spots"][0]["rules"][0]["id"]
    # 08:00 in Israel is 06:00 UTC.
    booking = booked_id(book(client, people["booker"], at(7, day=12), at(8, day=12), spots[0]))
    url = f"/api/availability/rules/{rule_id}/skip"

    assert error(client.post(url, json={"date": "2026-12-12"}, headers=owner)) == (
        409,
        "HAS_BOOKINGS",
    )
    response = client.post(url, json={"date": "2026-12-12", "reason": "other"}, headers=owner)

    assert response.status_code == 200
    assert response.json()["cancelled_bookings"] == 1
    assert stored(db, booking).cancel_reason == "other"
    assert Interval(at(6, day=12), at(15, day=12)) not in windows(db, spots[0])


# --- vacate --------------------------------------------------------------------------


def test_vacate_frees_the_spot_at_once(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    booker = people["booker"]
    assert error(act(client, booker, booking, "vacate")) == (409, "NOT_STARTED")

    clock.now = at(9) + timedelta(minutes=17)
    response = act(client, booker, booking, "vacate")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["end"]) == ("completed", iso(at(9) + timedelta(minutes=20)))
    assert body["owners"] == []  # the phone goes away with the booking
    row = stored(db, booking)
    assert row.vacated_at == clock.now
    assert windows(db, spots[0]) == [Interval(at(8), at(12))]
    later = book(client, people["neighbour"], at(9) + timedelta(minutes=20), at(10), spots[0])
    assert later.status_code == 200
    assert error(act(client, booker, booking, "vacate")) == (409, "BOOKING_CLOSED")


def test_only_the_booker_vacates_or_extends(
    client: TestClient, clock: Clock, people: dict, booking: str
) -> None:
    clock.now = at(9.5)
    owner = people["owner7"]
    assert error(act(client, owner, booking, "vacate")) == (403, "NOT_YOUR_BOOKING")
    assert error(act(client, owner, booking, "extend", end=iso(at(11)))) == (
        403,
        "NOT_YOUR_BOOKING",
    )


def test_vacate_at_the_start_keeps_one_slot(
    client: TestClient, clock: Clock, people: dict, booking: str
) -> None:
    clock.now = at(9)
    response = act(client, people["booker"], booking, "vacate")
    assert response.json()["end"] == iso(at(9) + timedelta(minutes=10))


# --- extend --------------------------------------------------------------------------


def test_extend_into_free_time(
    client: TestClient, clock: Clock, db: Session, people: dict, booking: str
) -> None:
    booker = people["booker"]
    response = act(client, booker, booking, "extend", end=iso(at(10.75) + timedelta(minutes=7)))

    assert response.status_code == 200
    assert (response.json()["end"], response.json()["extend_until"]) == (
        iso(at(11)),
        iso(at(12)),
    )
    assert Interval.of(stored(db, booking).period) == Interval(at(9), at(11))


def test_extend_is_refused(
    client: TestClient,
    clock: Clock,
    db: Session,
    building: Building,
    people: dict,
    spots: list[Spot],
    booking: str,
) -> None:
    booker = people["booker"]

    def extend(end: datetime):
        return error(act(client, booker, booking, "extend", end=iso(end)))

    assert extend(at(10)) == (422, "INVALID_RANGE")
    assert extend(at(13)) == (422, "OUTSIDE_AVAILABILITY")  # published until 12:00
    taken(db, spots[0], at(11), at(12), people["neighbour"])
    assert extend(at(11.5)) == (409, "SPOT_TAKEN")
    assert act(client, booker, booking, "extend", end=iso(at(11))).status_code == 200

    spots[0].is_active = False
    db.commit()
    assert extend(at(11.5)) == (409, "SPOT_INACTIVE")

    building.settings = {"max_booking_minutes": 120}  # the booking is 09:00-11:00 now
    db.commit()
    assert extend(at(11) + timedelta(minutes=10)) == (422, "BOOKING_TOO_LONG")


def test_extend_until_is_none_when_the_next_slot_is_taken(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    taken(db, spots[0], at(10), at(11), people["neighbour"])
    mine = client.get("/api/bookings", headers=bearer(people["booker"].user_id)).json()
    assert mine["bookings"][0]["extend_until"] is None


def test_an_extension_racing_a_booking_lets_one_win(
    app: FastAPI, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    barrier = threading.Barrier(2)
    results: dict[str, int] = {}

    def extend() -> None:
        client = TestClient(app)
        barrier.wait()
        response = act(client, people["booker"], booking, "extend", end=iso(at(11)))
        results["extend"] = response.status_code

    def other() -> None:
        client = TestClient(app)
        barrier.wait()
        response = book(client, people["neighbour"], at(10), at(11), spots[0])
        results["book"] = response.status_code

    threads = [threading.Thread(target=extend), threading.Thread(target=other)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert sorted(results.values()) == [200, 409], results


# --- the lists -----------------------------------------------------------------------


def test_the_booker_sees_the_owner_phone_only_while_open(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    headers = bearer(people["booker"].user_id)
    [item] = client.get("/api/bookings", headers=headers).json()["bookings"]
    assert item["owners"] == [{"first_name": "נועה", "phone": "+972541234567"}]

    act(client, people["booker"], booking, "cancel")
    [item] = client.get("/api/bookings", headers=headers).json()["bookings"]
    assert (item["status"], item["owners"], item["extend_until"]) == ("cancelled", [], None)


def test_the_owner_sees_the_booker_first_name_and_phone_while_open(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot], booking: str
) -> None:
    owner = bearer(people["owner7"].user_id)
    [item] = client.get("/api/spots/bookings", headers=owner).json()["bookings"]
    assert item["booker"] == {"first_name": "דנה", "phone": "+972541234567"}
    assert "full_name" not in str(item) and "כהן" not in str(item)

    act(client, people["booker"], booking, "cancel")
    [item] = client.get("/api/spots/bookings", headers=owner).json()["bookings"]
    assert item["booker"] == {"first_name": "דנה", "phone": None}


def test_lists_show_nothing_of_other_people(
    client: TestClient, clock: Clock, people: dict, booking: str
) -> None:
    for user in (people["neighbour"], people["owner12"]):
        headers = bearer(user.user_id)
        assert client.get("/api/bookings", headers=headers).json() == {"bookings": []}
        assert client.get("/api/spots/bookings", headers=headers).json() == {"bookings": []}


def test_lists_keep_30_days_of_history(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    month = timedelta(days=30)
    old = taken(db, spots[0], at(9, day=9) - month, at(10, day=9) - month, people["booker"])
    recent = taken(db, spots[0], at(9, day=9), at(10, day=9), people["booker"])
    for row in (old, recent):
        row.status = BookingStatus.COMPLETED
    db.commit()

    mine = client.get("/api/bookings", headers=bearer(people["booker"].user_id)).json()
    assert [b["id"] for b in mine["bookings"]] == [str(recent.id)]
    theirs = client.get("/api/spots/bookings", headers=bearer(people["owner7"].user_id)).json()
    assert [b["id"] for b in theirs["bookings"]] == [str(recent.id)]


def test_a_new_holder_sees_only_bookings_since_they_got_the_spot(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    """CR-23: the bookers of the spot's previous holder stay hidden from the next one."""
    before = taken(db, spots[0], at(9, day=9), at(10, day=9), people["booker"])
    running = taken(db, spots[0], at(7), at(9), people["neighbour"])
    owner = people["owner7"].user_id
    spots[0].assigned_residents = [{"user": str(owner), "since": at(6).isoformat()}]
    db.commit()

    theirs = client.get("/api/spots/bookings", headers=bearer(owner)).json()["bookings"]
    assert [b["id"] for b in theirs] == [str(running.id)]
    assert str(before.id) not in str(theirs)


# --- the tick ------------------------------------------------------------------------


def test_the_tick_starts_due_bookings(
    client: TestClient, clock: Clock, db: Session, booking: str
) -> None:
    assert client.post("/api/internal/tick", headers=SECRET).json()["bookings_started"] == 0
    clock.now = at(9)
    assert client.post("/api/internal/tick", headers=SECRET).json()["bookings_started"] == 1
    assert stored(db, booking).status == BookingStatus.ACTIVE
    assert client.post("/api/internal/tick", headers=SECRET).json()["bookings_started"] == 0
