# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Guest links (module 9, design 7.10, 8.6, 9.1, 12.5.5).

A resident books spots "for a guest" and shares one link to them. The link holds a
random 128-bit token. Only its SHA-256 hash is stored, so the database alone can't
rebuild a link: a phone that lost the link asks for a new one.

Whoever holds the link sees only the bookings in it: spot numbers, times, the booker's
first name and the building's arrival text. A guest can only mark "חניתי כאן" on a spot
nobody marked yet, and "פיניתי" from the same browser. That browser holds a device token,
and the booking keeps only its hash.

A link is valid until it is revoked, until every booking in it was cancelled or released,
or until the building's grace time after the last booking ends (design 7.1). Validity is
worked out from the bookings each time, so cancelling or extending a booking needs no
extra step. ``expires_at`` is kept for the retention job.
"""

import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Booking, Building, GuestPass, ParkingMap, Profile, Spot
from app.models.enums import BLOCKING_BOOKING_STATUSES, BookingActor, BookingStatus
from app.services import notifications
from app.services.bookings import MAX_QUANTITY, end_now, first_name, is_open, lock_spots
from app.services.spots import natural_key
from app.timeslots import Interval

TOKEN_BYTES = 16  # 128 bits (design 6.5)
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{22}$")  # token_urlsafe(16)


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_hash(token: str) -> bytes:
    """A plain hash is enough: the token is random, so there is nothing to guess."""
    return hashlib.sha256(token.encode("ascii")).digest()


def valid_token(token: str | None) -> bool:
    return token is not None and TOKEN_PATTERN.fullmatch(token) is not None


# --- the pass and its bookings ----------------------------------------------------------


def _bookings(db: Session, pass_id: uuid.UUID) -> list[tuple[Booking, Spot]]:
    """The pass's bookings that weren't cancelled, by spot number."""
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(Booking.guest_pass_id == pass_id, Booking.status != BookingStatus.CANCELLED)
    ).all()
    return sorted(((b, s) for b, s in rows), key=lambda row: natural_key(row[1].number))


def _grace(building: Building) -> timedelta:
    return timedelta(minutes=building.building_settings().guest_pass_minutes_after_end)


def expiry(building: Building, bookings: list[Booking]) -> datetime:
    return max(Interval.of(b.period).end for b in bookings) + _grace(building)


def is_live(
    guest_pass: GuestPass, building: Building, bookings: list[Booking], now: datetime
) -> bool:
    """Design 7.10 item 13."""
    if guest_pass.revoked_at is not None or not bookings:
        return False  # revoked, or every booking was cancelled
    if not any(is_open(b) for b in bookings):
        return False  # every spot was released
    return now < expiry(building, bookings)


@dataclass
class PassInfo:
    """One of the caller's links, as the share sheet needs it."""

    guest_pass: GuestPass
    booking_ids: list[uuid.UUID]
    claimed: int


def my_passes(db: Session, building: Building, user_id: uuid.UUID, now: datetime) -> list[PassInfo]:
    """The caller's links that still work."""
    passes = db.scalars(
        sa.select(GuestPass)
        .where(
            GuestPass.building_id == building.id,
            GuestPass.created_by == user_id,
            GuestPass.revoked_at.is_(None),
            GuestPass.expires_at > now,
        )
        .order_by(GuestPass.created_at)
    ).all()
    out = []
    for guest_pass in passes:
        bookings = [b for b, _ in _bookings(db, guest_pass.id)]
        if is_live(guest_pass, building, bookings, now):
            claimed = sum(b.claimed_at is not None for b in bookings)
            out.append(PassInfo(guest_pass, [b.id for b in bookings], claimed))
    return out


def create(
    db: Session, building: Building, user_id: uuid.UUID, booking_ids: list[uuid.UUID], now: datetime
) -> tuple[GuestPass, str]:
    """A new link for some of the caller's open bookings (design 8.6 item 2).

    The bookings leave any older link: that link stops showing them, and a link left
    with nothing is revoked. Returns the token, which is never stored.
    """
    ids = list(dict.fromkeys(booking_ids))
    if not 1 <= len(ids) <= MAX_QUANTITY:
        raise ApiError(422, "VALIDATION_ERROR")
    bookings = db.scalars(
        sa.select(Booking)
        .where(Booking.building_id == building.id, Booking.id.in_(ids))
        .order_by(Booking.id)
        .with_for_update()
    ).all()
    if len(bookings) != len(ids) or any(b.user_id != user_id for b in bookings):
        raise ApiError(404, "BOOKING_NOT_FOUND")
    if any(not is_open(b) for b in bookings):
        raise ApiError(409, "BOOKING_CLOSED")

    token = new_token()
    guest_pass = GuestPass(
        id=uuid.uuid4(),
        building_id=building.id,
        created_by=user_id,
        token_hash=token_hash(token),
        expires_at=expiry(building, list(bookings)),
        created_at=now,
    )
    db.add(guest_pass)
    db.flush()
    older = {b.guest_pass_id for b in bookings if b.guest_pass_id is not None}
    for booking in bookings:
        booking.guest_pass_id = guest_pass.id
        booking.for_guest = True
    db.flush()
    for old_id in older:
        if not db.scalar(sa.select(sa.exists().where(Booking.guest_pass_id == old_id))):
            db.execute(
                sa.update(GuestPass)
                .where(GuestPass.id == old_id, GuestPass.revoked_at.is_(None))
                .values(revoked_at=now)
            )
    db.commit()
    return guest_pass, token


