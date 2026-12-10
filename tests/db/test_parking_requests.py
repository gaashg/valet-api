# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Parking requests (module 8, design 7.9, 8.5, 14.2): who is asked and when, that two
owners can't fill one spot twice, and that nobody learns who gave which spot.

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7, spot 12 to
owner12 and spot 15 to the booker, who asks. The admin has no spot. The default request
hours are 07:00-22:00 local.
"""

import threading
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Availability, Booking, Building, Profile, Spot
from app.models.enums import BookingStatus
from app.services.spots import assign
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, Clock
from tests.db.notify_helpers import (
    at,
    book,
    center,
    free,
    iso,
    kinds,
    make_people,
    rows,
    subscribe,
    tick,
)
from tests.fake_channels import FakeChannels

pytestmark = pytest.mark.db

EVENING = (at(16), at(18))  # 18:00-20:00 local, today
TOMORROW = (at(34), at(36))  # 12:00-14:00 local, tomorrow


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot], clock: Clock) -> dict[str, Profile]:
    """With the clock at 08:00 local: request hours decide who hears now."""
    return make_people(db, building, spots)


def ask(
    client: TestClient,
    user: Profile,
    period=EVENING,
    quantity: int = 1,
    status: int = 200,
    **extra,
) -> dict:
    start, end = period
    body = {"start": iso(start), "end": iso(end), "quantity": quantity} | extra
    response = client.post("/api/requests", json=body, headers=bearer(user.user_id, aal="aal2"))
    assert response.status_code == status, response.text
    return response.json()


def offer(
    client: TestClient, user: Profile, request_id: str, spot: Spot | None = None, status=200
) -> dict:
    body = {"spot_id": str(spot.id)} if spot else {}
    response = client.post(
        f"/api/requests/{request_id}/offer", json=body, headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == status, response.text
    return response.json()


def get(client: TestClient, user: Profile, request_id: str, status: int = 200) -> dict:
    response = client.get(f"/api/requests/{request_id}", headers=bearer(user.user_id, aal="aal2"))
    assert response.status_code == status, response.text
    return response.json()


def cancel(client: TestClient, user: Profile, request_id: str, status: int = 200) -> dict:
    response = client.post(
        f"/api/requests/{request_id}/cancel", headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == status, response.text
    return response.json()


def overview(client: TestClient, user: Profile) -> dict:
    response = client.get("/api/requests", headers=bearer(user.user_id, aal="aal2"))
    assert response.status_code == 200, response.text
    return response.json()


def settings(client: TestClient, user: Profile, **changes) -> dict:
    response = client.patch(
        "/api/profile/notifications", json=changes, headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == 200, response.text
    return response.json()


def publish(client: TestClient, user: Profile, spot: Spot, start, end) -> None:
    body = {"spot_id": str(spot.id), "start": iso(start), "end": iso(end)}
    response = client.post("/api/availability", json=body, headers=bearer(user.user_id, aal="aal2"))
    assert response.status_code == 200, response.text


def error(response) -> str:
    return response.json()["code"]


def request_bookings(db: Session, request_id: str) -> list[Booking]:
    db.expire_all()
    return list(db.scalars(sa.select(Booking).where(Booking.request_id == request_id)).all())


# --- who is asked --------------------------------------------------------------------


def test_owners_of_free_spots_are_asked_and_nobody_else(client: TestClient, people) -> None:
    item = ask(client, people["booker"], note="אורחים לארוחת ערב")

    assert item["status"] == "open"
    assert item["role"] == "requester"
    assert item["sent_to"] == 2
    assert item["note"] == "אורחים לארוחת ערב"
    assert kinds(client, people["owner7"]) == ["parking_request"]
    assert kinds(client, people["owner12"]) == ["parking_request"]
    assert kinds(client, people["booker"]) == []
    assert kinds(client, people["admin"]) == []  # no spot to give

    [note] = center(client, people["owner7"])["items"]
    assert note["title"] == "אשמח למצוא חנייה - דנה"
    assert note["body"].endswith("האם החנייה שלך פנויה בזמן הזה? תודה :)")
    assert note["url"] == f"/requests/{item['id']}"


def test_the_title_counts_the_spots(client: TestClient, people) -> None:
    ask(client, people["booker"], quantity=2)
    [note] = center(client, people["owner7"])["items"]
    assert note["title"] == "אשמח למצוא 2 חניות - דנה"


def test_booked_and_published_spots_are_not_asked(
    client: TestClient, db: Session, people, spots
) -> None:
    free(db, spots[1], at(15), at(19))
    book(client, people["admin"], spots[1], *EVENING)  # spot 12 is taken
    free(db, spots[0], *EVENING)  # spot 7 is published: book it, don't ask its owner

    item = ask(client, people["booker"], quantity=2)

    assert item["sent_to"] == 0
    assert kinds(client, people["owner7"]) == []
    assert kinds(client, people["owner12"]) == ["spot_booked"]


def test_a_spot_published_for_part_of_the_time_is_still_asked(
    client: TestClient, db: Session, people, spots
) -> None:
    free(db, spots[0], at(16), at(17))
    item = ask(client, people["booker"])
    assert item["sent_to"] == 2


def test_who_turned_requests_off_is_not_asked(client: TestClient, people) -> None:
    assert settings(client, people["owner7"], requests=False)["requests"] is False
    item = ask(client, people["booker"])
    assert item["sent_to"] == 1
    assert kinds(client, people["owner7"]) == []


def test_request_hours_hold_the_notification(
    client: TestClient, clock: Clock, db: Session, people, channels: FakeChannels
) -> None:
    device = subscribe(client, people["owner12"])
    settings(client, people["owner12"], request_hours_start="18:00", request_hours_end="21:00")
    item = ask(client, people["booker"], period=(at(18), at(19)))  # 20:00-21:00 local

    assert item["sent_to"] == 2
    assert kinds(client, people["owner12"]) == []  # not before 18:00 local
    assert channels.push_service.to(device) == []
    get(client, people["owner12"], item["id"], status=404)
    [held] = [row for row in rows(db) if row.recipient_id == people["owner12"].user_id]
    assert held.deliver_after == at(16)

    clock.now = at(16)
    tick(client)
    [message] = channels.push_service.to(device)
    assert message["title"] == "אשמח למצוא חנייה - דנה"
    assert kinds(client, people["owner12"]) == ["parking_request"]
    assert get(client, people["owner12"], item["id"])["role"] == "recipient"


def test_nobody_hears_after_the_request_starts(client: TestClient, people) -> None:
    settings(client, people["owner7"], request_hours_start="21:00", request_hours_end="22:00")
    item = ask(client, people["booker"], period=(at(16), at(18)))  # 18:00 local
    assert item["sent_to"] == 1  # owner7 would hear at 21:00, after the start


def test_not_today_holds_until_tomorrow(
    client: TestClient, clock: Clock, db: Session, people
) -> None:
    assert settings(client, people["owner12"], requests_muted_today=True)["requests_muted_today"]

    today = ask(client, people["booker"])
    assert today["sent_to"] == 1  # owner12 would hear tomorrow, too late
    later = ask(client, people["booker"], period=TOMORROW)
    assert later["sent_to"] == 2
    assert kinds(client, people["owner12"]) == []
    assert overview(client, people["owner12"])["muted_today"] is True

    clock.now = at(29)  # 07:00 local tomorrow
    tick(client)
    assert kinds(client, people["owner12"]) == ["parking_request"]
    assert overview(client, people["owner12"])["muted_today"] is False
    assert settings(client, people["owner12"])["requests_muted_today"] is False


def test_a_hold_longer_than_a_day_is_still_sent(client: TestClient, clock: Clock, people):
    clock.now = at(-2) + timedelta(minutes=10)  # 00:10 local
    settings(client, people["owner12"], requests_muted_today=True)
    item = ask(client, people["booker"], period=TOMORROW)
    assert item["sent_to"] == 2

    clock.now = at(29)  # 07:00 local the day after: 31 hours on
    tick(client)
    assert kinds(client, people["owner12"]) == ["parking_request"]


# --- refused requests ----------------------------------------------------------------


def test_a_request_must_start_in_the_future(client: TestClient, people) -> None:
    response = client.post(
        "/api/requests",
        json={"start": iso(at(6)), "end": iso(at(8)), "quantity": 1},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 422
    assert error(response) == "REQUEST_STARTED"


def test_published_spots_are_booked_not_requested(
    client: TestClient, db: Session, people, spots
) -> None:
    free(db, spots[0], *EVENING)
    response = client.post(
        "/api/requests",
        json={"start": iso(EVENING[0]), "end": iso(EVENING[1]), "quantity": 1},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 409
    assert error(response) == "SPOTS_AVAILABLE"
    ask(client, people["booker"], quantity=2)  # one is published; ask for the rest


def test_five_open_requests_at_most(client: TestClient, people) -> None:
    for _ in range(5):
        ask(client, people["booker"])
    response = client.post(
        "/api/requests",
        json={"start": iso(EVENING[0]), "end": iso(EVENING[1]), "quantity": 1},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 429
    assert error(response) == "TOO_MANY_REQUESTS"


def test_a_request_is_capped_at_the_booking_limit(
    client: TestClient, db: Session, building: Building, people, spots: list[Spot]
) -> None:
    """As in booking (CR-16): as many as the limit still allows, and none past it."""
    first = ask(client, people["booker"], quantity=5)
    assert first["quantity"] == 4  # the building allows 4 open bookings
    cancel(client, people["booker"], first["id"])

    building.settings = {"max_future_bookings": 1}
    db.commit()
    free(db, spots[0], *TOMORROW)
    book(client, people["booker"], spots[0], *TOMORROW)
    response = client.post(
        "/api/requests",
        json={"start": iso(EVENING[0]), "end": iso(EVENING[1]), "quantity": 1},
        headers=bearer(people["booker"].user_id),
    )
    assert (response.status_code, error(response)) == (429, "LIMIT_REACHED")


def test_an_offer_that_uses_the_last_of_the_limit_closes_the_request(
    client: TestClient, db: Session, building: Building, people, spots: list[Spot]
) -> None:
    """CR-16: the requester booked elsewhere after asking. One more fits, then the
    request closes as partial, and the next owner can't take them past the limit."""
    building.settings = {"max_future_bookings": 2}
    db.commit()
    item = ask(client, people["booker"], quantity=2)
    free(db, spots[0], *TOMORROW)
    book(client, people["booker"], spots[0], *TOMORROW)

    assert offer(client, people["owner12"], item["id"])["found"] == 1
    assert get(client, people["booker"], item["id"])["status"] == "partial"
    closed = offer(client, people["owner7"], item["id"], status=409)
    assert closed["code"] == "REQUEST_CLOSED"
    assert len(request_bookings(db, item["id"])) == 1


