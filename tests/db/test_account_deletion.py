# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Deleting my account from the profile (design 6.6 item 3, 14.2).

The clock starts at 06:00 UTC. Spot 7 belongs to owner7, spot 12 to owner12 and spot 15
to the booker. The admin has no spot.
"""

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.models import AuditLog, Booking, Building, Notification, Profile, Role, Spot
from app.models.enums import BookingStatus, MemberStatus
from app.services.spots import residents_of
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import at, book, free, iso, kinds, make_people, tick
from tests.fake_gotrue import FakeGoTrue, FakeUser

pytestmark = pytest.mark.db


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


@pytest.fixture
def people(
    db: Session, building: Building, spots: list[Spot], clock: Clock, gotrue: FakeGoTrue
) -> dict[str, Profile]:
    people = make_people(db, building, spots)
    for profile in people.values():
        key = str(profile.user_id)
        gotrue.users[key] = FakeUser(key, "alias@test.invalid", "x" * 10, confirmed=True)
    return people


def delete(client: TestClient, user: Profile, **kw: str):
    return client.delete("/api/me", headers=bearer(user.user_id, **kw))


def test_deleting_my_account(
    client: TestClient,
    clock: Clock,
    db: Session,
    people: dict,
    building: Building,
    spots: list[Spot],
    gotrue: FakeGoTrue,
) -> None:
    spot7, spot12, _ = spots
    owner7, booker = people["owner7"], people["booker"]
    # A past booking owner7 made, a booking on owner7's spot later today, and a request.
    free(db, spot12, at(6), at(14))
    past = book(client, owner7, spot12, at(6), at(7))
    clock.now = at(7.5)
    tick(client)
    free(db, spot7, at(10), at(12))
    later = book(client, booker, spot7, at(10), at(12))
    response = client.post(
        "/api/requests",
        json={"start": iso(at(34)), "end": iso(at(36)), "quantity": 1},
        headers=bearer(owner7.user_id),
    )
    assert response.status_code == 200, response.text

    user_id = owner7.user_id
    past_status = db.get_one(Booking, past).status
    assert delete(client, owner7).status_code == 204

    db.expire_all()
    assert db.get(Profile, user_id) is None
    assert db.scalars(sa.select(Role).where(Role.user_id == user_id)).all() == []
    assert (
        db.scalars(sa.select(Notification).where(Notification.recipient_id == user_id)).all() == []
    )
    assert str(user_id) not in gotrue.users
    # The past booking stays, with no link to the person, until its retention time ends.
    old = db.get_one(Booking, past)
    assert old.user_id is None
    assert old.status == past_status  # it has started, so it ends as usual
    # The booking on their spot ends, and the booker hears why.
    assert db.get_one(Booking, later).status == BookingStatus.CANCELLED
    assert "tenant_change_cancelled" in kinds(client, booker)
    # The spot has no resident now.
    db.refresh(spot7)
    assert residents_of(spot7) == set()

    [left] = db.scalars(sa.select(AuditLog).where(AuditLog.action == "member.left")).all()
    assert left.actor_id == user_id
    assert left.change is not None and left.change["reason"] == "deleted"
    [deleted] = db.scalars(sa.select(AuditLog).where(AuditLog.action == "account.deleted")).all()
    assert deleted.change == {"buildings": 1}


def test_the_session_stops_working(client: TestClient, people: dict) -> None:
    owner7 = people["owner7"]
    assert delete(client, owner7).status_code == 204
    me = client.get("/api/me", headers=bearer(owner7.user_id))
    assert me.status_code == 401
    assert delete(client, owner7).status_code == 401


@pytest.mark.parametrize("status", [MemberStatus.PENDING, MemberStatus.SUSPENDED])
def test_allowed_in_every_status(
    client: TestClient, db: Session, building: Building, gotrue: FakeGoTrue, status: MemberStatus
) -> None:
    person = make_profile(db, "new@example.org")
    make_member(db, building, person, status=status)
    assert delete(client, person).status_code == 204
    assert db.scalar(sa.select(sa.func.count()).select_from(Role)) == 0


def test_an_account_with_no_building(client: TestClient, db: Session, gotrue: FakeGoTrue) -> None:
    person = make_profile(db, "new@example.org")
    user_id = person.user_id
    assert delete(client, person).status_code == 204
    db.expire_all()
    assert db.get(Profile, user_id) is None


def test_a_building_admin_needs_two_factor(
    client: TestClient, db: Session, people: dict, gotrue: FakeGoTrue
) -> None:
    admin = people["admin"]
    refused = delete(client, admin)
    assert refused.status_code == 403
    assert refused.json()["code"] == "MFA_REQUIRED"
    assert delete(client, admin, aal="aal2").status_code == 204


def test_the_system_admin_moves_the_flag_first(
    client: TestClient, db: Session, people: dict, gotrue: FakeGoTrue
) -> None:
    owner7 = people["owner7"]
    owner7.is_system_admin = True
    db.commit()
    refused = delete(client, owner7, aal="aal2")
    assert refused.status_code == 409
    assert refused.json()["code"] == "SYSTEM_ADMIN_ACCOUNT"
    db.expire_all()
    assert db.get(Profile, owner7.user_id) is not None
    assert gotrue.calls == []


def test_nothing_changes_when_supabase_is_down(
    client: TestClient, db: Session, people: dict, building: Building, gotrue: FakeGoTrue
) -> None:
    owner7 = people["owner7"]
    gotrue.down = True
    response = delete(client, owner7)
    assert response.status_code == 503
    assert response.json()["code"] == "SERVICE_UNAVAILABLE"
    db.expire_all()
    assert db.get(Profile, owner7.user_id) is not None
    role = db.scalars(sa.select(Role).where(Role.user_id == owner7.user_id)).one()
    assert role.status == MemberStatus.ACTIVE
    assert db.scalars(sa.select(AuditLog)).all() == []


def test_an_auth_user_already_gone_is_fine(
    client: TestClient, db: Session, people: dict, gotrue: FakeGoTrue
) -> None:
    user_id = people["owner7"].user_id
    gotrue.fail[f"/admin/users/{user_id}"] = (404, {"error_code": "user_not_found"})
    assert delete(client, people["owner7"]).status_code == 204
    db.expire_all()
    assert db.get(Profile, user_id) is None
