# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Encrypted columns at rest, and building settings defaults (design 5.4, 7.1)."""

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models import Building, BuildingSettings, Profile, Spot, SystemOnlySettings
from app.security.field_crypto import FieldCipher
from tests.db.conftest import make_profile

pytestmark = pytest.mark.db


def raw(db: Session, sql: str, **params: object) -> sa.Row:
    return db.execute(sa.text(sql), params).one()


def test_profile_fields_are_encrypted_at_rest(db: Session) -> None:
    profile = make_profile(db, "Dana@Example.org", name="דנה כהן")

    row = raw(
        db,
        "SELECT full_name_enc, phone_enc, email_enc, email_hash FROM profiles WHERE user_id = :id",
        id=profile.user_id,
    )
    stored = b"".join(bytes(value) for value in row)
    for plaintext in ("דנה כהן", "541234567", "dana@example.org", "Dana@Example.org"):
        assert plaintext.encode() not in stored
    assert FieldCipher.key_version(bytes(row.full_name_enc)) == 1

    db.expunge_all()
    loaded = db.get(Profile, profile.user_id)
    assert loaded is not None
    assert (loaded.full_name, loaded.phone, loaded.email) == (
        "דנה כהן",
        "+972541234567",
        "Dana@Example.org",
    )


def test_profile_found_by_email_hash(db: Session) -> None:
    from app.security.runtime import get_email_hasher

    profile = make_profile(db, "dana@example.org")
    candidates = get_email_hasher().candidates("  DANA@example.org ")
    found = db.scalars(sa.select(Profile).where(Profile.email_hash.in_(candidates))).one()
    assert found.user_id == profile.user_id


def test_encrypted_value_cannot_be_moved_to_another_column(db: Session) -> None:
    """Copying a phone ciphertext into the name column does not reveal it as a name."""
    profile = make_profile(db, "dana@example.org")
    db.execute(
        sa.text("UPDATE profiles SET full_name_enc = phone_enc WHERE user_id = :id"),
        {"id": profile.user_id},
    )
    db.commit()
    db.expunge_all()
    with pytest.raises(Exception, match="authentication"):
        db.get(Profile, profile.user_id)


def test_spot_residents_are_encrypted(db: Session, building: Building) -> None:
    user_id = "6f1c1f1e-0000-4000-8000-000000000001"
    spot = Spot(building_id=building.id, number="12", assigned_residents=[user_id])
    db.add(spot)
    db.commit()

    stored = raw(db, "SELECT assigned_residents_enc FROM spots WHERE id = :id", id=spot.id)[0]
    assert user_id.encode() not in bytes(stored)
    db.expunge_all()
    assert db.get(Spot, spot.id).assigned_residents == [user_id]  # type: ignore[union-attr]


def test_building_settings_defaults_follow_design(db: Session, building: Building) -> None:
    settings = building.building_settings()
    assert settings.max_booking_minutes == 12 * 60
    assert settings.max_days_ahead == 14
    assert settings.max_future_bookings == 4
    assert settings.reminder_minutes_before_end == 15
    assert settings.overstay_grace_minutes == 10
    assert (settings.request_hours_start, settings.request_hours_end) == ("07:00", "22:00")
    assert settings.retention_bookings_days == 90
    # Only the system admin sets the audit log's retention (DR-4).
    assert "retention_audit_log_months" not in settings.model_dump()
    assert SystemOnlySettings().retention_audit_log_months == 12


def test_building_settings_store_only_overrides(db: Session, building: Building) -> None:
    building.settings = {"max_days_ahead": 7}
    db.commit()
    db.expunge_all()
    loaded = db.get(Building, building.id)
    assert loaded is not None
    assert loaded.building_settings().max_days_ahead == 7
    assert loaded.building_settings().max_booking_minutes == 12 * 60
    assert BuildingSettings().max_days_ahead == 14