def test_an_offer_past_the_limit_books_nothing_and_closes_the_request(
    client: TestClient, db: Session, building: Building, people, spots: list[Spot]
) -> None:
    building.settings = {"max_future_bookings": 2}
    db.commit()
    item = ask(client, people["booker"], quantity=2)
    free(db, spots[0], *TOMORROW)
    book(client, people["booker"], spots[0], TOMORROW[0], TOMORROW[0] + timedelta(hours=1))
    book(client, people["booker"], spots[0], TOMORROW[0] + timedelta(hours=1), TOMORROW[1])

    assert offer(client, people["owner12"], item["id"], status=409)["code"] == "REQUEST_CLOSED"
    assert get(client, people["booker"], item["id"])["status"] == "expired"
    assert request_bookings(db, item["id"]) == []
    db.expire_all()
    windows = db.scalars(sa.select(Availability).where(Availability.spot_id == spots[1].id))
    assert list(windows) == []  # the owner's time wasn't published either


# --- answering -----------------------------------------------------------------------


def test_my_spot_is_free_books_it_for_the_requester(
    client: TestClient, db: Session, people, spots
) -> None:
    item = ask(client, people["booker"], for_guests=True)
    answered = offer(client, people["owner7"], item["id"])

    assert answered["status"] == "filled"
    assert answered["role"] == "recipient"
    assert answered["found"] == 1
    assert answered["offered"] is True
    assert answered["can_offer"] is False
    assert answered["bookings"] == []  # who gave what stays with the requester

    [booking] = request_bookings(db, item["id"])
    assert booking.spot_id == spots[0].id
    assert booking.user_id == people["booker"].user_id
    assert booking.status == BookingStatus.CONFIRMED
    assert booking.for_guest is True
    assert Interval.of(booking.period) == Interval(*EVENING)
    [window] = db.scalars(sa.select(Availability).where(Availability.spot_id == spots[0].id))
    assert Interval.of(window.period) == Interval(*EVENING)

    [note] = center(client, people["booker"])["items"]
    assert note["kind"] == "request_progress"
    assert note["title"] == "קיבלת את חנייה 7"

    mine = get(client, people["booker"], item["id"])
    assert mine["status"] == "filled"
    assert [b["number"] for b in mine["bookings"]] == ["7"]
    assert mine["bookings"][0]["booking_id"] == str(booking.id)


