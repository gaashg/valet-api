"""Reasons a resident or an admin may choose when cancelling someone else's booking."""

from typing import Literal

from app.models.enums import CancelReason

ChosenReason = Literal[
    CancelReason.OWNER_NEEDS_SPOT,
    CancelReason.MAINTENANCE,
    CancelReason.OTHER,
]
