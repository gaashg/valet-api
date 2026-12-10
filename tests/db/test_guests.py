# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Guest links (module 9, design 7.10, 8.6, 14.2).

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7 and spot 12
to owner12; the booker books them for a guest and shares a link.
"""

import hashlib
import json
import secrets
import threading
import uuid
from collections import Counter
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.guests import optional_storage
from app.models import Booking, Building, GuestPass, ParkingMap, Profile, Spot
from app.models.enums import BookingActor, BookingStatus
from app.ratelimit import PASS_FAILURES, PASS_REQUESTS
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import Clock
from tests.db.notify_helpers import (
    at,
    book,
    center,
    free,
    iso,
    kinds,
    make_people,
    subscribe,
    tick,
)
from tests.fake_channels import FakeChannels
from tests.fake_storage import FakeStorage

pytestmark = pytest.mark.db


@pytest.fixture(autouse=True)
def fresh_limits():
    PASS_REQUESTS.reset()
    PASS_FAILURES.reset()
    yield
    PASS_REQUESTS.reset()
    PASS_FAILURES.reset()


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    return make_people(db, building, spots)


@pytest.fixture
def storage(app: FastAPI) -> FakeStorage:
    fake = FakeStorage()
    app.dependency_overrides[optional_storage] = fake.client
    return fake


def share(client: TestClient, user: Profile, *booking_ids: str) -> dict:
    response = client.post(
        "/api/guest-passes", json={"booking_ids": list(booking_ids)}, headers=bearer(user.user_id)
    )
    assert response.status_code == 200, response.text
    return response.json()


def page(client: TestClient, token: str, device: str | None = None, **extra):
    return client.post("/api/pass/view", json={"token": token, "device": device} | extra)


def view(client: TestClient, token: str, device: str | None = None, **extra) -> dict:
    response = page(client, token, device, **extra)
    assert response.status_code == 200, response.text
    return response.json()


def claim(client: TestClient, token: str, booking_id: str, device: str | None = None):
    body = {"token": token, "booking_id": booking_id, "device": device}
    return client.post("/api/pass/claim", json=body)


def vacate(client: TestClient, token: str, booking_id: str, device: str):
    body = {"token": token, "booking_id": booking_id, "device": device}
    return client.post("/api/pass/vacate", json=body)


def moment(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


def booking_row(db: Session, booking_id: str) -> Booking:
    db.expire_all()
    return db.get_one(Booking, booking_id)


@pytest.fixture
def two_for_a_guest(client: TestClient, clock: Clock, db: Session, people, spots) -> list[str]:
    """Spots 7 and 12, booked by the booker for a guest, 09:00-11:00 UTC."""
    free(db, spots[0], at(8), at(12))
    free(db, spots[1], at(8), at(12))
    return [
        book(client, people["booker"], spot, at(9), at(11), for_guest=True) for spot in spots[:2]
    ]


# --- the booker makes and stops links ---------------------------------------------------


def test_a_link_keeps_only_the_tokens_hash(
    client: TestClient, db: Session, people, two_for_a_guest: list[str]
) -> None:
    made = share(client, people["booker"], *two_for_a_guest)

    token = made["token"]
    assert len(token) == 22  # 128 random bits, base64url
    row = db.get_one(GuestPass, made["id"])
    assert row.token_hash == hashlib.sha256(token.encode()).digest()
    assert token.encode() not in row.token_hash
    assert sorted(made["booking_ids"]) == sorted(two_for_a_guest)
    assert row.expires_at == at(11) + timedelta(minutes=30)
    listed = client.get("/api/guest-passes", headers=bearer(people["booker"].user_id))
    assert token not in listed.text
    assert all(booking_row(db, b).guest_pass_id == row.id for b in two_for_a_guest)


def test_sharing_marks_the_bookings_for_a_guest(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(8), at(12))
    booking_id = book(client, people["booker"], spots[0], at(9), at(11))
    made = share(client, people["booker"], booking_id)

    assert booking_row(db, booking_id).for_guest is True
    mine = client.get("/api/bookings", headers=bearer(people["booker"].user_id)).json()
    [item] = mine["bookings"]
    assert (item["for_guest"], item["guest_pass_id"], item["guest_claimed_at"]) == (
        True,
        made["id"],
        None,
    )


def test_only_the_bookers_open_bookings_can_be_shared(
    client: TestClient, db: Session, people, spots, two_for_a_guest: list[str]
) -> None:
    owner = bearer(people["owner7"].user_id)
    response = client.post(
        "/api/guest-passes", json={"booking_ids": two_for_a_guest}, headers=owner
    )
    assert error(response) == (404, "BOOKING_NOT_FOUND")

    booker = bearer(people["booker"].user_id)
    cancelled = client.post(f"/api/bookings/{two_for_a_guest[0]}/cancel", json={}, headers=booker)
    assert cancelled.status_code == 200, cancelled.text
    response = client.post(
        "/api/guest-passes", json={"booking_ids": two_for_a_guest}, headers=booker
    )
    assert error(response) == (409, "BOOKING_CLOSED")

    response = client.post("/api/guest-passes", json={"booking_ids": []}, headers=booker)
    assert response.status_code == 422


def test_a_new_link_takes_the_bookings_from_the_old_one(
    client: TestClient, db: Session, people, two_for_a_guest: list[str]
) -> None:
    first, second = two_for_a_guest
    old = share(client, people["booker"], first, second)["token"]
    share(client, people["booker"], second)

    assert [s["booking_id"] for s in view(client, old)["spots"]] == [first]

    share(client, people["booker"], first)  # the old link is left with nothing
    assert error(page(client, old)) == (404, "PASS_INVALID")
    mine = client.get("/api/guest-passes", headers=bearer(people["booker"].user_id)).json()
    assert sorted(len(p["booking_ids"]) for p in mine["passes"]) == [1, 1]


def test_the_booker_revokes_a_link(
    client: TestClient, db: Session, people, two_for_a_guest: list[str]
) -> None:
    made = share(client, people["booker"], *two_for_a_guest)
    other = bearer(people["owner7"].user_id)
    assert client.delete(f"/api/guest-passes/{made['id']}", headers=other).status_code == 404
    assert view(client, made["token"])["spots"]

    booker = bearer(people["booker"].user_id)
    assert client.delete(f"/api/guest-passes/{made['id']}", headers=booker).status_code == 204

    assert error(page(client, made["token"])) == (404, "PASS_INVALID")
    assert client.get("/api/guest-passes", headers=booker).json() == {"passes": []}
    mine = client.get("/api/bookings", headers=booker).json()["bookings"]
    assert {b["guest_pass_id"] for b in mine} == {None}


def test_the_building_admin_revokes_a_bookings_link(
    client: TestClient, db: Session, people, two_for_a_guest: list[str]
) -> None:
    made = share(client, people["booker"], *two_for_a_guest)
    path = f"/api/admin/bookings/{two_for_a_guest[0]}/guest-pass"

    resident = bearer(people["owner7"].user_id, aal="aal2")
    assert client.delete(path, headers=resident).status_code == 403
    admin = bearer(people["admin"].user_id, aal="aal2")
    assert client.delete(path, headers=admin).status_code == 204

    assert error(page(client, made["token"])) == (404, "PASS_INVALID")


# --- what the guest sees ----------------------------------------------------------------


def test_the_guest_page_shows_the_link_and_nothing_more(
    client: TestClient, db: Session, building: Building, people, spots, two_for_a_guest
) -> None:
    building.settings = {
        "guest_arrival_instructions": "הכניסה מרחוב הגפן",
        "guest_address": "הגפן 5, תל אביב",
    }
    db.commit()
    free(db, spots[2], at(8), at(12))  # the booker's own spot, booked by owner7
    book(client, people["owner7"], spots[2], at(9), at(11))
    token = share(client, people["booker"], two_for_a_guest[0])["token"]

    response = page(client, token)

    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-robots-tag"] == "noindex"
    body = response.json()
    assert body["released"] is False
    assert (body["building"], body["booker"]) == ("Test building", "דנה")
    assert (body["instructions"], body["address"]) == ("הכניסה מרחוב הגפן", "הגפן 5, תל אביב")
    [spot] = body["spots"]
    assert (spot["booking_id"], spot["number"], spot["floor"]) == (two_for_a_guest[0], "7", "-1")
    assert (spot["start"], spot["end"]) == (iso(at(9)), iso(at(11)))
    assert (spot["state"], spot["claimed_at"], spot["can_vacate"]) == ("free", None, False)
    assert body["plans"] == []
    text = response.text
    for secret in ("+972", "541234567", "כהן", "לוי", "מזרחי", "@example.org"):
        assert secret not in text


def test_a_link_that_never_worked_answers_like_an_expired_one(client: TestClient) -> None:
    assert error(page(client, secrets.token_urlsafe(16))) == (404, "PASS_INVALID")
    assert error(page(client, "not a token")) == (404, "PASS_INVALID")


def test_the_page_counts_visits_not_refreshes(
    client: TestClient, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    view(client, token, opened=True)
    view(client, token)
    view(client, token, opened=True)

    [made] = client.get("/api/guest-passes", headers=bearer(people["booker"].user_id)).json()[
        "passes"
    ]
    assert made["open_count"] == 2
    assert moment(made["first_opened_at"]) == at(6)


def mark_plan(db: Session, building: Building, spots: list[Spot], storage: FakeStorage) -> None:
    """One plan, floor -1, with every spot marked on it."""
    plan = ParkingMap(
        building_id=building.id, floor="-1", image_path="b/p.png", width=800, height=600
    )
    db.add(plan)
    db.flush()
    storage.objects["b/p.png"] = (b"png", "image/png")
    for n, spot in enumerate(spots):
        spot.map_id = plan.id
        spot.map_polygon = [[0.1 * n, 0.1], [0.1 * n + 0.05, 0.1], [0.1 * n + 0.05, 0.2]]
    db.commit()


def test_the_plan_numbers_only_the_links_spots(
    client: TestClient, db: Session, building: Building, people, spots, storage, two_for_a_guest
) -> None:
    mark_plan(db, building, spots, storage)
    token = share(client, people["booker"], two_for_a_guest[0])["token"]

    assert view(client, token)["plans"] == []  # a refresh skips the plans
    [shown] = view(client, token, plans=True)["plans"]

    assert (shown["floor"], shown["width"], shown["height"]) == ("-1", 800, 600)
    assert shown["image_url"].endswith("b/p.png?token=t")
    numbered = [(s["booking_id"], s["number"]) for s in shown["spots"]]
    assert sorted(numbered, key=str) == sorted(
        [(two_for_a_guest[0], "7"), (None, None), (None, None)], key=str
    )
    [sign] = [c for c in storage.calls if "/object/sign/" in c.url.path]
    assert json.loads(sign.content)["expiresIn"] == 600


# --- the plan on the booking confirmation (design 7.6 item 5) -------------------------


def booking_plans(client: TestClient, user: Profile, *booking_ids: str):
    return client.get(
        "/api/bookings/plans",
        params={"booking_id": list(booking_ids)},
        headers=bearer(user.user_id, aal="aal2"),
    )


def test_the_booker_sees_the_plan_with_only_the_booked_spots_numbered(
    client: TestClient, db: Session, building: Building, people, spots, storage, two_for_a_guest
) -> None:
    mark_plan(db, building, spots, storage)

    response = booking_plans(client, people["booker"], *two_for_a_guest)

    assert response.status_code == 200, response.text
    [shown] = response.json()
    assert (shown["floor"], shown["width"], shown["height"]) == ("-1", 800, 600)
    assert shown["image_url"].endswith("b/p.png?token=t")
    numbered = [(s["booking_id"], s["number"]) for s in shown["spots"]]
    assert sorted(numbered, key=str) == sorted(
        [(two_for_a_guest[0], "7"), (two_for_a_guest[1], "12"), (None, None)], key=str
    )
    for secret in ("כהן", "לוי", "מזרחי", "@example.org", "+972"):
        assert secret not in response.text


def test_no_one_else_gets_the_plan_of_a_booking(
    client: TestClient, db: Session, building: Building, people, spots, storage, two_for_a_guest
) -> None:
    mark_plan(db, building, spots, storage)
    # The spot's owner and a neighbour get the same answer as for a booking that doesn't
    # exist, and one stranger's id among the booker's own spoils the whole call.
    for who in ("owner7", "owner12", "admin"):
        response = booking_plans(client, people[who], two_for_a_guest[0])
        assert error(response) == (404, "BOOKING_NOT_FOUND")
    stranger = str(uuid.uuid4())
    response = booking_plans(client, people["booker"], two_for_a_guest[0], stranger)
    assert error(response) == (404, "BOOKING_NOT_FOUND")
    response = client.get("/api/bookings/plans", headers=bearer(people["booker"].user_id))
    assert response.status_code == 422


def test_a_cancelled_booking_leaves_the_plan(
    client: TestClient, db: Session, building: Building, people, spots, storage, two_for_a_guest
) -> None:
    mark_plan(db, building, spots, storage)
    response = client.post(
        f"/api/bookings/{two_for_a_guest[1]}/cancel",
        json={},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 200, response.text

    [shown] = booking_plans(client, people["booker"], *two_for_a_guest).json()

    numbered = [s["number"] for s in shown["spots"] if s["number"]]
    assert numbered == ["7"]


def test_spots_not_marked_on_a_plan_have_none(
    client: TestClient, people, storage, two_for_a_guest
) -> None:
    response = booking_plans(client, people["booker"], *two_for_a_guest)
    assert response.status_code == 200, response.text
    assert response.json() == []


# --- "חניתי כאן" -------------------------------------------------------------------------


def test_the_first_browser_to_claim_a_spot_keeps_it(
    client: TestClient, db: Session, people, two_for_a_guest, channels: FakeChannels
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    first = two_for_a_guest[0]

    response = claim(client, token, first)
    assert response.status_code == 200, response.text
    device = response.json()["device"]
    mine = {s["booking_id"]: s for s in response.json()["view"]["spots"]}
    assert (mine[first]["state"], moment(mine[first]["claimed_at"])) == ("mine", at(6))
    row = booking_row(db, first)
    assert (row.claimed_by, row.claimed_at) == (BookingActor.GUEST, at(6))
    assert row.claimed_device_hash == hashlib.sha256(device.encode()).digest()

    assert error(claim(client, token, first)) == (409, "ALREADY_CLAIMED")
    # Another browser sees only the spot still free (DR-17).
    stranger = view(client, token)
    assert [(s["booking_id"], s["state"]) for s in stranger["spots"]] == [
        (two_for_a_guest[1], "free")
    ]
    assert claim(client, token, first, device).status_code == 200  # a second tap

    [item] = center(client, people["booker"])["items"]
    assert (item["kind"], item["title"]) == ("guest_parked", "חנייה 7 נתפסה, אחת מתוך שתיים")
    assert item["url"] == f"/history?booking={first}"
    mine = client.get("/api/bookings", headers=bearer(people["booker"].user_id)).json()
    claimed = {b["id"]: moment(b["guest_claimed_at"]) for b in mine["bookings"]}
    assert claimed == {first: at(6), two_for_a_guest[1]: None}


def test_once_every_spot_is_taken_another_browser_sees_only_that(
    client: TestClient, db: Session, building: Building, people, spots, storage, two_for_a_guest
) -> None:
    """Design review DR-17: a forwarded or leaked link shows nothing after the guest parks."""
    building.settings = {
        "guest_arrival_instructions": "הכניסה מרחוב הגפן",
        "guest_address": "הגפן 5, תל אביב",
    }
    plan = ParkingMap(
        building_id=building.id, floor="-1", image_path="b/p.png", width=800, height=600
    )
    db.add(plan)
    db.flush()
    storage.objects["b/p.png"] = (b"png", "image/png")
    spots[0].map_id, spots[0].map_polygon = plan.id, [[0.1, 0.1], [0.2, 0.1], [0.2, 0.2]]
    db.commit()
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    device = claim(client, token, two_for_a_guest[0]).json()["device"]
    claim(client, token, two_for_a_guest[1], device)

    response = page(client, token, plans=True)

    assert response.json() == {
        "released": False,
        "in_use": True,
        "building": "Test building",
        "booker": None,
        "instructions": "",
        "address": "",
        "spots": [],
        "plans": [],
    }
    for secret in ("הגפן", "דנה", "b/p.png"):
        assert secret not in response.text
    # The browser that parked still sees everything.
    mine = view(client, token, device, plans=True)
    assert (mine["in_use"], mine["address"], len(mine["spots"])) == (False, "הגפן 5, תל אביב", 2)
    assert len(mine["plans"]) == 1


def test_one_browser_keeps_its_device_for_a_second_spot(
    client: TestClient, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    device = claim(client, token, two_for_a_guest[0]).json()["device"]
    again = claim(client, token, two_for_a_guest[1], device).json()

    assert again["device"] == device
    assert {s["state"] for s in again["view"]["spots"]} == {"mine"}


def test_two_guests_claiming_in_the_same_second_one_wins(
    app: FastAPI, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    """Design 14.2."""
    token = share(TestClient(app), people["booker"], two_for_a_guest[0])["token"]
    attempts = 6
    barrier = threading.Barrier(attempts)
    results: list[tuple[int, str]] = []
    lock = threading.Lock()

    def attempt() -> None:
        client = TestClient(app)
        barrier.wait()
        response = claim(client, token, two_for_a_guest[0])
        with lock:
            results.append((response.status_code, response.json().get("code", "")))

    threads = [threading.Thread(target=attempt) for _ in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert Counter(results) == {(200, ""): 1, (409, "ALREADY_CLAIMED"): attempts - 1}, results


def test_a_cancelled_spot_leaves_the_page(
    client: TestClient, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    booker = bearer(people["booker"].user_id)
    client.post(f"/api/bookings/{two_for_a_guest[0]}/cancel", json={}, headers=booker)

    assert [s["booking_id"] for s in view(client, token)["spots"]] == [two_for_a_guest[1]]
    assert error(claim(client, token, two_for_a_guest[0])) == (404, "BOOKING_NOT_FOUND")

    client.post(f"/api/bookings/{two_for_a_guest[1]}/cancel", json={}, headers=booker)
    assert error(page(client, token)) == (404, "PASS_INVALID")


# --- "פיניתי" ---------------------------------------------------------------------------


def test_only_the_claiming_browser_can_vacate(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    """Design 14.2: "פיניתי" from a browser that didn't claim the spot."""
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    clock.now = at(9.5)
    claim(client, token, two_for_a_guest[0])

    assert error(vacate(client, token, two_for_a_guest[0], secrets.token_urlsafe(16))) == (
        403,
        "NOT_YOUR_CLAIM",
    )
    stranger = claim(client, token, two_for_a_guest[1]).json()["device"]
    assert error(vacate(client, token, two_for_a_guest[0], stranger)) == (403, "NOT_YOUR_CLAIM")
    assert booking_row(db, two_for_a_guest[0]).status == BookingStatus.CONFIRMED


