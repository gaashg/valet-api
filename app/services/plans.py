# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Floor plans with booked spots marked: the guest page and the booking confirmation
(design 7.6 item 5, 7.10 item 4).

Only the spots of the bookings shown carry their number. Every other spot is an outline,
with no number and nothing about who parks there.
"""

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Booking, Building, ParkingMap, Spot
from app.services.bookings import is_open


@dataclass(frozen=True)
class PlanSpot:
    polygon: list[tuple[float, float]]
    booking_id: uuid.UUID | None = None  # set only for the spots of the bookings shown
    number: str | None = None


@dataclass(frozen=True)
class Plan:
    floor: str
    image_path: str
    width: int
    height: int
    spots: list[PlanSpot]


def plans_of(db: Session, rows: list[tuple[Booking, Spot]]) -> list[Plan]:
    """The plan of each floor with a spot of these bookings, in floor order."""
    map_ids = {spot.map_id for _, spot in rows if spot.map_id and spot.map_polygon}
    if not map_ids:
        return []
    mine = {spot.id: booking.id for booking, spot in rows}
    plans = []
    for parking_map in db.scalars(
        sa.select(ParkingMap).where(ParkingMap.id.in_(map_ids)).order_by(ParkingMap.floor)
    ):
        spots = []
        for spot in db.scalars(sa.select(Spot).where(Spot.map_id == parking_map.id)):
            if not spot.map_polygon:
                continue
            polygon = [(float(x), float(y)) for x, y in spot.map_polygon]
            if spot.id in mine:
                spots.append(PlanSpot(polygon, mine[spot.id], spot.number))
            elif spot.is_active:
                spots.append(PlanSpot(polygon))
        plans.append(
            Plan(
                parking_map.floor,
                parking_map.image_path,
                parking_map.width,
                parking_map.height,
                spots,
            )
        )
    return plans


def my_booking_plans(
    db: Session, building: Building, user_id: uuid.UUID, booking_ids: list[uuid.UUID]
) -> list[Plan]:
    """The plan of each floor with one of the caller's open bookings (design 7.6 item 5).

    Every id must be the caller's booking in this building; any other answers 404, the
    same as one that doesn't exist. Bookings that have ended or were cancelled are left
    off the plan.
    """
    ids = set(booking_ids)
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(
            Booking.id.in_(ids),
            Booking.building_id == building.id,
            Booking.user_id == user_id,
        )
    ).all()
    if len(rows) != len(ids):
        raise ApiError(404, "BOOKING_NOT_FOUND")
    return plans_of(db, [(booking, spot) for booking, spot in rows if is_open(booking)])