def revoke(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    pass_id: uuid.UUID,
    now: datetime,
) -> None:
    """The booker stops a link at any moment (design 7.10 item 13)."""
    guest_pass = db.scalar(
        sa.select(GuestPass)
        .where(GuestPass.id == pass_id, GuestPass.building_id == building.id)
        .with_for_update()
    )
    if guest_pass is None or guest_pass.created_by != user_id:
        raise ApiError(404, "PASS_NOT_FOUND")
    if guest_pass.revoked_at is None:
        guest_pass.revoked_at = now
    db.commit()


def revoke_for_booking(
    db: Session, building: Building, booking_id: uuid.UUID, now: datetime
) -> None:
    """The building admin stops the link of a booking (design 3.2)."""
    booking = db.scalar(
        sa.select(Booking).where(Booking.id == booking_id, Booking.building_id == building.id)
    )
    if booking is None:
        raise ApiError(404, "BOOKING_NOT_FOUND")
    if booking.guest_pass_id is None:
        raise ApiError(404, "PASS_NOT_FOUND")
    db.execute(
        sa.update(GuestPass)
        .where(GuestPass.id == booking.guest_pass_id, GuestPass.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.commit()


# --- the guest page -------------------------------------------------------------------


@dataclass(frozen=True)
class GuestSpot:
    booking_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    start: datetime
    end: datetime
    # free: nobody marked it yet. mine: this browser marked it. taken: someone else did,
    # or it was released (other guests never see a release, design 7.10 item 11).
    state: str
    claimed_at: datetime | None  # only for "mine"
    can_vacate: bool


@dataclass(frozen=True)
class PlanSpot:
    polygon: list[tuple[float, float]]
    booking_id: uuid.UUID | None = None  # set only for the link's own spots
    number: str | None = None


@dataclass(frozen=True)
class Plan:
    floor: str
    image_path: str
    width: int
    height: int
    spots: list[PlanSpot]


@dataclass
class GuestView:
    released: bool = False  # this browser released its spot: show only the thank-you
    # Every spot is taken, none by this browser: show only the building's name and
    # "החנייה כבר בשימוש" (design review DR-17).
    in_use: bool = False
    building: str | None = None
    booker: str | None = None
    instructions: str = ""
    address: str = ""
    spots: list[GuestSpot] = field(default_factory=list)
    plans: list[Plan] = field(default_factory=list)


@dataclass
class _Found:
    guest_pass: GuestPass
    building: Building
    rows: list[tuple[Booking, Spot]]


def _find(db: Session, token: str, now: datetime) -> _Found:
    """The link, if it still works. Every failure answers the same (design 6.5)."""
    if not valid_token(token):
        raise ApiError(404, "PASS_INVALID")
    guest_pass = db.scalar(sa.select(GuestPass).where(GuestPass.token_hash == token_hash(token)))
    if guest_pass is None:
        raise ApiError(404, "PASS_INVALID")
    building = db.get_one(Building, guest_pass.building_id)
    rows = _bookings(db, guest_pass.id)
    if not is_live(guest_pass, building, [b for b, _ in rows], now):
        raise ApiError(404, "PASS_INVALID")
    return _Found(guest_pass, building, rows)


def _same_device(booking: Booking, device: bytes | None) -> bool:
    stored = booking.claimed_device_hash
    return device is not None and stored is not None and hmac.compare_digest(stored, device)


def _plans(db: Session, rows: list[tuple[Booking, Spot]]) -> list[Plan]:
    """The plan of each floor with a spot of the link (design 7.10 item 4).

    The link's spots carry their number; every other spot is an outline only, with no
    number and nothing about who parks there.
    """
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


def _view(
    db: Session, found: _Found, device: bytes | None, now: datetime, plans: bool = False
) -> GuestView:
    rows = found.rows
    mine = [b for b, _ in rows if _same_device(b, device)]
    if mine and not any(is_open(b) for b in mine):
        # This browser's spot was released, by the guest or for them. It sees only the
        # thank-you from now on (design 7.10 items 11-12).
        return GuestView(released=True)
    if not any(is_open(b) for b in mine):
        # A browser that hasn't parked sees only the spots still free: a forwarded or
        # leaked link shows nothing about a spot someone already took (DR-17).
        rows = [(b, s) for b, s in rows if b.claimed_at is None and is_open(b)]
        if not rows:
            return GuestView(in_use=True, building=found.building.name)
    spots = []
    for booking, spot in rows:
        period = Interval.of(booking.period)
        own = _same_device(booking, device) and is_open(booking)
        if own:
            state = "mine"
        elif booking.claimed_at is not None or not is_open(booking):
            state = "taken"
        else:
            state = "free"
        spots.append(
            GuestSpot(
                booking_id=booking.id,
                number=spot.number,
                floor=spot.floor,
                entrance=spot.entrance,
                start=period.start,
                end=period.end,
                state=state,
                claimed_at=booking.claimed_at if own else None,
                can_vacate=own and period.start <= now,
            )
        )
    settings = found.building.building_settings()
    booker = db.get(Profile, found.guest_pass.created_by) if found.guest_pass.created_by else None
    return GuestView(
        building=found.building.name,
        booker=first_name(booker),
        instructions=settings.guest_arrival_instructions,
        address=settings.guest_address,
        spots=spots,
        plans=_plans(db, rows) if plans else [],
    )


def device_hash(device: str | None) -> bytes | None:
    return token_hash(device) if valid_token(device) else None


def view(
    db: Session, token: str, device: str | None, opened: bool, plans: bool, now: datetime
) -> GuestView:
    """The guest page (design 12.5.5). ``opened`` counts a visit, not a refresh.

    The plans change only when the admin edits them, so the page asks for them on its
    first load and when their image links are about to expire, not on every refresh.
    """
    found = _find(db, token, now)
    if opened:
        db.execute(
            sa.update(GuestPass)
            .where(GuestPass.id == found.guest_pass.id)
            .values(
                open_count=GuestPass.open_count + 1,
                first_opened_at=sa.func.coalesce(GuestPass.first_opened_at, now),
            )
        )
        db.commit()
    return _view(db, found, device_hash(device), now, plans)


def _booking_of(found: _Found, booking_id: uuid.UUID) -> tuple[Booking, Spot]:
    for booking, spot in found.rows:
        if booking.id == booking_id:
            return booking, spot
    raise ApiError(404, "BOOKING_NOT_FOUND")


def claim(
    db: Session, token: str, booking_id: uuid.UUID, device: str | None, now: datetime
) -> tuple[str, GuestView]:
    """ "חניתי כאן" (design 7.10 items 5-7). Kept only if nobody marked the spot yet.

    The check and the mark are one conditional UPDATE, so of two guests in the same
    second exactly one wins. Returns this browser's device token: the one it sent, or a
    new one.
    """
    found = _find(db, token, now)
    booking, spot = _booking_of(found, booking_id)
    device = device if valid_token(device) else new_token()
    hashed = token_hash(device)
    marked = db.scalar(
        sa.update(Booking)
        .where(
            Booking.id == booking.id,
            Booking.claimed_at.is_(None),
            Booking.status.in_(BLOCKING_BOOKING_STATUSES),
        )
        .values(claimed_device_hash=hashed, claimed_by=BookingActor.GUEST, claimed_at=now)
        .returning(Booking.id)
    )
    if marked is None:
        db.rollback()
        db.refresh(booking)
        if not is_open(booking):
            raise ApiError(409, "BOOKING_CLOSED")
        if not _same_device(booking, hashed):
            raise ApiError(409, "ALREADY_CLAIMED")
        return device, _view(db, _find(db, token, now), hashed, now)  # a repeated tap

    db.refresh(booking)
    claimed = sum(b.claimed_at is not None for b, _ in found.rows if b.id != booking.id) + 1
    if found.guest_pass.created_by is not None:
        notifications.notify(
            db,
            found.guest_pass.created_by,
            "guest_parked",
            {
                "spot": spot.number,
                "booking": str(booking.id),
                "count": len(found.rows),
                "found": claimed,
            },
            building_id=found.building.id,
            now=now,
        )
    db.commit()
    return device, _view(db, _find(db, token, now), hashed, now)


def vacate(
    db: Session, token: str, booking_id: uuid.UUID, device: str | None, now: datetime
) -> GuestView:
    """ "פיניתי" from the guest page (design 7.10 items 10-11).

    Only the browser that marked "חניתי כאן" on this spot, and only once the booking has
    started. The rest of the time goes back to the owner's availability at once.
    """
    found = _find(db, token, now)
    booking, spot = _booking_of(found, booking_id)
    hashed = device_hash(device)
    if not _same_device(booking, hashed):
        raise ApiError(403, "NOT_YOUR_CLAIM")
    spot = lock_spots(db, found.building.id, [spot.id])[spot.id]
    db.refresh(booking)
    if not is_open(booking):
        raise ApiError(409, "BOOKING_CLOSED")
    if Interval.of(booking.period).start > now:
        raise ApiError(409, "GUEST_NOT_STARTED")
    end_now(db, booking, spot, BookingActor.GUEST, now)
    booker = db.get(Profile, booking.user_id) if booking.user_id else None
    if booker is not None and notifications.prefs_of(booker)["guest_vacated"]:
        notifications.notify(
            db,
            booker.user_id,
            "guest_vacated",
            {"spot": spot.number, "booking": str(booking.id), "ended": now.isoformat()},
            building_id=found.building.id,
            now=now,
        )
    db.commit()
    return GuestView(released=True)
