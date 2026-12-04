# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Parking-lot plans: one image per floor, and each spot's place on it (design 5.1, 7.2).

The image type comes from the file's first bytes, never from the Content-Type header.
Spot positions are polygons in fractions (0-1) of the image size, so they fit any screen.
"""

import secrets
import struct
import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import ParkingMap, Spot
from app.services import audit

MIN_SIDE = 100
MAX_SIDE = 10_000
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


@dataclass(frozen=True)
class ImageInfo:
    content_type: str
    width: int
    height: int


def _png(data: bytes) -> tuple[int, int] | None:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
_JPEG_NO_LENGTH = {0x01, 0xD8, *range(0xD0, 0xD8)}


def _jpeg(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in _JPEG_SOF:
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            return width, height
        if marker in _JPEG_NO_LENGTH:
            i += 2
            continue
        if marker == 0xD9:  # end of image before any frame
            return None
        (length,) = struct.unpack(">H", data[i + 2 : i + 4])
        i += 2 + length
    return None


def _webp(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if chunk == b"VP8L" and data[20] == 0x2F:
        (bits,) = struct.unpack("<I", data[21:25])
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk == b"VP8X":
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    return None


def inspect_image(data: bytes) -> ImageInfo:
    for content_type, reader in (
        ("image/png", _png),
        ("image/jpeg", _jpeg),
        ("image/webp", _webp),
    ):
        try:
            size = reader(data)
        except struct.error:
            size = None
        if size is not None:
            width, height = size
            if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
                break
            return ImageInfo(content_type, width, height)
    raise ApiError(422, "IMAGE_INVALID")


def building_maps(db: Session, building_id: uuid.UUID) -> list[ParkingMap]:
    return list(
        db.scalars(
            sa.select(ParkingMap)
            .where(ParkingMap.building_id == building_id)
            .order_by(ParkingMap.floor)
        )
    )


def get_map(
    db: Session, building_id: uuid.UUID, map_id: uuid.UUID, *, for_update: bool = False
) -> ParkingMap:
    query = sa.select(ParkingMap).where(
        ParkingMap.id == map_id, ParkingMap.building_id == building_id
    )
    if for_update:
        query = query.with_for_update()
    parking_map = db.scalar(query)
    if parking_map is None:
        raise ApiError(404, "MAP_NOT_FOUND")
    return parking_map


def save_image(
    db: Session, building_id: uuid.UUID, admin_id: uuid.UUID, floor: str, image: ImageInfo
) -> tuple[ParkingMap, str | None]:
    """Create or replace the floor's plan. Returns the map and the old image path, which
    the caller deletes from storage after the commit. Each upload gets a new random path,
    so an old signed link never shows the new image, and paths can't be guessed."""
    parking_map = db.scalar(
        sa.select(ParkingMap)
        .where(ParkingMap.building_id == building_id, ParkingMap.floor == floor)
        .with_for_update()
    )
    path = f"{building_id}/{secrets.token_urlsafe(16)}.{_EXTENSIONS[image.content_type]}"
    old_path = None
    if parking_map is None:
        parking_map = ParkingMap(building_id=building_id, floor=floor, image_path=path)
        db.add(parking_map)
    else:
        old_path = parking_map.image_path
        parking_map.image_path = path
    parking_map.width = image.width
    parking_map.height = image.height
    db.flush()
    audit.record(
        db,
        action="map.image",
        entity="parking_map",
        entity_id=parking_map.id,
        building_id=building_id,
        actor_id=admin_id,
        change={"floor": floor},
    )
    return parking_map, old_path


def map_spots(db: Session, map_id: uuid.UUID, *, for_update: bool = False) -> list[Spot]:
    query = sa.select(Spot).where(Spot.map_id == map_id).order_by(Spot.id)
    if for_update:  # in id order (app/services/locking.py)
        query = query.with_for_update()
    return list(db.scalars(query))


Polygon = list[tuple[float, float]]


def save_positions(
    db: Session,
    building_id: uuid.UUID,
    admin_id: uuid.UUID,
    map_id: uuid.UUID,
    positions: dict[uuid.UUID, Polygon | None],
) -> None:
    """Place spots on this map, or take them off it (``None``)."""
    get_map(db, building_id, map_id, for_update=True)
    # All the spots at once, in id order (app/services/locking.py).
    locked = {
        spot.id: spot
        for spot in db.scalars(
            sa.select(Spot)
            .where(Spot.building_id == building_id, Spot.id.in_(list(positions)))
            .order_by(Spot.id)
            .with_for_update()
        )
    }
    for spot_id, polygon in positions.items():
        spot = locked.get(spot_id)
        if spot is None:  # another building's spot is "not found" too
            raise ApiError(404, "SPOT_NOT_FOUND")
        if polygon is None:
            if spot.map_id == map_id:
                spot.map_id = None
                spot.map_polygon = None
        else:
            spot.map_id = map_id
            spot.map_polygon = [[round(x, 4), round(y, 4)] for x, y in polygon]
    audit.record(
        db,
        action="map.positions",
        entity="parking_map",
        entity_id=map_id,
        building_id=building_id,
        actor_id=admin_id,
        change={"spots": len(positions)},
    )


def delete_map(db: Session, building_id: uuid.UUID, admin_id: uuid.UUID, map_id: uuid.UUID) -> str:
    """Delete the plan and take its spots off it. Returns the image path to delete."""
    parking_map = get_map(db, building_id, map_id, for_update=True)
    for spot in map_spots(db, map_id, for_update=True):
        spot.map_id = None
        spot.map_polygon = None
    path = parking_map.image_path
    db.delete(parking_map)
    audit.record(
        db,
        action="map.delete",
        entity="parking_map",
        entity_id=map_id,
        building_id=building_id,
        actor_id=admin_id,
        change={"floor": parking_map.floor},
    )
    return path