def test_a_late_answer_reads_already_sorted(client: TestClient, people) -> None:
    item = ask(client, people["booker"])
    offer(client, people["owner7"], item["id"])
    response = client.post(
        f"/api/requests/{item['id']}/offer", json={}, headers=bearer(people["owner12"].user_id)
    )
    assert response.status_code == 409
    assert error(response) == "REQUEST_CLOSED"
    assert response.json()["message"] == "כבר הסתדר, תודה!"
    closed = get(client, people["owner12"], item["id"])
    assert closed["status"] == "filled"
    assert closed["can_offer"] is False


def test_two_spots_count_one_by_one(client: TestClient, clock: Clock, db: Session, people):
    item = ask(client, people["booker"], quantity=2)
    first = offer(client, people["owner7"], item["id"])
    assert first["status"] == "open"
    assert first["found"] == 1

    [note] = center(client, people["booker"])["items"]
    assert note["title"] == "קיבלת את חנייה 7, אחת מתוך שתיים"

    offer(client, people["owner12"], item["id"])
    titles = [n["title"] for n in center(client, people["booker"])["items"]]
    assert "קיבלת את חנייה 12, שתיים מתוך שתיים" in titles
    assert get(client, people["booker"], item["id"])["status"] == "filled"


def test_an_owner_of_two_spots_chooses_one(
    client: TestClient, db: Session, people, spots, building
) -> None:
    assign(db.get_one(Spot, spots[1].id), people["owner7"].user_id, LONG_AGO)
    db.commit()
    item = ask(client, people["booker"])
    seen = get(client, people["owner7"], item["id"])
    assert sorted(s["number"] for s in seen["my_spots"]) == ["12", "7"]

    response = client.post(
        f"/api/requests/{item['id']}/offer", json={}, headers=bearer(people["owner7"].user_id)
    )
    assert response.status_code == 422
    assert error(response) == "SPOT_REQUIRED"
    offer(client, people["owner7"], item["id"], spots[1])
    assert request_bookings(db, item["id"])[0].spot_id == spots[1].id


