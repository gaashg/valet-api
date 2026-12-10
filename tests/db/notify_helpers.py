# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Helpers for tests that follow notifications through the API.

The clock starts on Thursday 10 December 2026 at 06:00 UTC, which is 08:00 in Israel.
``make_people`` gives spot 7 to owner7, spot 12 to owner12 and spot 15 to the booker,
plus a building admin without a spot. The helpers sign with two-factor (aal2), because an
admin needs it on every route (open issue 16).
"""

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Availability, Building, Notification, Profile, Spot
from app.models.enums import MemberRole
from app.services.spots import assign
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import LONG_AGO, make_member, make_profile
from tests.fake_channels import FakeDevice

SECRET = "test-internal-route-secret-0123456789abcdef"
TICK = {"X-Internal-Secret": SECRET}


def at(hour: float) -> datetime:
    return datetime(2026, 12, 10, tzinfo=UTC) + timedelta(hours=hour)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_people(db: Session, building: Building, spots: list[Spot]) -> dict[str, Profile]:
    names = {"owner7": "נועה לוי", "owner12": "אבי מזרחי", "booker": "דנה כהן"}
    people = {}
    for (key, name), spot in zip(names.items(), spots, strict=True):
        profile = make_profile(db, f"{key}@example.org", name=name)
        make_member(db, building, profile)
        assign(spot, profile.user_id, LONG_AGO)
        people[key] = profile
    admin = make_profile(db, "admin@example.org", name="ועד הבית")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    people["admin"] = admin
    db.commit()
    return people


def free(db: Session, spot: Spot, start: datetime, end: datetime) -> None:
    period = Interval(start, end).as_range()
    db.add(
        Availability(building_id=spot.building_id, spot_id=spot.id, period=period, created_by="t")
    )
    db.commit()


def book(client: TestClient, user: Profile, spot: Spot, start: datetime, end: datetime, **extra):
    body = {"start": iso(start), "end": iso(end), "quantity": 1, "spot_ids": [str(spot.id)]}
    response = client.post(
        "/api/bookings", json=body | extra, headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == 200, response.text
    return response.json()["bookings"][0]["id"]


def subscribe(client: TestClient, user: Profile) -> FakeDevice:
    device = FakeDevice()
    response = client.post(
        "/api/profile/push", json=device.subscription(), headers=bearer(user.user_id, aal="aal2")
    )
    assert response.status_code == 200, response.text
    return device


def connect_telegram(db: Session, user: Profile, chat_id: str) -> None:
    profile = db.get_one(Profile, user.user_id)
    profile.telegram_chat_id = chat_id
    db.commit()


def center(client: TestClient, user: Profile) -> dict:
    response = client.get("/api/notifications", headers=bearer(user.user_id, aal="aal2"))
    assert response.status_code == 200, response.text
    return response.json()


def kinds(client: TestClient, user: Profile) -> list[str]:
    return [item["kind"] for item in center(client, user)["items"]]


def rows(db: Session) -> list[Notification]:
    db.expire_all()
    return list(db.scalars(sa.select(Notification).order_by(Notification.created_at)))


def tick(client: TestClient) -> dict[str, int]:
    response = client.post("/api/internal/tick", headers=TICK)
    assert response.status_code == 200, response.text
    return response.json()
