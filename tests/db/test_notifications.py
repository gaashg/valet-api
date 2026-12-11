# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Notifications: who hears about what, on which channel, and what never leaks (design
10, 14.2).

The clock starts on Thursday 10 December 2026 at 06:00 UTC, which is 08:00 in Israel.
Spot 7 belongs to owner7, spot 12 to owner12, and spot 15 to the booker.
"""

import json
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Building, Notification, Profile, Spot
from app.models.enums import MemberStatus
from app.services import notifications
from app.services.notifications import OUTBOX, notify
from app.services.spots import assign
from app.strings import TELEGRAM
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, Clock, emails_counted, make_member, make_profile
from tests.db.notify_helpers import (
    SECRET,
    at,
    book,
    center,
    connect_telegram,
    free,
    iso,
    kinds,
    make_people,
    rows,
    subscribe,
    tick,
)
from tests.fake_channels import FakeChannels, FakeDevice

pytestmark = pytest.mark.db

WEBHOOK = {"X-Telegram-Bot-Api-Secret-Token": "test-telegram-webhook-secret-0123456789"}
CONTACT = {"full_name": "נועה לוי", "phone": "0501234567"}


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    return make_people(db, building, spots)


def owner_cancels(client: TestClient, owner: Profile, booking_id: str) -> None:
    response = client.post(
        f"/api/bookings/{booking_id}/cancel",
        json={"reason": "owner_needs_spot"},
        headers=bearer(owner.user_id),
    )
    assert response.status_code == 200, response.text


# --- what each action tells whom -----------------------------------------------------


def test_booking_tells_the_owner_quietly_and_without_names(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["owner7"])
    free(db, spots[0], at(10), at(12))
    book(client, people["booker"], spots[0], at(10), at(12))

    [message] = channels.push_service.to(device)
    assert message["title"] == "חנייה 7 הוזמנה להיום 12:00–14:00"
    assert message["url"] == "/my-spot"
    assert message["silent"] is True
    # Lock-screen safe (design 10.2): no name, phone or email of the booker.
    text = json.dumps(message, ensure_ascii=False)
    for private in ("דנה", "+972", "booker@"):
        assert private not in text
    [sent] = channels.push_service.sent
    assert sent.headers["Urgency"] == "normal"
    assert sent.headers["Authorization"].startswith("vapid t=")

    assert kinds(client, people["owner7"]) == ["spot_booked"]
    assert center(client, people["owner7"])["unread"] == 1
    assert kinds(client, people["booker"]) == []


def test_an_undo_tells_the_owner_who_heard_of_the_booking(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    """Open issue 19: "לבטל" right after booking."""
    device = subscribe(client, people["owner7"])
    free(db, spots[0], at(10), at(12))
    booker = bearer(people["booker"].user_id)
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    clock.now += timedelta(seconds=5)
    response = client.post(f"/api/bookings/{booking_id}/cancel", json={}, headers=booker)
    assert response.status_code == 200, response.text

    _, undone = channels.push_service.to(device)
    assert undone["title"] == "ההזמנה של חנייה 7 בוטלה"
    assert undone["body"] == "היום 12:00–14:00. היא בוטלה מיד אחרי שנעשתה, והחנייה פנויה שוב."
    assert undone["silent"] is True
    assert kinds(client, people["owner7"]) == ["spot_booking_undone", "spot_booked"]
    assert kinds(client, people["booker"]) == []


def test_thanks_reach_the_owner_once_from_the_start(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    """Design 11.1.5 (web CR-33 row 4): "תודה" from the booker, once the booking started."""
    device = subscribe(client, people["owner7"])
    free(db, spots[0], at(10), at(12))
    booker = bearer(people["booker"].user_id)
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    thanks = f"/api/bookings/{booking_id}/thanks"
    early = client.post(thanks, headers=booker)
    assert early.status_code == 409 and early.json()["code"] == "CANT_THANK"

    clock.now = at(10.5)
    for _ in range(2):  # a second tap sends nothing more
        response = client.post(thanks, headers=booker)
        assert response.status_code == 200, response.text
        assert response.json()["thanked"] is True

    _, thanked = channels.push_service.to(device)
    assert thanked["title"] == "תודה על חנייה 7!"
    assert thanked["body"] == "היום 12:00–14:00"
    assert thanked["silent"] is True
    assert "דנה" not in json.dumps(thanked, ensure_ascii=False)  # lock-screen safe
    item = center(client, people["owner7"])["items"][0]
    assert item["kind"] == "spot_thanks"
    assert item["title"] == "דנה: תודה על חנייה 7!"
    assert kinds(client, people["owner7"]) == ["spot_thanks", "spot_booked"]
    assert kinds(client, people["booker"]) == []
    mine = client.get("/api/bookings", headers=booker).json()["bookings"]
    assert [b["thanked"] for b in mine] == [True]


def test_only_the_booker_thanks_and_not_for_a_cancelled_booking(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    free(db, spots[1], at(11), at(13))
    booker = bearer(people["booker"].user_id)
    started = book(client, people["booker"], spots[0], at(10), at(12))
    cancelled = book(client, people["booker"], spots[1], at(11), at(13))
    clock.now = at(10.5)
    response = client.post(f"/api/bookings/{cancelled}/cancel", json={}, headers=booker)
    assert response.status_code == 200, response.text

    for who, status in (("owner7", 403), ("owner12", 404), ("admin", 404)):
        response = client.post(
            f"/api/bookings/{started}/thanks", headers=bearer(people[who].user_id, aal="aal2")
        )
        assert response.status_code == status, who
    response = client.post(f"/api/bookings/{cancelled}/thanks", headers=booker)
    assert response.status_code == 409 and response.json()["code"] == "CANT_THANK"
    response = client.post(f"/api/bookings/{uuid.uuid4()}/thanks", headers=booker)
    assert response.status_code == 404
    assert "spot_thanks" not in [row.kind for row in rows(db)]


def test_thanks_go_to_who_held_the_spot_at_the_start(
    client: TestClient,
    clock: Clock,
    db: Session,
    building: Building,
    people: dict,
    spots: list[Spot],
) -> None:
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    newcomer = make_profile(db, "newcomer@example.org", name="רון")
    make_member(db, building, newcomer)
    assign(spots[0], newcomer.user_id, at(11))
    db.commit()
    clock.now = at(13)  # after the end, too
    response = client.post(
        f"/api/bookings/{booking_id}/thanks", headers=bearer(people["booker"].user_id)
    )
    assert response.status_code == 200, response.text
    assert kinds(client, people["owner7"]) == ["spot_thanks", "spot_booked"]
    assert kinds(client, newcomer) == []


def test_the_owner_may_turn_off_spot_booked(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    owner = bearer(people["owner7"].user_id)
    response = client.patch(
        "/api/profile/notifications", json={"spot_booked": False}, headers=owner
    )
    assert response.json()["spot_booked"] is False
    free(db, spots[0], at(10), at(12))
    book(client, people["booker"], spots[0], at(10), at(12))
    assert kinds(client, people["owner7"]) == []


def test_owner_cancel_tells_the_booker_on_telegram(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    connect_telegram(db, people["booker"], "555")
    client.patch(
        "/api/profile/notifications",
        json={"preferred_channel": "telegram"},
        headers=bearer(people["booker"].user_id),
    )
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    owner_cancels(client, people["owner7"], booking_id)

    assert channels.telegram_api.to("555") == [
        "ההזמנה לחנייה 7 בוטלה\nהיום 12:00–14:00. החנייה נחוצה לבעלים."
    ]
    [button] = channels.telegram_api.sent[0]["reply_markup"]["inline_keyboard"][0]
    assert button["url"] == "https://app.test.invalid/search"


def test_admin_cancel_tells_the_booker_and_the_owner(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    # The center lists by time: with the clock frozen, both would have the same one.
    clock.now += timedelta(minutes=1)
    response = client.post(
        f"/api/admin/bookings/{booking_id}/cancel",
        json={"reason": "maintenance"},
        headers=bearer(people["admin"].user_id, aal="aal2"),
    )
    assert response.status_code == 200, response.text
    assert kinds(client, people["booker"]) == ["booking_cancelled"]
    assert kinds(client, people["owner7"]) == ["spot_booking_cancelled", "spot_booked"]
    [item] = center(client, people["booker"])["items"]
    assert item["body"] == "היום 12:00–14:00. יש עבודות תחזוקה בחניון."


@pytest.mark.parametrize("status", [MemberStatus.PENDING, MemberStatus.SUSPENDED])
def test_only_active_owners_hear_and_show(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    building: Building,
    status: MemberStatus,
) -> None:
    """A pending member is assigned the spot they chose before approval (open issue 4),
    and a suspended one keeps theirs. Neither is an owner to others until active (CR-1)."""
    other = make_profile(db, "other@example.org", name="רון שחר")
    make_member(db, building, other, status=status)
    assign(db.get_one(Spot, spots[0].id), other.user_id, LONG_AGO)
    db.commit()

    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    [item] = client.get("/api/bookings", headers=bearer(people["booker"].user_id)).json()[
        "bookings"
    ]
    assert [owner["first_name"] for owner in item["owners"]] == ["נועה"]
    clock.now += timedelta(minutes=1)  # the center lists by time: no tie
    response = client.post(
        f"/api/admin/bookings/{booking_id}/cancel",
        json={"reason": "maintenance"},
        headers=bearer(people["admin"].user_id, aal="aal2"),
    )
    assert response.status_code == 200, response.text
    assert kinds(client, people["owner7"]) == ["spot_booking_cancelled", "spot_booked"]
    assert [row.kind for row in rows(db) if row.recipient_id == other.user_id] == []


def test_withdrawing_booked_time_tells_the_booker(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    book(client, people["booker"], spots[0], at(10), at(12))
    query = {
        "spot_id": str(spots[0].id),
        "start": iso(at(10)),
        "end": iso(at(12)),
        "reason": "owner_needs_spot",
    }
    response = client.delete(
        "/api/availability", params=query, headers=bearer(people["owner7"].user_id)
    )
    assert response.status_code == 200, response.text
    assert kinds(client, people["booker"]) == ["booking_cancelled"]


def test_the_booker_cancelling_tells_no_one(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    clock.now += timedelta(seconds=31)  # past the undo (open issue 19)
    response = client.post(
        f"/api/bookings/{booking_id}/cancel", json={}, headers=bearer(people["booker"].user_id)
    )
    assert response.status_code == 200
    assert [row.kind for row in rows(db)] == ["spot_booked"]


def test_join_tells_the_admins_and_approval_tells_the_resident(
    client: TestClient, db: Session, people: dict, building: Building, channels: FakeChannels
) -> None:
    newcomer = make_profile(db, "new@example.org", name="רון שלום")
    response = client.post(
        "/api/join",
        json={"join_code": building.join_code, **CONTACT},
        headers=bearer(newcomer.user_id),
    )
    assert response.status_code == 201, response.text
    assert kinds(client, people["admin"]) == ["join_request"]

    admin = bearer(people["admin"].user_id, aal="aal2")
    for action in ("approve", "suspend", "approve"):
        path = f"/api/admin/members/{newcomer.user_id}/{action}"
        assert client.post(path, headers=admin).status_code == 204
    # Only the first approval: the end of a suspension is not a welcome.
    assert kinds(client, newcomer) == ["member_approved"]
    [item] = center(client, newcomer)["items"]
    assert item["title"] == "הבקשה להצטרף לשכנייה של Test building אושרה"
    [(to, email)] = channels.mailer.sent
    assert to == "new@example.org"
    assert email.subject == "ברוכים הבאים לשכנייה של Test building"
    assert "https://app.test.invalid/" in email.text


def test_an_email_past_the_budget_is_skipped_for_good(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    building: Building,
    channels: FakeChannels,
) -> None:
    newcomer = make_profile(db, "new@example.org", name="רון שלום")
    make_member(db, building, newcomer, status=MemberStatus.PENDING)
    emails_counted(db, 350, clock.now)  # what is left is for sign-in emails
    path = f"/api/admin/members/{newcomer.user_id}/approve"
    assert client.post(path, headers=bearer(people["admin"].user_id, aal="aal2")).status_code == 204
    [row] = [r for r in rows(db) if r.recipient_id == newcomer.user_id]
    assert (row.delivery["email"], row.delivery["state"]) == ("skipped", "done")
    tick(client)
    assert channels.mailer.sent == []


# --- channels: fallback, retry, cleanup ----------------------------------------------


def test_falls_back_to_telegram_when_push_fails(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    channels.push_service.status[device.endpoint] = 500
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    owner_cancels(client, people["owner7"], booking_id)

    [row] = [r for r in rows(db) if r.kind == "booking_cancelled"]
    assert row.delivery == {"push": "failed", "telegram": "sent", "tries": 1, "state": "done"}
    assert len(channels.telegram_api.to("555")) == 1


def test_a_payload_too_large_keeps_the_devices_and_goes_on_to_telegram(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-15: no device is dropped for it, and it isn't retried."""
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    monkeypatch.setattr(notifications, "MAX_PLAINTEXT", 50)
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    owner_cancels(client, people["owner7"], booking_id)

    [row] = [r for r in rows(db) if r.kind == "booking_cancelled"]
    assert row.delivery == {"push": "too_large", "telegram": "sent", "tries": 1, "state": "done"}
    assert channels.push_service.to(device) == []
    db.refresh(people["booker"])
    assert [d["endpoint"] for d in people["booker"].push_subscriptions] == [device.endpoint]