def test_only_ones_own_spot_can_be_given(client: TestClient, people, spots) -> None:
    item = ask(client, people["booker"])
    response = client.post(
        f"/api/requests/{item['id']}/offer",
        json={"spot_id": str(spots[1].id)},
        headers=bearer(people["owner7"].user_id),
    )
    assert response.status_code == 403
    assert error(response) == "NOT_YOUR_SPOT"


def test_the_notification_button_opens_a_confirmation(
    client: TestClient, people, channels: FakeChannels
) -> None:
    device = subscribe(client, people["owner7"])
    item = ask(client, people["booker"])
    [message] = channels.push_service.to(device)
    assert [a["title"] for a in message["actions"]] == ["החנייה שלי פנויה"]
    assert message["urls"] == {"offer": f"/requests/{item['id']}?do=offer"}


def _race(app: FastAPI, owners: list[Profile], request_id: str) -> list[int]:
    barrier = threading.Barrier(len(owners))
    results: list[int] = []
    lock = threading.Lock()

    def attempt(user: Profile) -> None:
        client = TestClient(app)
        barrier.wait()
        try:
            response = client.post(
                f"/api/requests/{request_id}/offer",
                json={},
                headers=bearer(user.user_id, aal="aal2"),
            )
            outcome = response.status_code
        except Exception:  # surfaced through the results
            outcome = 0
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=attempt, args=(user,)) for user in owners]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results


