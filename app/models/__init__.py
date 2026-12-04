"""All tables. Importing this package registers every model on ``Base.metadata``."""

from app.db.base import Base
from app.models.activity import AuditLog, Notification
from app.models.building import (
    NOT_SET,
    RETENTION_KEYS,
    Building,
    BuildingSettings,
    ParkingMap,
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
from app.models.people import Invite, Profile, Role

__all__ = [
    "BOOKING_EXCLUSION_NAME",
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
    "GuestPass",
    "Invite",
    "Notification",
    "ParkingMap",
    "Profile",
    "Role",
    "Spot",
    "SystemSetting",
]