def test_the_largest_push_fits_one_message() -> None:
    """The body is cut for push, by characters; the center keeps the whole text."""
    from app.models import Notification
    from app.notify.messages import KINDS, Action, Message

    spec = max(KINDS.values(), key=lambda kind: len(kind.actions))
    actions = tuple(
        Action(key, "פעולה ארוכה " * 5, f"/{key}?id=" + "x" * 80) for key, _ in spec.actions
    )
    message = Message(
        kind=spec,
        title="ח" * 120,
        body="👩‍👩‍👧‍👦" * 1000,
        url="/" + "x" * 200,
        actions=actions,
    )
    row = Notification(id=uuid.uuid4(), kind="booking_reminder")
    payload = notifications.push_payload(row, message)
    assert len(payload) <= notifications.MAX_PLAINTEXT
    assert json.loads(payload)["body"].endswith("…")


def _cancel_for_booker(client: TestClient, db: Session, people: dict, spots: list[Spot]) -> None:
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    owner_cancels(client, people["owner7"], booking_id)


def _choose(client: TestClient, user: Profile, channels: list[str]) -> dict:
    response = client.patch(
        "/api/profile/notifications", json={"channels": channels}, headers=bearer(user.user_id)
    )
    assert response.status_code == 200, response.text
    return response.json()


