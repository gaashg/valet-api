# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Tenant change (design 7.3 items 7-8, 14.2): a resident who leaves is cut off at once.

Their future bookings are cancelled, their guest links and open requests stop, and a spot
that has no resident left loses its future free time, its rules and the bookings on it.
Bookings that have started end as usual.

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7, spot 12 to
owner12 and spot 15 to the booker. The admin has no spot.
"""

import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import (
    AuditLog,
    Availability,
    AvailabilityRule,
    Booking,
    Building,
    BuildingRequest,
    GuestPass,
    Profile,
    Spot,
)
from app.models.enums import BookingStatus, CancelReason, MemberStatus, RequestStatus
from app.services.spots import assign, residents_of
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, Clock, make_member, make_profile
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

CONTACT = {"full_name": "רון שלום", "phone": "0501234567"}


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot], clock: Clock) -> dict[str, Profile]:
    return make_people(db, building, spots)


def leave(client: TestClient, admin: Profile, user: Profile) -> None:
    response = client.post(
        f"/api/admin/members/{user.user_id}/left", headers=bearer(admin.user_id, aal="aal2")
    )
    assert response.status_code == 204, response.text


def booking(db: Session, booking_id: str) -> Booking:
    db.expire_all()
    return db.get_one(Booking, uuid.UUID(booking_id))


def windows(db: Session, spot: Spot) -> list[tuple]:
    db.expire_all()
    found = db.scalars(
        sa.select(Availability)
        .where(Availability.spot_id == spot.id)
        .order_by(sa.func.lower(Availability.period))
    )
    return [(Interval.of(w.period).start, Interval.of(w.period).end) for w in found]


def audit(db: Session, action: str) -> list[dict]:
    db.expire_all()
    return [
        row.change or {} for row in db.scalars(sa.select(AuditLog).where(AuditLog.action == action))
    ]


def emails_to(channels: FakeChannels, address: str) -> list:
    return [email for to, email in channels.mailer.sent if to == address]


def status_of(db: Session, building: Building, user: Profile) -> MemberStatus:
    from app.models import Role

    db.expire_all()
    role = db.scalar(
        sa.select(Role).where(Role.building_id == building.id, Role.user_id == user.user_id)
    )
    assert role is not None
    return role.status


def test_leaving_cancels_their_future_and_releases_their_spot(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    building: Building,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    spot7, spot12, _ = spots
    owner7 = people["owner7"]
    # On spot 7: a booking that has started, one later today, and a weekly rule.
    free(db, spot7, at(6), at(14))
    started = book(client, people["booker"], spot7, at(6), at(8))
    clock.now = at(6.5)
    tick(client)
    later = book(client, people["booker"], spot7, at(10), at(12))
    rule = {"spot_id": str(spot7.id), "weekdays": [1, 2, 3, 4, 5, 6, 7]}
    response = client.post(
        "/api/availability/rules",
        json=rule | {"start_time": "20:00", "end_time": "22:00"},
        headers=bearer(owner7.user_id),
    )
    assert response.status_code == 200, response.text
    # owner7's own booking on spot 12, for a guest, with a link; and an open request.
    free(db, spot12, at(12), at(14))
    own = book(client, owner7, spot12, at(12), at(13), for_guest=True)
    response = client.post(
        "/api/guest-passes", json={"booking_ids": [own]}, headers=bearer(owner7.user_id)
    )
    assert response.status_code == 200, response.text
    response = client.post(
        "/api/requests",
        json={"start": iso(at(34)), "end": iso(at(36)), "quantity": 1},
        headers=bearer(owner7.user_id),
    )
    assert response.status_code == 200, response.text

    leave(client, people["admin"], owner7)

    assert status_of(db, building, owner7) == MemberStatus.LEFT
    assert booking(db, started).status == BookingStatus.ACTIVE  # ends as usual
    for booking_id in (later, own):
        row = booking(db, booking_id)
        assert (row.status, row.cancel_reason) == (
            BookingStatus.CANCELLED,
            CancelReason.TENANT_CHANGE,
        )
    # Only the past and the time under the started booking stay published.
    assert windows(db, spot7) == [(at(6), at(8))]
    assert db.scalars(sa.select(AvailabilityRule)).all() == []
    assert windows(db, spot12) == [(at(12), at(14))]  # owner12's spot is untouched
    [link] = db.scalars(sa.select(GuestPass)).all()
    assert link.revoked_at == at(6.5)
    [request] = db.scalars(sa.select(BuildingRequest)).all()
    assert request.status == RequestStatus.CANCELLED

    # The booker hears why, with a way to find another spot. owner12 hears nothing:
    # the booking on their spot was the leaver's own.
    assert "tenant_change_cancelled" in kinds(client, people["booker"])
    [item] = [
        i
        for i in center(client, people["booker"])["items"]
        if i["kind"] == "tenant_change_cancelled"
    ]
    assert item["title"] == "ההזמנה לחנייה 7 בוטלה בגלל חילופי דיירים"
    assert item["url"] == "/search"
    assert "spot_booking_cancelled" not in kinds(client, people["owner12"])
    # The leaver has no device: an email tells them.
    [email] = emails_to(channels, "owner7@example.org")
    assert email.subject == "החשבון בשכנייה של Test building נותק"
    assert emails_to(channels, "booker@example.org") == []

    assert audit(db, "member.left") == [
        {"reason": "admin", "bookings": 1, "links": 1, "requests": 1, "spots": ["7"]}
    ]
    assert audit(db, "spot.released") == [{"number": "7", "cancelled": 1, "rules": 1}]


def test_a_spot_with_another_resident_stays_as_it_is(
    client: TestClient, db: Session, people: dict, building: Building, spots: list[Spot]
) -> None:
    spot12 = spots[1]
    partner = make_profile(db, "partner@example.org", name="שירה")
    make_member(db, building, partner)
    assign(spot12, partner.user_id, LONG_AGO)
    db.commit()
    free(db, spot12, at(10), at(14))
    later = book(client, people["booker"], spot12, at(10), at(12))

    leave(client, people["admin"], people["owner12"])

    assert booking(db, later).status == BookingStatus.CONFIRMED
    assert windows(db, spot12) == [(at(10), at(14))]
    assert audit(db, "spot.released") == []
    assert audit(db, "member.left")[0]["spots"] == []
    assert "tenant_change_cancelled" not in kinds(client, people["booker"])


def test_a_replace_invite_hands_over_a_clean_spot(
    client: TestClient,
    db: Session,
    people: dict,
    building: Building,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    spot12 = spots[1]
    free(db, spot12, at(10), at(14))
    later = book(client, people["booker"], spot12, at(10), at(12))
    admin = bearer(people["admin"].user_id, aal="aal2")
    response = client.post(
        "/api/admin/invites", json={"kind": "replace", "spots": ["12"]}, headers=admin
    )
    assert response.status_code == 201, response.text
    token = response.json()["link"].split("#", 1)[1]
    newcomer = make_profile(db, "new@example.org", name="רון שלום")

    response = client.post(
        "/api/invites/accept",
        json={"token": token, **CONTACT},
        headers=bearer(newcomer.user_id),
    )

    assert response.status_code == 200, response.text
    assert status_of(db, building, people["owner12"]) == MemberStatus.LEFT
    assert booking(db, later).cancel_reason == CancelReason.TENANT_CHANGE
    assert windows(db, spot12) == []
    db.expire_all()
    assert residents_of(db.get_one(Spot, spot12.id)) == {newcomer.user_id}
    assert "tenant_change_cancelled" in kinds(client, people["booker"])
    # Sent right after the commit, not at the next tick.
    assert len(emails_to(channels, "owner12@example.org")) == 1
    assert audit(db, "member.left")[0]["reason"] == "replaced"


def test_the_leaver_hears_on_their_device_and_email_waits_for_the_last_try(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    channels: FakeChannels,
) -> None:
    owner7, owner12 = people["owner7"], people["owner12"]
    device = subscribe(client, owner7)
    leave(client, people["admin"], owner7)
    [message] = channels.push_service.to(device)
    assert message["title"] == "החשבון בשכנייה של Test building נותק"
    assert emails_to(channels, "owner7@example.org") == []

    # A device that fails for now gets two more tries before the email goes.
    broken = subscribe(client, owner12)
    channels.push_service.status[broken.endpoint] = 503
    leave(client, people["admin"], owner12)
    for _ in range(2):
        assert emails_to(channels, "owner12@example.org") == []
        clock.now += timedelta(minutes=5)
        tick(client)
    [email] = emails_to(channels, "owner12@example.org")
    assert email.subject == "החשבון בשכנייה של Test building נותק"
    [row] = [r for r in rows(db) if r.kind == "member_left" and r.recipient_id == owner12.user_id]
    assert row.delivery == {"push": "failed", "email": "sent", "tries": 3, "state": "done"}
