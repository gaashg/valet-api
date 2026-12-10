# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A person's own data: PATCH /api/me and GET /api/me/export (design review DR-12)."""

import json
from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import privacy
from app.models import AuditLog, Availability, Building, Profile, SecurityEvent, Spot
from app.models.enums import MemberRole, MemberStatus
from app.notify.messages import render
from app.privacy import PRIVACY_VERSION
from app.timeslots import Interval
from tests.auth_helpers import bearer
from tests.db.conftest import Clock, make_member, make_profile
from tests.db.notify_helpers import at, book, center, free, kinds, make_people
from tests.fake_channels import FakeChannels

pytestmark = pytest.mark.db


def patch(client: TestClient, user: Profile, **body: str):
    return client.patch("/api/me", json=body, headers=bearer(user.user_id, aal="aal2"))


def export(client: TestClient, user: Profile):
    return client.get("/api/me/export", headers=bearer(user.user_id, aal="aal2"))


def audit_rows(db: Session) -> list[AuditLog]:
    db.expire_all()
    return list(db.scalars(sa.select(AuditLog).where(AuditLog.action == "profile.update")))


# --- PATCH /api/me ----------------------------------------------------------------------


def test_a_name_and_phone_change_keeps_only_the_field_names(
    client: TestClient, db: Session, clock: Clock, resident: Profile
) -> None:
    response = patch(client, resident, full_name="  דנה לוי ", phone="054-765-4321")
    assert response.status_code == 204, response.text
    me = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert (me["full_name"], me["phone"]) == ("דנה לוי", "0547654321")
    [entry] = audit_rows(db)
    assert entry.change == {"fields": ["full_name", "phone"]}
    assert entry.actor_id == resident.user_id
    assert "דנה" not in json.dumps(entry.change, ensure_ascii=False)


def test_a_field_left_out_or_unchanged_stays(
    client: TestClient, db: Session, clock: Clock, resident: Profile
) -> None:
    assert patch(client, resident, phone="0547654321").status_code == 204
    assert patch(client, resident, phone="054 765 4321").status_code == 204  # the same
    assert patch(client, resident).status_code == 204
    db.expire_all()
    assert db.get_one(Profile, resident.user_id).full_name == "דנה כהן"
    assert [entry.change for entry in audit_rows(db)] == [{"fields": ["phone"]}]


@pytest.mark.parametrize("body", [{"full_name": "ד"}, {"full_name": "  "}, {"phone": "12ab"}])
def test_the_join_rules_apply(
    client: TestClient, clock: Clock, resident: Profile, body: dict[str, str]
) -> None:
    assert patch(client, resident, **body).status_code == 422


def test_a_name_change_tells_the_admins_where_active(
    client: TestClient,
    db: Session,
    clock: Clock,
    building: Building,
    spots: list[Spot],
    channels: FakeChannels,
) -> None:
    people = make_people(db, building, spots)
    other = Building(name="Other", join_code="other123")
    db.add(other)
    db.commit()
    stranger = make_profile(db, "other-admin@example.org", name="ועד אחר")
    make_member(db, other, stranger, role=MemberRole.BUILDING_ADMIN)
    make_member(db, other, people["booker"], status=MemberStatus.PENDING)

    assert patch(client, people["booker"], full_name="דנה לוי").status_code == 204

    item = center(client, people["admin"])["items"][0]
    assert item["kind"] == "member_renamed"
    assert (item["title"], item["body"]) == (
        "שינוי שם של דייר",
        "השם הקודם: דנה כהן. השם החדש: דנה לוי.",
    )
    assert kinds(client, stranger) == []  # pending there: that admin sees the new name
    assert kinds(client, people["booker"]) == []
    # The lock screen never gets a name.
    push = render("member_renamed", {"old": "דנה כהן", "name": "דנה לוי"}, ZoneInfo("UTC"), at(0))
    assert "דנה" not in push.title + push.body


def test_a_phone_change_tells_no_one(
    client: TestClient, db: Session, clock: Clock, building: Building, spots: list[Spot]
) -> None:
    people = make_people(db, building, spots)
    assert patch(client, people["booker"], phone="0547654321").status_code == 204
    assert kinds(client, people["admin"]) == []


def test_an_admin_renaming_isnt_told_about_it(
    client: TestClient, db: Session, clock: Clock, building: Building, spots: list[Spot]
) -> None:
    people = make_people(db, building, spots)
    assert patch(client, people["admin"], full_name="ועד הבית החדש").status_code == 204
    assert kinds(client, people["admin"]) == []


