# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""All tables. Importing this package registers every model on ``Base.metadata``."""

from app.db.base import Base
from app.models.activity import (
    AuditLog,
    DeletionJournal,
    Notification,
    RateHit,
    SecurityEvent,
)
from app.models.building import (
    BUILDING_RETENTION_KEYS,
    NOT_SET,
    RETENTION_KEYS,
    Building,
    BuildingSettings,
    ParkingMap,
    SystemOnlySettings,
    SystemSetting,
)
from app.models.parking import (
    BOOKING_EXCLUSION_NAME,
    Availability,
    AvailabilityRule,
    Booking,
    BuildingRequest,
    GuestPass,
    Spot,
)
from app.models.people import Invite, JoinRequest, Profile, Role

__all__ = [
    "BOOKING_EXCLUSION_NAME",
    "BUILDING_RETENTION_KEYS",
    "NOT_SET",
    "RETENTION_KEYS",
    "AuditLog",
    "Availability",
    "AvailabilityRule",
    "Base",
    "Booking",
    "Building",
    "BuildingRequest",
    "BuildingSettings",
    "DeletionJournal",
    "GuestPass",
    "Invite",
    "JoinRequest",
    "Notification",
    "ParkingMap",
    "Profile",
    "RateHit",
    "Role",
    "SecurityEvent",
    "Spot",
    "SystemOnlySettings",
    "SystemSetting",
]
