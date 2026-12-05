# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building admin: spots and who is assigned to them (design 7.2, item 2; 9.1)."""

import uuid
from datetime import datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session

from app.auth.access import BuildingAdmin, DbSession
from app.errors import error_responses
from app.models import Profile, Role, Spot
from app.models.enums import MemberStatus
from app.services import deactivation, notifications
from app.services import spots as spot_service
from app.services.members import MAX_SPOTS_PER_REQUEST
from app.services.spots import ImportProblem, SpotFields, building_spots, residents_of
from app.timeslots import Now

router = APIRouter(prefix="/admin/spots", tags=["admin"])

SEND_NOW = 20  # notices sent within the request; the tick sends the rest

SpotNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]
Floor = Annotated[str, StringConstraints(strip_whitespace=True, max_length=16)]
Entrance = Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)]
Notes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class SpotResidentOut(BaseModel):
    user_id: uuid.UUID
    full_name: str | None
    status: MemberStatus


class AdminSpotOut(BaseModel):
    id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    notes: str | None
    is_active: bool
    residents: list[SpotResidentOut]
    map_id: uuid.UUID | None  # set when the spot is marked on a floor plan
    # Bookings on the spot that haven't started: what turning it off would cancel.
    future_bookings: int


def _residents(db: Session, building_id: uuid.UUID, spots: list[Spot]):
    """Names and statuses of everyone assigned to these spots, by user id."""
    ids = set().union(*(residents_of(spot) for spot in spots)) if spots else set()
    rows = db.execute(
        sa.select(Role.user_id, Role.status, Profile)
        .join(Profile, Profile.user_id == Role.user_id)
        .where(Role.building_id == building_id, Role.user_id.in_(ids))
    ).all()
    return {
        user_id: SpotResidentOut(user_id=user_id, full_name=profile.full_name, status=status)
        for user_id, status, profile in rows
    }


def _out(
    spot: Spot, residents: dict[uuid.UUID, SpotResidentOut], future: dict[uuid.UUID, int]
) -> AdminSpotOut:
    return AdminSpotOut(
        id=spot.id,
        number=spot.number,
        floor=spot.floor,
        entrance=spot.entrance,
        notes=spot.notes,
        is_active=spot.is_active,
        residents=sorted(
            (residents[r] for r in residents_of(spot) if r in residents),
            key=lambda r: r.full_name or "",
        ),
        map_id=spot.map_id,
        future_bookings=future.get(spot.id, 0),
    )


def _one(db: Session, building_id: uuid.UUID, spot: Spot, now: datetime) -> AdminSpotOut:
    future = deactivation.future_booking_counts(db, [spot.id], now)
    return _out(spot, _residents(db, building_id, [spot]), future)


@router.get("", response_model=list[AdminSpotOut], responses=error_responses(401, 403))
def list_spots(admin: BuildingAdmin, db: DbSession, now: Now) -> list[AdminSpotOut]:
    """Every spot in the building, active or not, in natural number order."""
    spots = building_spots(db, admin.building.id)
    spots.sort(key=lambda s: spot_service.natural_key(s.number))
    residents = _residents(db, admin.building.id, spots)
    future = deactivation.future_booking_counts(db, (spot.id for spot in spots), now)
    return [_out(spot, residents, future) for spot in spots]


class SpotIn(BaseModel):
    number: SpotNumber
    floor: Floor = ""
    entrance: Entrance = ""
    notes: Notes = ""


@router.post(
    "",
    status_code=201,
    response_model=AdminSpotOut,
    responses=error_responses(401, 403, 409, 422),
)
def add_spot(body: SpotIn, admin: BuildingAdmin, db: DbSession, now: Now) -> AdminSpotOut:
    spot = spot_service.add_spot(
        db, admin.building.id, admin.user_id, SpotFields(**body.model_dump())
    )
    db.commit()
    return _one(db, admin.building.id, spot, now)


class SpotPatch(BaseModel):
    """Only the fields sent change. An empty string clears floor, entrance or notes."""

    number: SpotNumber | None = None
    floor: Floor | None = None
    entrance: Entrance | None = None
    notes: Notes | None = None
    # An inactive spot can't be published or booked. Its residents stay assigned.
    is_active: bool | None = None
    # Turning the spot off cancels its bookings that haven't started only with this set;
    # without it, such bookings answer 409 SPOT_HAS_BOOKINGS. Not a stored field.
    cancel_bookings: bool = False


@router.patch(
    "/{spot_id}",
    response_model=AdminSpotOut,
    responses=error_responses(401, 403, 404, 409, 422),
)
def edit_spot(
    spot_id: uuid.UUID, body: SpotPatch, admin: BuildingAdmin, db: DbSession, now: Now
) -> AdminSpotOut:
    """Turning a spot off cancels its bookings that haven't started, tells the bookers
    and the spot's residents, and withdraws its future free time (CR-17)."""
    spot = deactivation.edit_spot(
        db,
        admin.building,
        admin.user_id,
        spot_id,
        SpotFields(**body.model_dump(exclude={"cancel_bookings"})),
        cancel_bookings=body.cancel_bookings,
        now=now,
    )
    db.commit()
    # A spot with many bookings waits for the first notices only; the tick sends the rest.
    notifications.send_pending(db, now, limit=SEND_NOW)
    return _one(db, admin.building.id, spot, now)


class ResidentsIn(BaseModel):
    user_ids: list[uuid.UUID] = Field(max_length=MAX_SPOTS_PER_REQUEST)


@router.put(
    "/{spot_id}/residents",
    response_model=AdminSpotOut,
    responses=error_responses(401, 403, 404, 422),
)
def set_residents(
    spot_id: uuid.UUID, body: ResidentsIn, admin: BuildingAdmin, db: DbSession, now: Now
) -> AdminSpotOut:
    """Replace the list of residents assigned to the spot."""
    spot = spot_service.set_residents(
        db, admin.building.id, admin.user_id, spot_id, body.user_ids, now
    )
    db.commit()
    return _one(db, admin.building.id, spot, now)


class ImportIn(BaseModel):
    csv: str = Field(max_length=100_000)
    # False: only check the file and show what would change.
    apply: bool = False


class ImportProblemOut(BaseModel):
    line: int
    problem: ImportProblem


class ImportOut(BaseModel):
    applied: bool
    created: list[str]
    updated: list[str]
    unchanged: list[str]
    problems: list[ImportProblemOut]


@router.post("/import", response_model=ImportOut, responses=error_responses(401, 403, 422))
def import_spots(body: ImportIn, admin: BuildingAdmin, db: DbSession) -> ImportOut:
    """Add and update spots from a spreadsheet saved as CSV: number, floor, entrance,
    notes. Spots are matched by number, and an empty cell keeps the current value.
    Nothing is saved while any row has a problem."""
    result = spot_service.import_spots(
        db, admin.building.id, admin.user_id, body.csv, apply=body.apply
    )
    applied = body.apply and not result.problems
    if applied:
        db.commit()
    else:
        db.rollback()
    return ImportOut(
        applied=applied,
        created=result.created,
        updated=result.updated,
        unchanged=result.unchanged,
        problems=[ImportProblemOut(line=line, problem=p) for line, p in result.problems],
    )