@pytest.mark.parametrize("attempt", range(3))
def test_two_owners_at_once_fill_one_spot_once(
    app: FastAPI, client: TestClient, db: Session, people, attempt: int
) -> None:
    item = ask(client, people["booker"])
    results = _race(app, [people["owner7"], people["owner12"]], item["id"])

    assert sorted(results) == [200, 409]
    assert len(request_bookings(db, item["id"])) == 1
    assert db.scalar(sa.select(sa.func.count()).select_from(Availability)) == 1


# --- seeing --------------------------------------------------------------------------


def test_only_the_requester_and_those_asked_see_it(client: TestClient, people) -> None:
    item = ask(client, people["booker"])
    get(client, people["admin"], item["id"], status=404)
    seen = get(client, people["owner7"], item["id"])
    assert seen["name"] == "דנה"
    assert seen["sent_to"] == 0  # the requester's numbers stay with the requester
    assert [s["number"] for s in seen["my_spots"]] == ["7"]
    assert seen["can_offer"] is True


def test_the_list_shows_mine_and_what_i_can_answer(client: TestClient, people) -> None:
    later = ask(client, people["booker"], period=TOMORROW)
    sooner = ask(client, people["booker"])

    mine = overview(client, people["booker"])
    assert [r["id"] for r in mine["mine"]] == [sooner["id"], later["id"]]
    assert mine["incoming"] == []

    theirs = overview(client, people["owner7"])
    assert theirs["mine"] == []
    assert [r["id"] for r in theirs["incoming"]] == [sooner["id"], later["id"]]

    offer(client, people["owner7"], sooner["id"])
    assert [r["id"] for r in overview(client, people["owner12"])["incoming"]] == [later["id"]]


# --- closing -------------------------------------------------------------------------


def test_filling_drops_notifications_not_sent_yet(client: TestClient, clock: Clock, people) -> None:
    settings(client, people["owner12"], request_hours_start="18:00", request_hours_end="21:00")
    item = ask(client, people["booker"], period=(at(18), at(19)))
    offer(client, people["owner7"], item["id"])

    clock.now = at(16)
    tick(client)
    assert kinds(client, people["owner12"]) == []
    get(client, people["owner12"], item["id"])  # still reached: "כבר הסתדר"


def test_cancel(client: TestClient, people) -> None:
    item = ask(client, people["booker"])
    cancel(client, people["owner7"], item["id"], status=404)
    assert cancel(client, people["booker"], item["id"])["status"] == "cancelled"
    assert (
        error(
            client.post(
                f"/api/requests/{item['id']}/cancel", headers=bearer(people["booker"].user_id)
            )
        )
        == "REQUEST_CLOSED"
    )
    response = client.post(
        f"/api/requests/{item['id']}/offer", json={}, headers=bearer(people["owner7"].user_id)
    )
    assert response.status_code == 409
    assert overview(client, people["owner7"])["incoming"] == []


def test_the_tick_closes_requests_at_their_start(client: TestClient, clock: Clock, people) -> None:
    nobody = ask(client, people["booker"])
    some = ask(client, people["booker"], quantity=2)
    offer(client, people["owner7"], some["id"])

    clock.now = EVENING[0] - timedelta(minutes=5)
    assert tick(client)["requests_closed"] == 0
    clock.now = EVENING[0]
    assert tick(client)["requests_closed"] == 2

    assert get(client, people["booker"], nobody["id"])["status"] == "expired"
    assert get(client, people["booker"], some["id"])["status"] == "partial"
    assert overview(client, people["booker"])["mine"] == []


# --- a spot published later (design 8.1 item 4) --------------------------------------