def _cancelled(db: Session) -> Notification:
    [row] = [r for r in rows(db) if r.kind == "booking_cancelled"]
    return row


def test_every_chosen_channel_gets_it(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    """Open issue 7: each chosen channel, not only the first that works. Until the person
    chooses, every channel is chosen."""
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    _cancel_for_booker(client, db, people, spots)
    assert len(channels.push_service.to(device)) == 1
    assert len(channels.telegram_api.to("555")) == 1
    assert _cancelled(db).delivery == {
        "push": "sent",
        "telegram": "sent",
        "tries": 1,
        "state": "done",
    }


def test_only_the_chosen_channels(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    assert _choose(client, people["booker"], ["telegram", "telegram"])["channels"] == ["telegram"]
    _cancel_for_booker(client, db, people, spots)
    assert channels.push_service.to(device) == []
    assert len(channels.telegram_api.to("555")) == 1


def test_another_connected_channel_when_the_chosen_ones_fail(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    _choose(client, people["booker"], ["push"])
    channels.push_service.status[device.endpoint] = 503
    _cancel_for_booker(client, db, people, spots)
    assert len(channels.telegram_api.to("555")) == 1
    assert _cancelled(db).delivery == {
        "push": "failed",
        "telegram": "sent",
        "tries": 1,
        "state": "done",
    }


def test_a_chosen_channel_that_is_not_connected_falls_back(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    _choose(client, people["booker"], ["telegram"])
    _cancel_for_booker(client, db, people, spots)
    assert len(channels.push_service.to(device)) == 1


def test_no_channel_chosen_means_only_the_center(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    assert _choose(client, people["booker"], [])["channels"] == []
    _cancel_for_booker(client, db, people, spots)
    assert channels.push_service.to(device) == []
    assert channels.telegram_api.to("555") == []
    assert _cancelled(db).delivery == {"tries": 1, "state": "done"}
    assert "booking_cancelled" in kinds(client, people["booker"])

    # The test message still goes to every connected channel (design 10.4).
    response = client.post(
        "/api/profile/notifications/test", headers=bearer(people["booker"].user_id)
    )
    assert response.json() == {"push": "sent", "telegram": "sent"}


def test_a_channel_connected_is_chosen_at_once(
    client: TestClient, clock: Clock, db: Session, people: dict, channels: FakeChannels
) -> None:
    _choose(client, people["booker"], [])
    subscribe(client, people["booker"])
    response = client.get("/api/profile/notifications", headers=bearer(people["booker"].user_id))
    assert response.json()["channels"] == ["push"]


def test_a_failed_send_is_retried_by_the_tick(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    channels.push_service.status[device.endpoint] = 503
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    owner_cancels(client, people["owner7"], booking_id)
    [row] = [r for r in rows(db) if r.kind == "booking_cancelled"]
    assert row.delivery == {"push": "failed", "tries": 1, "state": "retry"}

    del channels.push_service.status[device.endpoint]
    clock.now += timedelta(minutes=5)
    assert tick(client)["notifications_sent"] == 1
    [row] = [r for r in rows(db) if r.kind == "booking_cancelled"]
    assert row.delivery == {"push": "sent", "tries": 2, "state": "done"}
    assert tick(client)["notifications_sent"] == 0
    assert len(channels.push_service.to(device)) == 1


def test_a_crash_while_sending_loses_nothing(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = subscribe(client, people["owner7"])
    assert channels.channels.push is not None

    def broken(*args, **kwargs):
        raise RuntimeError("push service down")

    free(db, spots[0], at(10), at(12))
    with monkeypatch.context() as patch:
        patch.setattr(channels.channels.push, "send", broken)
        book(client, people["booker"], spots[0], at(10), at(12))  # the booking still succeeds
    [row] = rows(db)
    assert row.delivery == {"tries": 1, "state": "retry", "error": "exception"}

    assert tick(client)["notifications_sent"] == 1
    assert len(channels.push_service.to(device)) == 1
    [row] = rows(db)
    assert row.delivery == {"push": "sent", "tries": 2, "state": "done"}


def test_each_row_is_committed_before_the_next(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tick dies on the 3rd of 5 rows: the first 2 stay sent, and the next tick sends
    only the other 3 (CR-7)."""
    device = subscribe(client, people["owner7"])
    assert channels.channels.push is not None
    for hour in range(5):
        notify(db, people["owner7"].user_id, "test", {}, building_id=None, now=at(hour))
    db.commit()
    db.info.pop(OUTBOX, None)
    db.expire_all()  # the profile now has the device the client added
    real_send = channels.channels.push.send
    calls = []

    class Killed(BaseException):  # like the function being stopped: no handler catches it
        pass

    def dying(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            raise Killed
        return real_send(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(channels.channels.push, "send", dying)
        with pytest.raises(Killed):
            notifications.deliver_due(db, at(5))
    db.rollback()
    assert [row.delivery.get("state") for row in rows(db)] == ["done", "done", None, None, None]
    assert notifications.deliver_due(db, at(5)) == 3
    assert len(channels.push_service.to(device)) == 5


def test_a_failure_does_not_undo_another_senders_success(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    channels: FakeChannels,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A send raises, and between its rollback and the failure record another sender
    claims the row and sends it. The record mustn't overwrite that, or the row is sent
    again (CR-6)."""
    device = subscribe(client, people["owner7"])
    assert channels.channels.push is not None
    notify(db, people["owner7"].user_id, "test", {}, building_id=None, now=at(0))
    db.commit()
    db.info.pop(OUTBOX, None)
    db.expire_all()
    real_send = channels.channels.push.send
    real_rollback = db.rollback
    failing = [True]

    def flaky(*args, **kwargs):
        if failing[0]:
            raise RuntimeError("push service down")
        return real_send(*args, **kwargs)

    def rollback_then_other_sender() -> None:
        real_rollback()
        if failing[0]:
            failing[0] = False
            with Session(db.get_bind(), expire_on_commit=False) as other:
                assert notifications.deliver_due(other, at(1)) == 1

    with monkeypatch.context() as patch:
        patch.setattr(channels.channels.push, "send", flaky)
        patch.setattr(db, "rollback", rollback_then_other_sender)
        notifications.deliver_due(db, at(1))
    db.rollback()
    [row] = rows(db)
    assert row.delivery == {"push": "sent", "tries": 1, "state": "done"}
    assert notifications.deliver_due(db, at(2)) == 0
    assert len(channels.push_service.to(device)) == 1


def test_a_row_that_does_not_render_is_skipped(
    client: TestClient, clock: Clock, db: Session, people: dict, channels: FakeChannels
) -> None:
    """A template change can leave older rows without a key it needs (CR-6)."""
    device = subscribe(client, people["owner7"])
    user = people["owner7"].user_id
    notify(db, user, "spot_booked", {"no": "spot"}, building_id=None, now=at(0))
    notify(db, user, "test", {}, building_id=None, now=at(1))
    db.commit()
    db.info.pop(OUTBOX, None)
    db.expire_all()

    assert notifications.deliver_due(db, at(2)) == 2
    broken, good = rows(db)
    assert broken.delivery == {"tries": 1, "state": "done", "error": "unreadable"}
    assert good.delivery["state"] == "done"
    assert len(channels.push_service.to(device)) == 1
    assert notifications.deliver_due(db, at(2)) == 0

    items = center(client, people["owner7"])["items"]
    assert [item["title"] for item in items] == ["התראת בדיקה", "התראה"]


def test_a_gone_device_and_a_blocked_bot_are_unlinked(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    channels.push_service.status[device.endpoint] = 410
    channels.telegram_api.status["555"] = 403
    free(db, spots[0], at(10), at(12))
    booking_id = book(client, people["booker"], spots[0], at(10), at(12))
    owner_cancels(client, people["owner7"], booking_id)

    [row] = [r for r in rows(db) if r.kind == "booking_cancelled"]
    assert row.delivery == {"push": "gone", "telegram": "gone", "tries": 1, "state": "done"}
    profile = db.get_one(Profile, people["booker"].user_id)
    assert profile.push_subscriptions is None
    assert profile.telegram_chat_id is None
    assert kinds(client, people["booker"]) == ["booking_cancelled"]  # still in the app


# --- the reminder before the end -----------------------------------------------------


def test_reminder_15_minutes_before_the_end_once(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["booker"])
    free(db, spots[0], at(7), at(9))
    booking_id = book(client, people["booker"], spots[0], at(7), at(8))

    clock.now = at(7) + timedelta(minutes=40)
    assert tick(client)["reminders"] == 0
    clock.now = at(7) + timedelta(minutes=45)
    assert tick(client)["reminders"] == 1
    clock.now = at(7) + timedelta(minutes=50)
    assert tick(client)["reminders"] == 0

    [message] = channels.push_service.to(device)
    assert message["title"] == "חנייה 7 מתפנה ב-10:00"
    assert message["body"].startswith("עוד 15 דקות.")
    assert channels.push_service.sent[0].headers["Urgency"] == "high"

    # Extended: reminded again before the new end.
    response = client.post(
        f"/api/bookings/{booking_id}/extend",
        json={"end": iso(at(9))},
        headers=bearer(people["booker"].user_id),
    )
    assert response.status_code == 200, response.text
    clock.now = at(8) + timedelta(minutes=50)
    assert tick(client)["reminders"] == 1
    assert channels.push_service.to(device)[-1]["title"] == "חנייה 7 מתפנה ב-11:00"


def test_guest_reminder_says_it_is_for_the_guest(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8), for_guest=True)
    clock.now = at(7) + timedelta(minutes=50)
    assert tick(client)["reminders"] == 1
    [item] = center(client, people["booker"])["items"]
    assert item["kind"] == "guest_reminder"
    assert item["title"] == "החנייה שהוזמנה לאורח (חנייה 7) מסתיימת ב-10:00"


def test_no_reminder_for_a_booking_that_has_not_started(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(7), at(8))
    book(client, people["booker"], spots[0], at(7), at(8))
    clock.now = at(6) + timedelta(minutes=50)  # 10 minutes before it starts
    assert tick(client)["reminders"] == 0


# --- the center and what never leaks -------------------------------------------------


def test_the_center_shows_only_your_own(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    book(client, people["booker"], spots[0], at(10), at(12))
    [owners] = center(client, people["owner7"])["items"]

    booker = bearer(people["booker"].user_id)
    assert center(client, people["booker"])["items"] == []
    response = client.post("/api/notifications/read", json={"ids": [owners["id"]]}, headers=booker)
    assert response.json() == {"unread": 0}
    assert center(client, people["owner7"])["unread"] == 1  # someone else can't mark it

    owner = bearer(people["owner7"].user_id)
    assert client.get("/api/notifications/unread", headers=owner).json() == {"unread": 1}
    response = client.post("/api/notifications/read", json={}, headers=owner)
    assert response.json() == {"unread": 0}
    assert center(client, people["owner7"])["items"][0]["read"] is True


def test_the_content_is_encrypted_at_rest(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    book(client, people["booker"], spots[0], at(10), at(12))
    raw, delivery = db.execute(sa.text("SELECT content_enc, delivery FROM notifications")).one()
    assert b"spot" not in raw and b"2026" not in raw
    assert set(delivery) <= {"push", "telegram", "email", "tries", "state"}


def test_old_notifications_leave_the_center(
    client: TestClient, clock: Clock, db: Session, people: dict, spots: list[Spot]
) -> None:
    free(db, spots[0], at(10), at(12))
    book(client, people["booker"], spots[0], at(10), at(12))
    clock.now += timedelta(days=15)
    assert center(client, people["owner7"]) == {"items": [], "unread": 0}


# --- settings and connecting channels ------------------------------------------------


def test_settings_defaults(client: TestClient, people: dict, channels: FakeChannels) -> None:
    response = client.get("/api/profile/notifications", headers=bearer(people["booker"].user_id))
    assert response.json() == {
        "preferred_channel": "push",
        "channels": ["push", "telegram"],
        "spot_booked": True,
        "spot_vacated": False,
        "guest_vacated": False,
        "requests": True,
        "request_hours_start": "07:00",
        "request_hours_end": "22:00",
        "requests_muted_today": False,
        "push_available": True,
        "telegram_available": True,
        "vapid_public_key": channels.vapid.public_b64,
        "push_devices": 0,
        "telegram_connected": False,
    }


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://169.254.169.254/latest/meta-data",
        "http://fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evil.example/.push.apple.com",
        "https://fcm.googleapis.com:8443/x",
        "https://localhost/x",
    ],
)
def test_push_endpoints_must_be_real_push_services(
    client: TestClient, people: dict, endpoint: str
) -> None:
    body = FakeDevice().subscription() | {"endpoint": endpoint}
    response = client.post("/api/profile/push", json=body, headers=bearer(people["booker"].user_id))
    assert response.status_code == 422


def test_push_keys_must_be_real_keys(client: TestClient, people: dict) -> None:
    body = FakeDevice().subscription()
    body["keys"]["p256dh"] = "BA" + "A" * 85  # 65 bytes, not a point on the curve
    response = client.post("/api/profile/push", json=body, headers=bearer(people["booker"].user_id))
    assert response.status_code == 422


def test_a_device_subscribes_once_and_can_leave(
    client: TestClient, db: Session, people: dict
) -> None:
    headers = bearer(people["booker"].user_id)
    device = FakeDevice()
    for _ in range(2):
        response = client.post("/api/profile/push", json=device.subscription(), headers=headers)
    assert response.json()["push_devices"] == 1
    response = client.post(
        "/api/profile/push/remove", json={"endpoint": device.endpoint}, headers=headers
    )
    assert response.json()["push_devices"] == 0


def test_the_test_message_goes_to_every_channel_once_a_minute(
    client: TestClient, clock: Clock, db: Session, people: dict, channels: FakeChannels
) -> None:
    device = subscribe(client, people["booker"])
    connect_telegram(db, people["booker"], "555")
    headers = bearer(people["booker"].user_id)
    response = client.post("/api/profile/notifications/test", headers=headers)
    assert response.json() == {"push": "sent", "telegram": "sent"}
    assert channels.push_service.to(device)[0]["title"] == "התראת בדיקה"
    response = client.post("/api/profile/notifications/test", headers=headers)
    assert response.status_code == 429


def test_telegram_link_is_one_time_and_expires(
    client: TestClient, clock: Clock, db: Session, people: dict, channels: FakeChannels
) -> None:
    headers = bearer(people["booker"].user_id)
    link = client.post("/api/profile/telegram", headers=headers).json()["link"]
    prefix = "https://t.me/shchenia_test_bot?start="
    assert link.startswith(prefix)
    token = link.removeprefix(prefix)

    def start(chat_id: int, secret: dict[str, str] = WEBHOOK) -> int:
        update = {
            "message": {"chat": {"id": chat_id, "type": "private"}, "text": f"/start {token}"}
        }
        return client.post("/api/internal/telegram", json=update, headers=secret).status_code

    assert start(777, {}) == 401
    assert start(777, {"X-Telegram-Bot-Api-Secret-Token": "wrong" * 8}) == 401
    assert start(777) == 200
    assert channels.telegram_api.to("777") == [TELEGRAM["linked"]]
    db.expire_all()
    profile = db.get_one(Profile, people["booker"].user_id)
    assert profile.telegram_chat_id == "777"
    # No push device, so Telegram becomes the preferred channel.
    assert profile.preferred_channel == "telegram"

    assert start(888) == 200  # the same link again, from another chat
    assert channels.telegram_api.to("888") == [TELEGRAM["link_invalid"]]

    link = client.post("/api/profile/telegram", headers=headers).json()["link"]
    token = link.removeprefix(prefix)
    clock.now += timedelta(minutes=11)
    assert start(999) == 200
    assert channels.telegram_api.to("999") == [TELEGRAM["link_invalid"]]

    response = client.delete("/api/profile/telegram", headers=headers)
    assert response.json()["telegram_connected"] is False


def test_a_pending_member_can_connect_channels(
    client: TestClient, db: Session, building: Building
) -> None:
    pending = make_profile(db, "pending@example.org")
    make_member(db, building, pending, status=MemberStatus.PENDING)
    response = client.post(
        "/api/profile/push", json=FakeDevice().subscription(), headers=bearer(pending.user_id)
    )
    assert response.status_code == 200


# --- internal routes -----------------------------------------------------------------


def test_keepalive_takes_the_vercel_bearer(client: TestClient, db: Session) -> None:
    ok = client.get("/api/internal/keepalive", headers={"Authorization": f"Bearer {SECRET}"})
    assert ok.status_code == 200
    assert client.get("/api/internal/keepalive").status_code == 401
    wrong = client.get("/api/internal/keepalive", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
