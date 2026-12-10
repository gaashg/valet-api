# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

""" "My spot is taken" (module 7, design 7.8, 8.4, 14.2): who hears, in what order, and
that nobody learns who reported.

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7, spot 12 to
owner12 and spot 15 to the booker. The admin has no spot.
"""

import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Booking, Building, BuildingRequest, Profile, Spot
from app.models.enums import BookingActor, BookingStatus, MemberStatus
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import at, book, center, free, kinds, make_people, subscribe, tick
from tests.fake_channels import FakeChannels

pytestmark = pytest.mark.db


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    return make_people(db, building, spots)


def report(client: TestClient, user: Profile, spot: Spot, status: int = 200) -> dict:
    response = client.post(
        "/api/occupied", json={"spot_id": str(spot.id)}, headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == status, response.text
    return response.json()


def answer(client: TestClient, user: Profile, report_id: str, given: str, status=200) -> dict:
    response = client.post(
        f"/api/occupied/{report_id}/answer",
        json={"answer": given},
        headers=bearer(user.user_id, aal="aal2"),
    )
    assert response.status_code == status, response.text
    return response.json()


def resolve(client: TestClient, user: Profile, report_id: str, status: int = 200) -> dict:
    response = client.post(
        f"/api/occupied/{report_id}/resolve", headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == status, response.text
    return response.json()


def get(client: TestClient, user: Profile, report_id: str, status: int = 200) -> dict:
    response = client.get(f"/api/occupied/{report_id}", headers=bearer(user.user_id, aal="aal2"))
    assert response.status_code == status, response.text
    return response.json()


def timeline(item: dict) -> list[tuple]:
    return [(t["type"], t["name"] or t["reason"] or t["answer"]) for t in item["timeline"]]


@pytest.fixture
def running(client: TestClient, clock: Clock, db: Session, people, spots) -> str:
    """The booker's booking of spot 7, 09:00–11:00 local, now running."""
    free(db, spots[0], at(7), at(9))
    booking_id = book(client, people["booker"], spots[0], at(7), at(9))
    clock.now = at(7) + timedelta(minutes=30)
    return booking_id


# --- who hears -----------------------------------------------------------------------


def test_the_booker_hears_first_and_only_the_booker(
    client: TestClient, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    assert item["role"] == "owner"
    assert item["status"] == "open"
    assert timeline(item) == [("reported", None), ("sent_booker", "דנה")]
    assert item["timeline"][1]["end"] == "2026-12-10T09:00:00Z"

    [notice] = center(client, people["booker"])["items"]
    assert notice["kind"] == "spot_occupied"
    assert notice["title"] == "חנייה 7 תפוסה"
    assert notice["url"] == f"/occupied/{item['id']}"
    for other in ("owner12", "admin"):
        assert kinds(client, people[other]) == []


def test_the_booker_sees_the_spot_but_not_who_reported(
    client: TestClient, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    seen = get(client, people["booker"], item["id"])
    assert seen["role"] == "booker"
    assert seen["number"] == "7"
    assert seen["timeline"] == []
    assert seen["can_answer"] is True
    notice = center(client, people["booker"])["items"][0]
    for text in (seen, notice):
        assert "נועה" not in str(text)
        assert str(people["owner7"].user_id) not in str(text)


def test_coming_tells_the_reporter(client: TestClient, people, spots, running: str) -> None:
    item = report(client, people["owner7"], spots[0])
    answered = answer(client, people["booker"], item["id"], "coming")
    assert answered["my_answer"] == "coming"
    assert answered["can_answer"] is False

    notice = center(client, people["owner7"])["items"][0]
    assert notice["kind"] == "occupied_coming"
    assert notice["title"] == "דנה: מפנה תוך 5 דקות"  # the center may name the person
    assert timeline(get(client, people["owner7"], item["id"]))[-1] == ("answer", "דנה")
    for other in ("owner12", "admin"):
        assert kinds(client, people[other]) == []


def test_answering_twice_keeps_the_first_answer(
    client: TestClient, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    answer(client, people["booker"], item["id"], "coming")
    again = answer(client, people["booker"], item["id"], "not_me")
    assert again["my_answer"] == "coming"
    assert kinds(client, people["owner12"]) == []  # no broadcast


def test_not_me_goes_to_the_whole_building(client: TestClient, people, spots, running: str) -> None:
    item = report(client, people["owner7"], spots[0])
    answer(client, people["booker"], item["id"], "not_me")

    assert kinds(client, people["owner7"])[0] == "occupied_not_me"
    for other in ("owner12", "admin"):
        assert kinds(client, people[other]) == ["spot_occupied_all"]
    assert kinds(client, people["booker"]) == ["spot_occupied"]  # not asked again
    seen = get(client, people["owner7"], item["id"])
    assert timeline(seen) == [
        ("reported", None),
        ("sent_booker", "דנה"),
        ("answer", "דנה"),
        ("broadcast", "not_me"),
    ]
    assert seen["timeline"][-1]["count"] == 2


def test_without_a_booking_the_whole_building_hears(
    client: TestClient, clock: Clock, people, spots
) -> None:
    item = report(client, people["owner7"], spots[0])
    assert timeline(item) == [("reported", None), ("broadcast", "no_booking")]
    assert item["timeline"][-1]["count"] == 3
    for other in ("booker", "owner12", "admin"):
        assert kinds(client, people[other]) == ["spot_occupied_all"]
    assert kinds(client, people["owner7"]) == []

    # A resident's "not me" is theirs alone; "coming" tells the reporter.
    seen = get(client, people["admin"], item["id"])
    assert seen["role"] == "resident"
    answer(client, people["admin"], item["id"], "not_me")
    answer(client, people["owner12"], item["id"], "coming")
    assert kinds(client, people["owner7"]) == ["occupied_coming"]
    assert timeline(get(client, people["owner7"], item["id"]))[-1] == ("answer", "אבי")


def test_an_overstay_is_still_the_bookers(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(8) + timedelta(minutes=20)
    tick(client)
    item = report(client, people["owner7"], spots[0])
    assert timeline(item)[-1] == ("sent_booker", "דנה")


def test_a_booking_that_has_not_started_is_not_asked(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(9))
    book(client, people["booker"], spots[0], at(8), at(9))
    clock.now = at(7) + timedelta(minutes=30)
    item = report(client, people["owner7"], spots[0])
    assert timeline(item)[-1] == ("broadcast", "no_booking")


def test_the_buttons_open_the_report_with_the_answer(
    client: TestClient, people, spots, running: str, channels: FakeChannels
) -> None:
    device = subscribe(client, people["booker"])
    item = report(client, people["owner7"], spots[0])
    [message] = channels.push_service.to(device)
    assert [a["title"] for a in message["actions"]] == ["מפנה עכשיו", "זה לא אני"]
    assert message["urls"] == {
        "coming": f"/occupied/{item['id']}?answer=coming",
        "not_me": f"/occupied/{item['id']}?answer=not_me",
    }
    assert channels.push_service.sent[0].headers["Urgency"] == "high"


def test_an_answer_names_nobody_on_the_lock_screen(
    client: TestClient, people, spots, running: str, channels: FakeChannels
) -> None:
    """The push shows its title and body on a locked phone, so neither names the person
    who answered. Only the notification center does (design 6.2, design review DR-13)."""
    device = subscribe(client, people["owner7"])
    item = report(client, people["owner7"], spots[0])
    answer(client, people["booker"], item["id"], "not_me")
    pushed = [m for m in channels.push_service.to(device) if "דנה" in str(m)]
    assert pushed == []
    [message] = [m for m in channels.push_service.to(device)]
    assert message["title"] == "חנייה 7: זה לא הרכב של המזמין"
    notice = center(client, people["owner7"])["items"][0]
    assert notice["title"] == "דנה: זה לא אני"


# --- one report, and its limits ------------------------------------------------------


def test_reporting_again_gives_the_open_report(
    client: TestClient, people, spots, running: str
) -> None:
    first = report(client, people["owner7"], spots[0])
    second = report(client, people["owner7"], spots[0])
    assert second["id"] == first["id"]
    assert kinds(client, people["booker"]) == ["spot_occupied"]


def test_only_a_resident_of_the_spot_reports(
    client: TestClient, people, spots, running: str
) -> None:
    for other in ("owner12", "booker", "admin"):
        assert report(client, people[other], spots[0], 404)["code"] == "SPOT_NOT_FOUND"


def test_five_reports_an_hour(client: TestClient, clock: Clock, people, spots) -> None:
    for _ in range(5):
        item = report(client, people["owner7"], spots[0])
        resolve(client, people["owner7"], item["id"])
        clock.now += timedelta(minutes=5)
    assert report(client, people["owner7"], spots[0], 429)["code"] == "TOO_MANY_REPORTS"
    clock.now += timedelta(minutes=40)  # an hour after the first
    report(client, people["owner7"], spots[0])


# --- privacy (design 5.4) ------------------------------------------------------------


def test_the_reporter_is_encrypted_and_not_in_plain_columns(
    client: TestClient, db: Session, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    answer(client, people["booker"], item["id"], "not_me")
    db.expire_all()
    row = db.get_one(BuildingRequest, uuid.UUID(item["id"]))
    assert row.requester_id is None
    assert row.people["requester"] == str(people["owner7"].user_id)
    raw = db.execute(
        sa.text("SELECT people_enc, events::text FROM building_requests WHERE id = :id"),
        {"id": item["id"]},
    ).one()
    for person in ("owner7", "booker"):
        user_id = str(people[person].user_id)
        assert user_id.encode() not in bytes(raw.people_enc)
        assert user_id not in raw.events


def test_outsiders_cannot_see_or_answer(
    client: TestClient, db: Session, building: Building, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    # Before the broadcast, other residents are not part of it.
    for other in ("owner12", "admin"):
        assert get(client, people[other], item["id"], 404)["code"] == "REPORT_NOT_FOUND"
        answer(client, people[other], item["id"], "coming", 404)
    # A member of another building, and a resident who is not active yet.
    elsewhere = Building(name="Other", join_code=uuid.uuid4().hex[:8])
    db.add(elsewhere)
    db.commit()
    stranger = make_profile(db, "stranger@example.org")
    make_member(db, elsewhere, stranger)
    pending = make_profile(db, "pending@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)
    db.commit()
    answer(client, people["booker"], item["id"], "not_me")
    assert get(client, stranger, item["id"], 404)["code"] == "REPORT_NOT_FOUND"
    assert get(client, pending, item["id"], 403)["code"]
    assert kinds(client, people["owner12"]) == ["spot_occupied_all"]
    # The reporter does not answer their own report.
    answer(client, people["owner7"], item["id"], "coming", 404)


def test_home_lists_my_reports_and_those_asking_me(
    client: TestClient, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])

    def listed(person: str) -> list[tuple[str, str]]:
        response = client.get("/api/occupied", headers=bearer(people[person].user_id))
        assert response.status_code == 200, response.text
        return [(r["id"], r["role"]) for r in response.json()["reports"]]

    assert listed("owner7") == [(item["id"], "owner")]
    assert listed("booker") == [(item["id"], "booker")]
    assert listed("owner12") == []
    answer(client, people["booker"], item["id"], "coming")
    assert listed("booker") == []


# --- closing -------------------------------------------------------------------------


def test_solved_closes_a_booking_that_ended(
    client: TestClient, clock: Clock, db: Session, people, spots
) -> None:
    free(db, spots[0], at(7), at(8))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(8) + timedelta(minutes=20)
    tick(client)
    item = report(client, people["owner7"], spots[0])
    answer(client, people["booker"], item["id"], "coming")
    clock.now += timedelta(minutes=5)
    solved = resolve(client, people["owner7"], item["id"])
    assert solved["status"] == "resolved"
    assert timeline(solved)[-1] == ("resolved", None)
    db.expire_all()
    booking = db.get_one(Booking, booking_id)
    assert booking.status == BookingStatus.COMPLETED
    assert booking.vacated_by == BookingActor.OWNER
    # Solved twice is fine; answering after is not.
    resolve(client, people["owner7"], item["id"])
    assert answer(client, people["booker"], item["id"], "coming", 409)["code"] == "REPORT_CLOSED"


def test_solved_leaves_a_running_booking_alone(
    client: TestClient, db: Session, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    resolve(client, people["owner7"], item["id"])
    db.expire_all()
    assert db.get_one(Booking, running).status in (BookingStatus.CONFIRMED, BookingStatus.ACTIVE)
    assert answer(client, people["booker"], item["id"], "coming", 409)["code"] == "REPORT_CLOSED"


def test_only_the_spots_resident_marks_it_solved(
    client: TestClient, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    resolve(client, people["booker"], item["id"], 404)
    resolve(client, people["owner12"], item["id"], 404)


def test_a_report_expires_after_two_hours(
    client: TestClient, clock: Clock, people, spots, running: str
) -> None:
    item = report(client, people["owner7"], spots[0])
    clock.now += timedelta(hours=1, minutes=55)
    assert tick(client)["reports_expired"] == 0
    clock.now += timedelta(minutes=5)
    assert tick(client)["reports_expired"] == 1
    seen = get(client, people["owner7"], item["id"])
    assert seen["status"] == "expired"
    assert timeline(seen)[-1] == ("expired", None)
    assert answer(client, people["booker"], item["id"], "coming", 409)["code"] == "REPORT_CLOSED"
    assert resolve(client, people["owner7"], item["id"], 409)["code"] == "REPORT_CLOSED"
    # A new report opens a new one.
    assert report(client, people["owner7"], spots[0])["id"] != item["id"]