def test_a_window_that_covers_the_request_tells_the_requester(
    client: TestClient, db: Session, people, spots
) -> None:
    item = ask(client, people["booker"], quantity=2)
    publish(client, people["owner12"], spots[1], at(16), at(17))  # half: not enough
    assert kinds(client, people["booker"]) == []

    publish(client, people["owner7"], spots[0], at(15), at(19))
    publish(client, people["owner7"], spots[0], at(19), at(20))  # once per spot
    [note] = center(client, people["booker"])["items"]
    assert note["kind"] == "request_spot_found"
    assert note["title"] == "נמצאה חנייה"
    assert note["body"].startswith("חנייה 7 פנויה ")

    seen = get(client, people["booker"], item["id"])
    assert [s["number"] for s in seen["published"]] == ["7"]
    response = client.post(
        f"/api/requests/{item['id']}/book",
        json={"spot_ids": [str(spots[0].id)]},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 200, response.text
    booked = response.json()
    assert booked["found"] == 1
    assert booked["status"] == "open"
    assert booked["published"] == []
    [booking] = request_bookings(db, item["id"])
    assert booking.spot_id == spots[0].id


def test_booking_more_than_missing_is_refused(
    client: TestClient, db: Session, people, spots
) -> None:
    item = ask(client, people["booker"])
    publish(client, people["owner7"], spots[0], *EVENING)
    publish(client, people["owner12"], spots[1], *EVENING)
    response = client.post(
        f"/api/requests/{item['id']}/book",
        json={"spot_ids": [str(spots[0].id), str(spots[1].id)]},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 422


# --- a repeat whose answer was lost (web CR-4) ---------------------------------------


def _with_key(user: Profile) -> dict[str, str]:
    return bearer(user.user_id, aal="aal2") | {"Idempotency-Key": str(uuid.uuid4())}


def test_sending_a_request_again_with_its_key_asks_nobody_again(client: TestClient, people) -> None:
    headers = _with_key(people["booker"])
    body = {"start": iso(EVENING[0]), "end": iso(EVENING[1]), "quantity": 1}

    first = client.post("/api/requests", json=body, headers=headers)
    again = client.post("/api/requests", json=body, headers=headers)

    assert first.status_code == again.status_code == 200, again.text
    assert again.json() == first.json()
    assert len(overview(client, people["booker"])["mine"]) == 1
    assert kinds(client, people["owner7"]) == ["parking_request"]


def test_giving_a_spot_again_with_its_key_books_nothing_new(
    client: TestClient, db: Session, people, spots
) -> None:
    """Without the key, the repeat finds the spot taken: 409 SPOT_TAKEN."""
    item = ask(client, people["booker"], quantity=2)
    url = f"/api/requests/{item['id']}/offer"
    headers = _with_key(people["owner7"])

    first = client.post(url, json={"spot_id": str(spots[0].id)}, headers=headers)
    again = client.post(url, json={"spot_id": str(spots[0].id)}, headers=headers)

    assert first.status_code == again.status_code == 200, again.text
    assert again.json() == first.json()
    assert [b.spot_id for b in request_bookings(db, item["id"])] == [spots[0].id]


def test_booking_a_found_spot_again_with_its_key_books_nothing_new(
    client: TestClient, db: Session, people, spots
) -> None:
    """Without the key, the repeat finds spot 7 taken and books spot 12 instead."""
    item = ask(client, people["booker"], quantity=2)
    publish(client, people["owner7"], spots[0], *EVENING)
    publish(client, people["owner12"], spots[1], *EVENING)
    url = f"/api/requests/{item['id']}/book"
    headers = _with_key(people["booker"])

    first = client.post(url, json={"spot_ids": [str(spots[0].id)]}, headers=headers)
    again = client.post(url, json={"spot_ids": [str(spots[0].id)]}, headers=headers)

    assert first.status_code == again.status_code == 200, again.text
    assert again.json()["found"] == 1
    assert [b.spot_id for b in request_bookings(db, item["id"])] == [spots[0].id]


# --- settings ------------------------------------------------------------------------


def test_request_settings(client: TestClient, people) -> None:
    start = settings(client, people["owner7"])
    assert start["requests"] is True
    assert (start["request_hours_start"], start["request_hours_end"]) == ("07:00", "22:00")
    assert start["requests_muted_today"] is False

    changed = settings(
        client, people["owner7"], request_hours_start="18:00", request_hours_end="21:30"
    )
    assert (changed["request_hours_start"], changed["request_hours_end"]) == ("18:00", "21:30")

    for wrong in ({"request_hours_start": "22:00"}, {"request_hours_end": "7:00"}):
        response = client.patch(
            "/api/profile/notifications", json=wrong, headers=bearer(people["owner7"].user_id)
        )
        assert response.status_code == 422, wrong
