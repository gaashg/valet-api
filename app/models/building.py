# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Buildings, their settings, system-wide settings and parking-lot maps (design 5.1, 7.1)."""

import uuid
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, now_column, uuid_pk

HOUR_MINUTE = r"^([01]\d|2[0-3]):[0-5]\d$"


class BuildingSettings(BaseModel):
    """Per-building settings, stored in ``buildings.settings`` (design 7.1).

    The column stores only the values an admin changed. Anything missing takes the
    default below, so a new setting needs no data migration. The upper bounds only
    stop typing mistakes.
    """

    model_config = ConfigDict(extra="ignore")

    max_booking_minutes: int = Field(default=12 * 60, ge=10, le=7 * 24 * 60, multiple_of=10)
    # 3 days, the owner's choice in design review DR-1 (open issue 20); 14 before.
    max_days_ahead: int = Field(default=3, ge=1, le=90)
    max_future_bookings: int = Field(default=4, ge=1, le=50)
    # How many spots one invite may give (the owner, 2026-12-14). Never more than 10, the
    # most spots any request may name (MAX_SPOTS_PER_REQUEST in app/services/members.py).
    max_spots_per_invite: int = Field(default=5, ge=1, le=10)
    # In steps of 5 minutes, so the 5-minute tick can keep them (design review DR-18).
    reminder_minutes_before_end: int = Field(default=15, ge=0, le=120, multiple_of=5)
    overstay_grace_minutes: int = Field(default=10, ge=0, le=120, multiple_of=5)
    # Default window for receiving parking requests, copied to each new resident's profile.
    request_hours_start: str = Field(default="07:00", pattern=HOUR_MINUTE)
    request_hours_end: str = Field(default="22:00", pattern=HOUR_MINUTE)
    # A guest link stays valid until all its spots are released, or this long after the
    # last booking in it ends.
    guest_pass_minutes_after_end: int = Field(default=30, ge=0, le=24 * 60)
    # Committee text for guests (address, garage entrance). Never a gate code.
    guest_arrival_instructions: str = Field(default="", max_length=1000)
    # The address the guest page's Waze and Google Maps buttons navigate to. Empty: no
    # buttons.
    guest_address: str = Field(default="", max_length=300)
    # Retention: a floor so a building can't erase what a dispute needs, and a ceiling so
    # nothing is kept for years (design review DR-4).
    retention_bookings_days: int = Field(default=90, ge=30, le=180)
    retention_requests_days: int = Field(default=30, ge=7, le=90)
    retention_notifications_days: int = Field(default=14, ge=7, le=30)
    retention_guest_passes_days: int = Field(default=7, ge=1, le=30)

    @model_validator(mode="after")
    def _request_hours_in_order(self) -> "BuildingSettings":
        if self.request_hours_start >= self.request_hours_end:
            raise ValueError("request_hours_end must be after request_hours_start")
        return self


class SystemOnlySettings(BaseModel):
    """Values only the system admin sets, in ``system_settings``. A building has no say."""

    # The audit log is how a building's admins are held to account, so they can't shorten
    # it (design review DR-4).
    retention_audit_log_months: int = Field(default=12, ge=12, le=24)


# Retention times the system admin may set for every building (design 7.1). The keys are
# the same in ``system_settings``.
BUILDING_RETENTION_KEYS = (
    "retention_bookings_days",
    "retention_requests_days",
    "retention_notifications_days",
    "retention_guest_passes_days",
)
RETENTION_KEYS = (*BUILDING_RETENTION_KEYS, "retention_audit_log_months")
NOT_SET = -1


class Building(Base):
    __tablename__ = "buildings"

    id: Mapped[uuid.UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(sa.String(200))
    join_code: Mapped[str] = mapped_column(sa.String(32), unique=True)
    timezone: Mapped[str] = mapped_column(sa.String(64), server_default="Asia/Jerusalem")
    settings: Mapped[dict[str, Any]] = mapped_column(server_default=sa.text("'{}'::jsonb"))
    created_at: Mapped[datetime] = now_column()
    # When a building admin first saved the name. Until then the name is the system
    # admin's working name, and the admin area asks for it first (2026-12-11).
    named_at: Mapped[datetime | None]

    def building_settings(self) -> BuildingSettings:
        """This building's values over the code defaults. It ignores the system admin's
        global values: for those too, use ``app.services.settings.effective_settings``
        (today only the retention keys can be global)."""
        return BuildingSettings.model_validate(self.settings or {})


class SystemSetting(Base):
    """A system-wide value set by the system admin; -1 means "not set, use the building's"."""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    # Big: "sessions_ended_at" holds Unix seconds, past 2038 too (DR-8).
    value: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("-1"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("profiles.user_id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = now_column()


class ParkingMap(Base):
    """One floor plan image per floor, in private storage (module 1)."""

    __tablename__ = "parking_maps"
    __table_args__ = (sa.UniqueConstraint("building_id", "floor"),)

    id: Mapped[uuid.UUID] = uuid_pk()
    building_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("buildings.id", ondelete="CASCADE")
    )
    floor: Mapped[str] = mapped_column(sa.String(16))
    image_path: Mapped[str] = mapped_column(sa.Text)
    width: Mapped[int]
    height: Mapped[int]
    created_at: Mapped[datetime] = now_column()