# --- GET /api/me/export -----------------------------------------------------------------


def test_the_export_holds_my_data_and_no_one_elses(
    client: TestClient, db: Session, clock: Clock, building: Building, spots: list[Spot]
) -> None:
    people = make_people(db, building, spots)
    owner, booker = people["owner7"], people["booker"]
    spot7 = spots[0]
    mine = Interval(at(8), at(14)).as_range()
    db.add(
        Availability(
            building_id=building.id, spot_id=spot7.id, period=mine, created_by=str(owner.user_id)
        )
    )
    db.commit()
    free(db, spot7, at(16), at(18))  # made by someone else
    book(client, booker, spot7, at(10), at(12))
    assert patch(client, owner, phone="0541112222").status_code == 204

    response = export(client, owner)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["profile"]["full_name"] == "נועה לוי"
    assert data["profile"]["phone"] == "0541112222"
    assert data["profile"]["email"] == "owner7@example.org"
    assert [(m["building"], m["role"], m["spots"]) for m in data["memberships"]] == [
        ("Test building", "resident", ["7"])
    ]
    assert [(w["spot"], w["start"], w["end"]) for w in data["windows"]] == [
        ("7", "2026-12-10T08:00:00Z", "2026-12-10T14:00:00Z")
    ]
    assert data["bookings"] == []  # bookings are the booker's
    assert [n["what"] for n in data["notifications"]] == ["spot_booked"]
    assert [a["what"] for a in data["audit"]] == ["profile.update"]

    text = response.text
    for other in (booker, people["owner12"], people["admin"]):
        assert other.full_name not in text
        assert str(other.user_id) not in text
        assert other.email not in text

    booked = export(client, booker).json()["bookings"]
    assert [(b["spot"], b["start"], b["status"]) for b in booked] == [
        ("7", "2026-12-10T10:00:00Z", "confirmed")
    ]
    assert owner.full_name not in export(client, booker).text


def test_three_exports_a_day_each_one_noticed(
    client: TestClient, db: Session, clock: Clock, resident: Profile, channels: FakeChannels
) -> None:
    for _ in range(3):
        assert export(client, resident).status_code == 200
    refused = export(client, resident)
    assert (refused.status_code, refused.json()["code"]) == (429, "RATE_LIMITED")

    db.expire_all()
    exports = db.scalars(
        sa.select(SecurityEvent.user_id).where(SecurityEvent.kind == "data_export")
    ).all()
    assert exports == [resident.user_id] * 3
    item = center(client, resident)["items"][0]
    assert (item["kind"], item["title"]) == ("data_exported", "המידע שלך הורד מהחשבון")
    assert item["body"] == "אם זה לא היה ביוזמתך, כדאי להחליף סיסמה ולפנות לוועד."
    # No push or Telegram here, so it goes by email.
    subjects = [email.subject for to, email in channels.mailer.sent if to == resident.email]
    assert subjects == ["המידע שלך הורד מהחשבון בשכנייה"] * 3


# --- PUT /api/me/consent (design review DR-16) --------------------------------------------


def consent(client: TestClient, user: Profile, version: int | None, adult: bool):
    body = {"adult": adult} | ({} if version is None else {"privacy_version": version})
    return client.put("/api/me/consent", json=body, headers=bearer(user.user_id))


def never_agreed(db: Session, profile: Profile) -> None:
    profile.privacy_version = None
    db.commit()


def test_the_consent_is_recorded_with_its_version_and_time(
    client: TestClient, db: Session, clock: Clock, resident: Profile
) -> None:
    never_agreed(db, resident)
    me = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert (me["privacy_version"], me["adult_confirmed"]) == (None, False)
    assert me["privacy_current"] == PRIVACY_VERSION == 1

    assert consent(client, resident, 1, adult=True).status_code == 204
    me = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert (me["privacy_version"], me["adult_confirmed"]) == (1, True)
    db.expire_all()
    stored = db.get_one(Profile, resident.user_id)
    assert stored.privacy_accepted_at == stored.adult_confirmed_at
    assert stored.privacy_accepted_at.astimezone(UTC) == clock.now

    profile = export(client, resident).json()["profile"]
    assert profile["privacy_version"] == 1
    assert profile["privacy_accepted_at"] == profile["adult_confirmed_at"] == "2026-12-10T06:00:00Z"


