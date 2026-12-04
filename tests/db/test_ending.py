# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The end of a booking (module 6, design 7.7, 10.2): reminders, overstay, and what the
owner and the next booker hear.

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7.
"""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Booking, Building, Profile, Spot
from app.models.enums import BookingActor, BookingStatus
from app.services import ending
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import Clock
from tests.db.notify_helpers import (
    at,
    book,
    center,
    connect_telegram,
    free,
    iso,
    kinds,
    make_people,
    subscribe,
    tick,
)
from tests.fake_channels import FakeChannels

pytestmark = pytest.mark.db


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    return make_people(db, building, spots)


def status_of(db: Session, booking_id: str) -> Booking:
    db.expire_all()
    return db.get_one(Booking, booking_id)


def set_building(db: Session, building: Building, **settings) -> None:
    building.settings = {**(building.settings or {}), **settings}
    db.commit()


# --- reminders -----------------------------------------------------------------------


def test_the_reminder_lead_is_the_buildings(
    client: TestClient, clock: Clock, db: Session, building: Building, people, spots
) -> None:
    set_building(db, building, reminder_minutes_before_end=30)
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=20)
    assert tick(client)["reminders"] == 0
    clock.now = at(7) + timedelta(minutes=30)
    assert tick(client)["reminders"] == 1
    [item] = center(client, people["booker"])["items"]
    assert item["body"].startswith("עוד 30 דקות.")


def test_a_lead_of_zero_turns_the_reminder_off(
    client: TestClient, clock: Clock, db: Session, building: Building, people, spots
) -> None:
    set_building(db, building, reminder_minutes_before_end=0)
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8))
    for minutes in (40, 50, 55):
        clock.now = at(7) + timedelta(minutes=minutes)
        assert tick(client)["reminders"] == 0


def test_the_reminder_has_buttons_on_the_phone(
    client: TestClient, clock: Clock, db: Session, people, spots, channels: FakeChannels
) -> None:
    device = subscribe(client, people["booker"])
    free(db, spots[0], at(7), at(9))  # free after: "להאריך" shows
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=45)
    tick(client)

    [message] = channels.push_service.to(device)
    assert [a["action"] for a in message["actions"]] == ["vacate", "extend", "contact"]
    assert [a["title"] for a in message["actions"]] == ["פיניתי", "להאריך", "ליצור קשר"]
    assert message["urls"] == {
        "vacate": f"/history?booking={booking_id}&do=vacate",
        "extend": f"/history?booking={booking_id}&do=extend",
        "contact": f"/history?booking={booking_id}&do=contact",
    }


def test_no_extend_button_when_the_spot_is_not_free_after(
    client: TestClient, clock: Clock, db: Session, people, spots, channels: FakeChannels
) -> None:
    connect_telegram(db, people["booker"], "555")
    client.patch(
        "/api/profile/notifications",
        json={"preferred_channel": "telegram"},
        headers=bearer(people["booker"].user_id),
    )
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=45)
    tick(client)

    [sent] = channels.telegram_api.sent
    actions, [open_button] = sent["reply_markup"]["inline_keyboard"]
    assert [b["text"] for b in actions] == ["פיניתי", "ליצור קשר"]
    base = "https://app.test.invalid"
    assert actions[0]["url"] == f"{base}/history?booking={booking_id}&do=vacate"
    assert open_button["url"] == f"{base}/"


def test_a_second_message_at_the_end_once(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=55)
    assert tick(client)["ended"] == 0
    clock.now = at(8)
    assert tick(client)["ended"] == 1
    clock.now = at(8) + timedelta(minutes=5)
    assert tick(client)["ended"] == 0

    item = center(client, people["booker"])["items"][0]
    assert item["kind"] == "booking_ended"
    assert item["title"] == "הזמן בחנייה 7 נגמר"
    assert "10:00" in item["body"]


def test_no_message_at_the_end_after_vacating(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=30)
    tick(client)
    response = client.post(
        f"/api/bookings/{booking_id}/vacate", headers=bearer(people["booker"].user_id)
    )
    assert response.status_code == 200, response.text
    clock.now = at(8)
    assert tick(client)["ended"] == 0
    assert tick(client)["overstays"] == 0


def test_the_guest_message_at_the_end(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8), for_guest=True)
    clock.now = at(8)
    assert tick(client)["ended"] == 1
    assert kinds(client, people["booker"])[0] == "guest_ended"


# --- overstay ------------------------------------------------------------------------


def test_overstay_after_the_grace_period(
    client: TestClient, clock: Clock, db: Session, building: Building, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(8) + timedelta(minutes=5)
    assert tick(client)["overstays"] == 0
    clock.now = at(8) + timedelta(minutes=10)
    assert tick(client)["overstays"] == 1
    assert status_of(db, booking_id).status == BookingStatus.OVERSTAY
    assert tick(client)["overstays"] == 0


def test_the_grace_period_is_the_buildings(
    client: TestClient, clock: Clock, db: Session, building: Building, people, spots
) -> None:
    set_building(db, building, overstay_grace_minutes=30)
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(8) + timedelta(minutes=20)
    assert tick(client)["overstays"] == 0
    clock.now = at(8) + timedelta(minutes=30)
    assert tick(client)["overstays"] == 1


def test_the_next_booker_hears_when_their_booking_is_near(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(12))
    book(client, people["booker"], spots[0], at(7), at(8))
    book(client, people["owner12"], spots[0], at(11), at(12))
    clock.now = at(8) + timedelta(minutes=10)
    result = tick(client)
    assert (result["overstays"], result["next_warned"]) == (1, 0)  # 11:00 is 3 hours away
    clock.now = at(9)
    assert tick(client)["next_warned"] == 0
    clock.now = at(9) + timedelta(minutes=10)
    assert tick(client)["next_warned"] == 1
    clock.now = at(9) + timedelta(minutes=15)
    assert tick(client)["next_warned"] == 0  # once

    [item] = center(client, people["owner12"])["items"]
    assert item["kind"] == "next_booking_at_risk"
    assert item["title"] == "ייתכן שחנייה 7 עדיין תפוסה"
    assert "הסתיימה ב-10:00" in item["body"]
    assert "13:00–14:00" in item["body"]
    assert "דנה" not in item["body"]  # never who overstays


def test_the_same_booker_next_is_not_warned(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(10))
    book(client, people["booker"], spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(8.5), at(9))
    clock.now = at(8) + timedelta(minutes=10)
    assert tick(client)["next_warned"] == 0


@pytest.mark.parametrize("racer", ["vacate", "extend"])
def test_the_tick_never_overwrites_a_change_that_lands_first(
    client: TestClient,
    clock: Clock,
    db: Session,
    people,
    spots,
    monkeypatch: pytest.MonkeyPatch,
    racer: str,
) -> None:
    """The tick reads the candidates, then the booker taps "פיניתי" or extends and
    commits, then the tick writes (CR-8)."""
    free(db, spots[0], at(7), at(10))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    now = at(8) + timedelta(minutes=10)

    class Racing(ending._Buildings):
        def __call__(self, building_id):
            with Session(db.get_bind()) as other:
                booking = other.get_one(Booking, booking_id)
                if racer == "vacate":
                    booking.status = BookingStatus.COMPLETED
                else:
                    booking.period = Interval(at(7), at(9)).as_range()
                other.commit()
            return super().__call__(building_id)

    before = status_of(db, booking_id).status
    monkeypatch.setattr(ending, "_Buildings", Racing)
    assert ending.mark_overstays(db, now) == 0
    expected = BookingStatus.COMPLETED if racer == "vacate" else before
    assert status_of(db, booking_id).status == expected


def test_extending_ends_the_overstay(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(10))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(8) + timedelta(minutes=10)
    tick(client)
    response = client.post(
        f"/api/bookings/{booking_id}/extend",
        json={"end": iso(at(9))},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 200, response.text
    assert status_of(db, booking_id).status == BookingStatus.ACTIVE
    assert tick(client)["overstays"] == 0


def test_an_old_overstay_is_closed_by_the_system(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(8) + timedelta(minutes=10)
    tick(client)
    clock.now = at(19) + timedelta(minutes=50)
    assert tick(client)["overstays_closed"] == 0
    clock.now = at(20)
    assert tick(client)["overstays_closed"] == 1
    booking = status_of(db, booking_id)
    assert booking.status == BookingStatus.COMPLETED
    assert booking.vacated_by == BookingActor.SYSTEM
    assert booking.vacated_at == at(20)


# --- the owner hears about "פיניתי" if they ask to -----------------------------------


def test_spot_vacated_is_off_by_default(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=30)
    client.post(f"/api/bookings/{booking_id}/vacate", headers=bearer(people["booker"].user_id))
    assert "spot_vacated" not in kinds(client, people["owner7"])


def test_the_owner_may_hear_about_vacating(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    response = client.patch(
        "/api/profile/notifications",
        json={"spot_vacated": True},
        headers=bearer(people["owner7"].user_id),
    )
    assert response.json()["spot_vacated"] is True
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(7) + timedelta(minutes=30)
    response = client.post(
        f"/api/bookings/{booking_id}/vacate", headers=bearer(people["booker"].user_id)
    )
    assert response.status_code == 200, response.text

    item = center(client, people["owner7"])["items"][0]
    assert item["kind"] == "spot_vacated"
    assert item["title"] == "חנייה 7 התפנתה"
    assert item["body"] == 'המזמין סימן "פיניתי" ב-09:30.'
    assert kinds(client, people["owner12"]) == []