def test_a_guest_cannot_vacate_before_the_start(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    device = claim(client, token, two_for_a_guest[0]).json()["device"]

    assert error(vacate(client, token, two_for_a_guest[0], device)) == (409, "GUEST_NOT_STARTED")
    [spot, _] = view(client, token, device)["spots"]
    assert (spot["state"], spot["can_vacate"]) == ("mine", False)


def test_a_guest_vacates_and_the_rest_of_the_time_is_free(
    client: TestClient, clock: Clock, db: Session, people, spots, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    clock.now = at(9) + timedelta(minutes=25)
    device = claim(client, token, two_for_a_guest[0]).json()["device"]
    assert view(client, token, device)["spots"][0]["can_vacate"] is True

    response = vacate(client, token, two_for_a_guest[0], device)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "released": True,
        "in_use": False,
        "building": None,
        "booker": None,
        "instructions": "",
        "address": "",
        "spots": [],
        "plans": [],
    }
    row = booking_row(db, two_for_a_guest[0])
    assert (row.status, row.vacated_by) == (BookingStatus.COMPLETED, BookingActor.GUEST)
    assert Interval.of(row.period).end == at(9.5)
    assert view(client, token, device)["released"] is True  # only the thank-you from now on
    other = {s["booking_id"]: s["state"] for s in view(client, token)["spots"]}
    assert other == {two_for_a_guest[1]: "free"}
    # The rest of the time is the owner's again: someone else can book it.
    book(client, people["owner12"], spots[0], at(9.5), at(11))
    assert "guest_vacated" not in kinds(client, people["booker"])  # off by default


def test_the_booker_hears_of_the_release_when_they_asked_to(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    booker = bearer(people["booker"].user_id)
    response = client.patch(
        "/api/profile/notifications", json={"guest_vacated": True}, headers=booker
    )
    assert response.status_code == 200, response.text
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    clock.now = at(10)
    device = claim(client, token, two_for_a_guest[1]).json()["device"]
    vacate(client, token, two_for_a_guest[1], device)

    item = center(client, people["booker"])["items"][0]
    assert (item["kind"], item["title"]) == ("guest_vacated", "האורח פינה את חנייה 12")
    assert item["body"] == 'האורח סימן "פיניתי" ב-12:00.'


def test_once_every_spot_is_released_the_link_stops(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    clock.now = at(10)
    device = claim(client, token, two_for_a_guest[0]).json()["device"]
    claim(client, token, two_for_a_guest[1], device)
    vacate(client, token, two_for_a_guest[0], device)
    vacate(client, token, two_for_a_guest[1], device)

    assert error(page(client, token, device)) == (404, "PASS_INVALID")


def test_the_booker_vacating_shows_the_guest_the_thank_you(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    clock.now = at(10)
    device = claim(client, token, two_for_a_guest[0]).json()["device"]
    booker = bearer(people["booker"].user_id)
    response = client.post(f"/api/bookings/{two_for_a_guest[0]}/vacate", headers=booker)
    assert response.status_code == 200, response.text

    assert view(client, token, device)["released"] is True


# --- how long a link works ----------------------------------------------------------------


def test_a_link_works_until_the_grace_time_after_the_last_end(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    clock.now = at(11) + timedelta(minutes=29)
    assert view(client, token)["spots"]
    clock.now = at(11.5)
    assert error(page(client, token)) == (404, "PASS_INVALID")


def test_extending_a_booking_extends_its_link(
    client: TestClient, clock: Clock, db: Session, people, two_for_a_guest
) -> None:
    made = share(client, people["booker"], *two_for_a_guest)
    clock.now = at(10)
    booker = bearer(people["booker"].user_id)
    response = client.post(
        f"/api/bookings/{two_for_a_guest[0]}/extend", json={"end": iso(at(12))}, headers=booker
    )
    assert response.status_code == 200, response.text

    db.expire_all()
    assert db.get_one(GuestPass, made["id"]).expires_at == at(12) + timedelta(minutes=30)
    clock.now = at(12) + timedelta(minutes=10)
    assert [s["number"] for s in view(client, made["token"])["spots"]] == ["7", "12"]


# --- the reminder ---------------------------------------------------------------------


def test_the_guest_reminder_offers_a_message_for_the_guest(
    client: TestClient, clock: Clock, db: Session, people, spots, channels: FakeChannels
) -> None:
    device = subscribe(client, people["booker"])
    free(db, spots[0], at(8), at(12))
    booking_id = book(client, people["booker"], spots[0], at(9), at(11), for_guest=True)
    clock.now = at(11) - timedelta(minutes=15)
    tick(client)

    [message] = channels.push_service.to(device)
    assert [a["action"] for a in message["actions"]] == ["remind_guest"]
    assert [a["title"] for a in message["actions"]] == ["לשלוח תזכורת לאורח"]
    assert message["urls"] == {"remind_guest": f"/history?booking={booking_id}&do=remind"}


# --- rate limits ------------------------------------------------------------------------


def test_guessing_links_is_slowed_down(
    client: TestClient, db: Session, people, two_for_a_guest
) -> None:
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    for _ in range(PASS_FAILURES.limit):
        assert page(client, secrets.token_urlsafe(16)).status_code == 404

    blocked = page(client, token)
    assert error(blocked) == (429, "RATE_LIMITED")
    assert blocked.headers["retry-after"] == "600"
    elsewhere = client.post(
        "/api/pass/view", json={"token": token}, headers={"x-real-ip": "203.0.113.9"}
    )
    assert elsewhere.status_code == 200


def test_every_page_request_counts(client: TestClient, db: Session, people, two_for_a_guest):
    token = share(client, people["booker"], *two_for_a_guest)["token"]
    for _ in range(PASS_REQUESTS.limit):
        assert page(client, token).status_code == 200
    assert error(page(client, token)) == (429, "RATE_LIMITED")
