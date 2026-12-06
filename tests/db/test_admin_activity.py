# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The building admin's messages to residents and the audit log (design 7.2 items 6-7,
10.2, screens 18 and 23).

The clock starts at 06:00 UTC (08:00 in Israel). Spot 7 belongs to owner7, spot 12 to
owner12 and spot 15 to the booker. The admin has no spot.
"""

import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import AuditLog, Building, Notification, Profile, Spot
from app.models.enums import MemberStatus
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import center, kinds, make_people, rows, subscribe, tick
from tests.fake_channels import FakeChannels

pytestmark = pytest.mark.db

TEXT = "שטיפת חניות ביום ב׳ בין 08:00 ל-12:00"


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot], clock: Clock) -> dict[str, Profile]:
    return make_people(db, building, spots)


def send(client: TestClient, sender: Profile, status: int = 200, **body) -> dict:
    response = client.post(
        "/api/admin/messages", json=body, headers=bearer(sender.user_id, aal="aal2")
    )
    assert response.status_code == status, response.text
    return response.json()


# --- messages --------------------------------------------------------------------------


def test_a_message_to_the_building_reaches_every_active_resident(
    client: TestClient,
    db: Session,
    people: dict,
    building: Building,
    channels: FakeChannels,
) -> None:
    device = subscribe(client, people["owner7"])
    away = make_profile(db, "away@example.org", name="מושעה")
    make_member(db, building, away, status=MemberStatus.SUSPENDED)

    assert send(client, people["admin"], text=f"  {TEXT}  ") == {"sent_to": 3}

    for key in ("owner7", "owner12", "booker"):
        [item] = center(client, people[key])["items"]
        assert (item["kind"], item["title"], item["body"]) == (
            "building_message",
            "הודעה מהוועד",
            TEXT,
        )
    assert kinds(client, people["admin"]) == []  # not to the sender
    assert (
        db.scalars(sa.select(Notification).where(Notification.recipient_id == away.user_id)).all()
        == []
    )
    # On the device for owner7; by email for the two without one.
    [pushed] = channels.push_service.to(device)
    assert pushed["title"] == "הודעה מהוועד"
    sent = {to: email for to, email in channels.mailer.sent}
    assert set(sent) == {"owner12@example.org", "booker@example.org"}
    email = sent["booker@example.org"]
    assert email.subject == "הודעה מהוועד של Test building"
    # Only a notice and a link: the admin's text stays in the app (design review DR-3).
    assert TEXT not in email.text and TEXT not in email.html
    assert "/notifications" in email.text
    # The log says a message went out, not what it said.
    [entry] = db.scalars(sa.select(AuditLog).where(AuditLog.action == "message.send")).all()
    assert entry.change == {"to": "all", "count": 3}


def test_a_message_to_one_resident(
    client: TestClient, db: Session, people: dict, building: Building
) -> None:
    assert send(client, people["admin"], text=TEXT, user_id=str(people["booker"].user_id)) == {
        "sent_to": 1
    }
    assert kinds(client, people["booker"]) == ["building_message"]
    assert kinds(client, people["owner7"]) == []

    gone = make_profile(db, "gone@example.org")
    make_member(db, building, gone, status=MemberStatus.LEFT)
    for user_id in (gone.user_id, uuid.uuid4()):
        body = send(client, people["admin"], 404, text=TEXT, user_id=str(user_id))
        assert body["code"] == "MEMBER_NOT_FOUND"


def test_message_rules(client: TestClient, people: dict) -> None:
    for text in ("", "   ", "א" * 501):
        send(client, people["admin"], 422, text=text)
    # A resident can't send one.
    response = client.post(
        "/api/admin/messages", json={"text": TEXT}, headers=bearer(people["owner7"].user_id)
    )
    assert response.status_code == 403
    # Three to the whole building a day; one person at a time is always possible.
    for _ in range(3):
        send(client, people["admin"], text=TEXT)
    assert send(client, people["admin"], 429, text=TEXT)["code"] == "TOO_MANY_MESSAGES"
    # Ten a day to one resident (CR-21); another resident can still get one.
    booker = str(people["booker"].user_id)
    for _ in range(10):
        send(client, people["admin"], text=TEXT, user_id=booker)
    assert send(client, people["admin"], 429, text=TEXT, user_id=booker)["code"] == (
        "TOO_MANY_MESSAGES"
    )
    send(client, people["admin"], text=TEXT, user_id=str(people["owner7"].user_id))


def test_a_big_building_hears_the_rest_from_the_tick(
    client: TestClient, db: Session, people: dict, building: Building
) -> None:
    for n in range(25):
        make_member(db, building, make_profile(db, f"r{n}@example.org"))
    assert send(client, people["admin"], text=TEXT) == {"sent_to": 28}
    waiting = [r for r in rows(db) if r.delivery == {}]
    assert len(waiting) == 8
    assert tick(client)["notifications_sent"] == 8


# --- the audit log ---------------------------------------------------------------------


def test_the_log_shows_names_and_safe_details_newest_first(
    client: TestClient, db: Session, people: dict, building: Building, spots: list[Spot]
) -> None:
    admin = bearer(people["admin"].user_id, aal="aal2")
    newcomer = make_profile(db, "new@example.org", name="רון שלום")
    make_member(db, building, newcomer, status=MemberStatus.PENDING)
    assert (
        client.post(f"/api/admin/members/{newcomer.user_id}/approve", headers=admin).status_code
        == 204
    )
    response = client.put(
        f"/api/admin/spots/{spots[0].id}/residents",
        json={"user_ids": [str(newcomer.user_id)]},
        headers=admin,
    )
    assert response.status_code == 200, response.text
    send(client, people["admin"], text=TEXT)
    # Another building's entries never show.
    other = Building(name="Other", join_code="other123")
    db.add(other)
    db.commit()
    db.add(AuditLog(building_id=other.id, action="member.left", entity="role"))
    db.commit()

    body = client.get("/api/admin/audit", headers=admin).json()
    items = body["items"]
    assert [i["action"] for i in items] == ["message.send", "spot.residents", "member.approve"]
    message, residents, approve = items
    assert message["details"] == {"to": "all", "count": 4}
    assert TEXT not in str(body)
    assert residents["details"] == {"added": ["רון שלום"], "removed": ["נועה לוי"]}
    assert (approve["actor"], approve["subject"], approve["by_system"]) == (
        "ועד הבית",
        "רון שלום",
        False,
    )
    assert body["next_before"] is None

    page = client.get("/api/admin/audit?limit=2", headers=admin).json()
    assert len(page["items"]) == 2
    older = client.get(f"/api/admin/audit?before={page['next_before']}", headers=admin).json()
    assert [i["action"] for i in older["items"]] == ["member.approve"]


def test_only_the_building_admin_reads_the_log(client: TestClient, people: dict) -> None:
    response = client.get("/api/admin/audit", headers=bearer(people["owner7"].user_id))
    assert response.status_code == 403
    response = client.get("/api/admin/audit", headers=bearer(people["admin"].user_id, aal="aal1"))
    assert response.status_code == 403