def test_the_age_is_required_the_first_time_only(
    client: TestClient,
    db: Session,
    clock: Clock,
    resident: Profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    never_agreed(db, resident)
    answer = consent(client, resident, 1, adult=False)
    assert answer.status_code == 422
    assert answer.json()["code"] == "ADULT_REQUIRED"
    db.expire_all()
    assert db.get_one(Profile, resident.user_id).privacy_version is None

    assert consent(client, resident, 1, adult=True).status_code == 204
    first = clock.now
    clock.now += timedelta(minutes=30)
    # A newer policy: the age stays as it was confirmed.
    monkeypatch.setattr(privacy, "PRIVACY_VERSION", 2)
    assert consent(client, resident, 2, adult=False).status_code == 204
    db.expire_all()
    stored = db.get_one(Profile, resident.user_id)
    assert stored.privacy_version == 2
    assert stored.adult_confirmed_at.astimezone(UTC) == first
    assert stored.privacy_accepted_at.astimezone(UTC) == clock.now


def test_a_screen_that_showed_another_version_is_refused(
    client: TestClient,
    db: Session,
    clock: Clock,
    resident: Profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server holds the version (open issue 29). An app older than the server showed
    an older text: agreeing to it is refused, and nothing changes."""
    monkeypatch.setattr(privacy, "PRIVACY_VERSION", 2)
    for shown in (1, 3):
        answer = consent(client, resident, shown, adult=True)
        assert (answer.status_code, answer.json()["code"]) == (409, "PRIVACY_CHANGED")
    db.expire_all()
    assert db.get_one(Profile, resident.user_id).privacy_version == 1

    # With no version sent, the server records its own.
    assert consent(client, resident, None, adult=True).status_code == 204
    db.expire_all()
    stored = db.get_one(Profile, resident.user_id)
    assert (stored.privacy_version, stored.privacy_accepted_at.astimezone(UTC)) == (2, clock.now)


def test_a_member_is_refused_until_they_agree_to_the_current_policy(
    client: TestClient,
    db: Session,
    clock: Clock,
    building: Building,
    resident: Profile,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open issue 29 (design review DR-16): a new policy binds before more of a member's
    data is used. Reading the profile, agreeing, the export and the building code check
    (signup asks for consent in the step after it) stay open, as do logout, the other auth
    routes and deleting the account, which take no consented caller."""
    make_member(db, building, resident)
    admin = make_profile(db, "avi@example.org", "אבי מזרחי")
    make_member(db, building, admin, role=MemberRole.BUILDING_ADMIN)
    system = make_profile(db, "sys@example.org", "מנהלת מערכת")
    system.is_system_admin = True
    db.commit()
    monkeypatch.setattr(privacy, "PRIVACY_VERSION", 2)

    me = client.get("/api/me", headers=bearer(resident.user_id)).json()
    assert (me["privacy_version"], me["privacy_current"]) == (1, 2)
    refused = [
        (resident, "GET", "/api/bookings", None),
        (resident, "GET", "/api/notifications", None),
        (resident, "PUT", "/api/me/theme", {"theme": "toy"}),
        (resident, "PATCH", "/api/me", {"full_name": "דנה לוי"}),
        (resident, "POST", "/api/join", {"join_code": building.join_code, "spots": []}),
        (admin, "GET", "/api/admin/dashboard", None),
        (system, "GET", "/api/system/settings", None),
    ]
    for who, method, path, body in refused:
        answer = client.request(method, path, json=body, headers=bearer(who.user_id, aal="aal2"))
        assert (answer.status_code, answer.json()["code"]) == (403, "CONSENT_REQUIRED"), path

    headers = bearer(resident.user_id)
    assert client.get("/api/me/export", headers=headers).status_code == 200
    check = client.post("/api/join/check", json={"join_code": building.join_code}, headers=headers)
    assert check.status_code == 200

    for who in (resident, admin, system):
        assert consent(client, who, 2, adult=True).status_code == 204
    for who, method, path, body in refused:
        if path == "/api/join":
            continue  # already a member: a different answer, not this rule's
        answer = client.request(method, path, json=body, headers=bearer(who.user_id, aal="aal2"))
        assert answer.status_code in (200, 204), (path, answer.text)


@pytest.mark.parametrize("version", [0, -1, 1001])
def test_a_version_out_of_range_is_refused(
    client: TestClient, clock: Clock, resident: Profile, version: int
) -> None:
    assert consent(client, resident, version, adult=True).status_code == 422
