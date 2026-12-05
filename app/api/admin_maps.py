# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building admin: parking-lot plans and spot positions (design 7.2 item 2, 9.1, screen 21)."""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Response
from pydantic import BaseModel, Field, StringConstraints

from app.auth.access import BuildingAdmin, DbSession
from app.errors import ApiError, error_responses
from app.models import ParkingMap
from app.services import maps
from app.storage import (
    IMAGE_TYPES,
    MAX_IMAGE_BYTES,
    StorageClient,
    StorageUnavailable,
    get_storage,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/maps", tags=["admin"])


def storage_dependency() -> StorageClient:
    try:
        return get_storage()
    except RuntimeError:  # not configured
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None


Storage = Annotated[StorageClient, Depends(storage_dependency)]

Coordinate = Annotated[float, Field(ge=0, le=1)]
Point = tuple[Coordinate, Coordinate]


class MapSpotOut(BaseModel):
    spot_id: uuid.UUID
    number: str
    polygon: list[Point]


class MapOut(BaseModel):
    id: uuid.UUID
    floor: str
    width: int
    height: int
    # A signed link that expires after 10 minutes (design 6.2); the editor fetches the
    # maps again when it has expired. Null if storage didn't answer.
    image_url: str | None
    spots: list[MapSpotOut]


def _maps_out(db: DbSession, storage: StorageClient, rows: list[ParkingMap]) -> list[MapOut]:
    try:
        links = storage.signed_urls([row.image_path for row in rows])
    except StorageUnavailable as error:
        log.warning("signing map links failed (%s)", error.status_code)
        links = {}
    out = []
    for row in rows:
        placed = [spot for spot in maps.map_spots(db, row.id) if spot.map_polygon]
        out.append(
            MapOut(
                id=row.id,
                floor=row.floor,
                width=row.width,
                height=row.height,
                image_url=links.get(row.image_path),
                spots=[
                    MapSpotOut(
                        spot_id=spot.id,
                        number=spot.number,
                        polygon=[(x, y) for x, y in spot.map_polygon or []],
                    )
                    for spot in placed
                ],
            )
        )
    return out


@router.get("", response_model=list[MapOut], responses=error_responses(401, 403, 503))
def list_maps(admin: BuildingAdmin, db: DbSession, storage: Storage) -> list[MapOut]:
    return _maps_out(db, storage, maps.building_maps(db, admin.building.id))


FloorName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]


@router.put(
    "/floors/{floor}/image",
    response_model=MapOut,
    responses=error_responses(401, 403, 413, 422, 503),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {t: {"schema": {"type": "string", "format": "binary"}} for t in IMAGE_TYPES},
        }
    },
)
def upload_image(
    floor: Annotated[FloorName, Path()],
    body: Annotated[bytes, Body(media_type="application/octet-stream")],
    admin: BuildingAdmin,
    db: DbSession,
    storage: Storage,
) -> MapOut:
    """Upload or replace the plan for one floor: the image itself as the request body.
    Spots already marked keep their place, since positions are relative to the image."""
    if len(body) > MAX_IMAGE_BYTES:
        raise ApiError(413, "IMAGE_TOO_LARGE")
    image = maps.inspect_image(body)
    parking_map, old_path = maps.save_image(db, admin.building.id, admin.user_id, floor, image)
    try:
        storage.upload(parking_map.image_path, body, image.content_type)
    except StorageUnavailable as error:
        db.rollback()
        log.warning("map upload failed (%s)", error.status_code)
        raise ApiError(503, "SERVICE_UNAVAILABLE") from None
    db.commit()
    if old_path:
        try:
            storage.delete([old_path])
        except StorageUnavailable as error:  # an orphan file is harmless
            log.warning("deleting the old map failed (%s)", error.status_code)
    return _maps_out(db, storage, [parking_map])[0]


class PositionIn(BaseModel):
    spot_id: uuid.UUID
    # Corners in fractions of the image size. Null takes the spot off this plan.
    polygon: list[Point] | None = Field(min_length=3, max_length=12)


class PositionsIn(BaseModel):
    positions: list[PositionIn] = Field(max_length=500)


@router.put(
    "/{map_id}/positions",
    status_code=204,
    response_class=Response,
    responses=error_responses(401, 403, 404, 422),
)
def save_positions(
    map_id: uuid.UUID, body: PositionsIn, admin: BuildingAdmin, db: DbSession
) -> None:
    """Place spots on this plan. Spots not listed keep their place."""
    positions = {item.spot_id: item.polygon for item in body.positions}
    maps.save_positions(db, admin.building.id, admin.user_id, map_id, positions)
    db.commit()


@router.delete(
    "/{map_id}",
    status_code=204,
    response_class=Response,
    responses=error_responses(401, 403, 404, 503),
)
def delete_map(map_id: uuid.UUID, admin: BuildingAdmin, db: DbSession, storage: Storage) -> None:
    path = maps.delete_map(db, admin.building.id, admin.user_id, map_id)
    db.commit()
    try:
        storage.delete([path])
    except StorageUnavailable as error:
        log.warning("deleting a map image failed (%s)", error.status_code)
