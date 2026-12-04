# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Reasons a resident or an admin may choose when cancelling someone else's booking."""

from typing import Literal

from app.models.enums import CancelReason

ChosenReason = Literal[
    CancelReason.OWNER_NEEDS_SPOT,
    CancelReason.MAINTENANCE,
    CancelReason.OTHER,
]
