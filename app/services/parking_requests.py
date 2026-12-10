# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Parking requests: "need X spots between y and z, who is free?" (module 8, design 7.9, 8.5).

- The requester asks only for what search could not give: the web searches first and
  offers to book what is published. The server refuses a request that published spots
  can fill on their own.
- Recipients: active residents of a spot that is neither booked nor published in the
  period. Never the requester, nor anyone who turned requests off. Each one hears inside
  their request hours; outside them the notification waits for the window to open
  (``deliver_after``). "לא לקבל בקשות היום" holds it until the next day's window. Nobody
  is told after the request has started.
- "החנייה שלי פנויה" publishes the request's period on the owner's spot and books it for
  the requester, in one transaction. The request row is locked first, so two owners who
  answer at once can't book more spots than asked.
- The request closes when it is filled, when the requester cancels it, or at its start
  (in the tick: "partial" or "expired"). Held notifications that were not sent yet are
  dropped then, so nobody hears about a request that is over.

Privacy (design 5.4, 6.1): who was asked and who gave which spot live in ``people``,
encrypted. ``requester_id`` is plain, since every recipient sees the requester's first
name anyway (design 10.2).
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Booking, Building, BuildingRequest, Notification, Profile, Role, Spot
from app.models.building import BuildingSettings
from app.models.enums import (
    BookingStatus,
    MemberStatus,
    RequestKind,
    RequestStatus,
)
from app.services import bookings
from app.services.availability import (
    add_window,
    bookable_by,
    booking_period,
    held_spot,
    occupancy,
    zone_of,
)
from app.services.bookings import BookingRequest, allowance_left, first_name
from app.services.notifications import notify
from app.services.spots import building_spots, natural_key, residents_of
from app.strings import SOMEONE
from app.timeslots import DAY, DEFAULT_TIMEZONE, Interval, local_to_utc, local_today

MAX_OPEN = 5  # open requests per resident (design 7.9 item 9)
MAX_QUANTITY = 10
NOTE_LENGTH = 140

# Keys in ``profiles.notification_prefs`` (design 5.1, 10.2).
PREF_ENABLED = "requests"  # False: never asked
PREF_START = "request_hours_start"  # "07:00"; missing: the building's default
PREF_END = "request_hours_end"
PREF_MUTED = "requests_muted_on"  # the local date of "לא לקבל בקשות היום"


class RequestRole(StrEnum):
    REQUESTER = "requester"
    RECIPIENT = "recipient"


# --- request hours -------------------------------------------------------------------


@dataclass(frozen=True)
class RequestPrefs:
    enabled: bool
    start: str  # "HH:MM", local
    end: str
    muted_on: str | None  # a local date, "2026-12-10"

    def muted(self, now: datetime, zone: ZoneInfo) -> bool:
        return self.muted_on == local_today(now, zone).isoformat()


def request_prefs(profile: Profile, building: Building | None) -> RequestPrefs:
    defaults = building.building_settings() if building else BuildingSettings()
    stored = profile.notification_prefs or {}
    return RequestPrefs(
        enabled=bool(stored.get(PREF_ENABLED, True)),
        start=stored.get(PREF_START) or defaults.request_hours_start,
        end=stored.get(PREF_END) or defaults.request_hours_end,
        muted_on=stored.get(PREF_MUTED),
    )


def home_building(db: Session, user_id: uuid.UUID) -> Building | None:
    """The caller's building, for settings that have no building header."""
    return db.scalar(
        sa.select(Building)
        .join(Role, Role.building_id == Building.id)
        .where(Role.user_id == user_id, Role.status != MemberStatus.LEFT)
        .order_by(Role.created_at)
        .limit(1)
    )


def zone_for(building: Building | None) -> ZoneInfo:
    return zone_of(building) if building else ZoneInfo(DEFAULT_TIMEZONE)


def pref_changes(
    profile: Profile,
    building: Building | None,
    now: datetime,
    *,
    enabled: bool | None,
    start: str | None,
    end: str | None,
    muted_today: bool | None,
) -> dict[str, Any]:
    """The ``notification_prefs`` keys a settings change writes."""
    changes: dict[str, Any] = {}
    if enabled is not None:
        changes[PREF_ENABLED] = enabled
    if start is not None or end is not None:
        current = request_prefs(profile, building)
        new_start, new_end = start or current.start, end or current.end
        if new_start >= new_end:
            raise ApiError(422, "VALIDATION_ERROR")
        changes[PREF_START], changes[PREF_END] = new_start, new_end
    if muted_today is not None:
        today = local_today(now, zone_for(building)).isoformat()
        changes[PREF_MUTED] = today if muted_today else None
    return changes


def first_delivery(prefs: RequestPrefs, now: datetime, zone: ZoneInfo) -> datetime:
    """When a request made now reaches this person: now inside their hours, or when the
    hours open next. A mute for today waits for tomorrow's hours (it ends at midnight)."""
    today = local_today(now, zone)
    start, end = time.fromisoformat(prefs.start), time.fromisoformat(prefs.end)
    if prefs.muted(now, zone):
        return local_to_utc(today + DAY, start, zone)
    opens = local_to_utc(today, start, zone)
    if now < opens:
        return opens
    if now < local_to_utc(today, end, zone):
        return now
    return local_to_utc(today + DAY, start, zone)


# --- people, encrypted ---------------------------------------------------------------


def _recipients(request: BuildingRequest) -> list[dict[str, Any]]:
    return list((request.people or {}).get("recipients", []))


def _offers(request: BuildingRequest) -> list[dict[str, Any]]:
    return list((request.people or {}).get("offers", []))


def _entry(request: BuildingRequest, user_id: uuid.UUID) -> dict[str, Any] | None:
    """The caller's place among the recipients: when they hear, and the notification."""
    for item in _recipients(request):
        if item["user"] == str(user_id):
            return item
    return None


def _reached(request: BuildingRequest, user_id: uuid.UUID, now: datetime) -> bool:
    entry = _entry(request, user_id)
    return entry is not None and datetime.fromisoformat(entry["at"]) <= now


def _add_offer(
    request: BuildingRequest, user_id: uuid.UUID, booking: Booking, now: datetime
) -> None:
    item = {
        "user": str(user_id),
        "spot": str(booking.spot_id),
        "booking": str(booking.id),
        "at": now.isoformat(),
    }
    # A new dict, so the encrypted column is saved.
    request.people = {**(request.people or {}), "offers": [*_offers(request), item]}


def _event(request: BuildingRequest, kind: str, now: datetime, **values: Any) -> None:
    request.events = [*(request.events or []), {"type": kind, "at": now.isoformat(), **values}]


# --- reading -------------------------------------------------------------------------


@dataclass
class RequestView:
    request: BuildingRequest
    role: RequestRole
    name: str | None  # the requester's first name
    found_count: int = 0  # spots booked through the request so far
    found: list[tuple[Booking, Spot]] = field(default_factory=list)  # requester: which
    sent_to: int = 0  # requester: how many residents were asked
    published: list[Spot] = field(default_factory=list)  # requester: free to book now
    my_spots: list[Spot] = field(default_factory=list)  # recipient: spots to give
    offered: bool = False  # recipient: gave a spot already

    @property
    def can_offer(self) -> bool:
        return (
            self.role == RequestRole.RECIPIENT
            and self.request.status == RequestStatus.OPEN
            and bool(self.my_spots)
        )


def _period(request: BuildingRequest) -> Interval:
    return Interval.of(request.period)


def _is_live(request: BuildingRequest, now: datetime) -> bool:
    """Open and not started. The tick closes a started one within 5 minutes."""
    return (
        request.status == RequestStatus.OPEN
        and request.requester_id is not None
        and _period(request).start > now
    )


def _found(db: Session, request: BuildingRequest) -> list[tuple[Booking, Spot]]:
    rows = db.execute(
        sa.select(Booking, Spot)
        .join(Spot, Spot.id == Booking.spot_id)
        .where(Booking.request_id == request.id, Booking.status != BookingStatus.CANCELLED)
        .order_by(Booking.created_at)
    ).all()
    return [(booking, spot) for booking, spot in rows]


def _found_count(db: Session, request: BuildingRequest) -> int:
    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(Booking)
            .where(Booking.request_id == request.id, Booking.status != BookingStatus.CANCELLED)
        )
        or 0
    )


def _offerable(db: Session, request: BuildingRequest, user_id: uuid.UUID) -> list[Spot]:
    """The caller's spots that could serve the request: active, and not booked in it."""
    requester = request.requester_id
    mine = [
        spot
        for spot in building_spots(db, request.building_id)
        if user_id in residents_of(spot)
        and spot.is_active
        and requester is not None
        and bookable_by(spot, requester)
    ]
    if not mine:
        return []
    period = _period(request)
    taken = occupancy(db, request.building_id, period, [spot.id for spot in mine])
    return [spot for spot in mine if not taken.booked[spot.id]]


def _published(db: Session, request: BuildingRequest) -> list[Spot]:
    """Spots the requester can book directly: published and free for the whole period."""
    requester = request.requester_id
    if requester is None:
        return []
    period = _period(request)
    taken = occupancy(db, request.building_id, period)
    spots = [
        spot
        for spot in building_spots(db, request.building_id)
        if bookable_by(spot, requester) and taken.is_free(spot.id, period)
    ]
    return sorted(spots, key=lambda spot: natural_key(spot.number))


def _name(db: Session, request: BuildingRequest) -> str:
    profile = db.get(Profile, request.requester_id) if request.requester_id else None
    return first_name(profile) or SOMEONE


def _view(
    db: Session, request: BuildingRequest, role: RequestRole, user_id: uuid.UUID, now: datetime
) -> RequestView:
    view = RequestView(request, role, _name(db, request))
    live = _is_live(request, now)
    if role == RequestRole.REQUESTER:
        view.found = _found(db, request)
        view.found_count = len(view.found)
        view.sent_to = len(_recipients(request))
        view.published = _published(db, request) if live else []
    else:  # the count, never which spots or whose
        view.found_count = _found_count(db, request)
        view.offered = any(item["user"] == str(user_id) for item in _offers(request))
        view.my_spots = _offerable(db, request, user_id) if live else []
    return view


def _get(db: Session, building: Building, request_id: uuid.UUID) -> BuildingRequest | None:
    return db.scalar(
        sa.select(BuildingRequest).where(
            BuildingRequest.id == request_id,
            BuildingRequest.building_id == building.id,
            BuildingRequest.kind == RequestKind.PARKING,
        )
    )


def _locked(db: Session, building: Building, request_id: uuid.UUID) -> BuildingRequest | None:
    return db.scalar(
        sa.select(BuildingRequest)
        .where(
            BuildingRequest.id == request_id,
            BuildingRequest.building_id == building.id,
            BuildingRequest.kind == RequestKind.PARKING,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _role_of(request: BuildingRequest, user_id: uuid.UUID, now: datetime) -> RequestRole | None:
    if request.requester_id == user_id:
        return RequestRole.REQUESTER
    if _reached(request, user_id, now):
        return RequestRole.RECIPIENT
    return None


def view(
    db: Session, building: Building, user_id: uuid.UUID, request_id: uuid.UUID, now: datetime
) -> RequestView:
    """For the requester and for those it reached. A closed one reads "כבר הסתדר"."""
    request = _get(db, building, request_id)
    role = _role_of(request, user_id, now) if request else None
    if request is None or role is None:
        raise ApiError(404, "REQUEST_NOT_FOUND")
    return _view(db, request, role, user_id, now)


@dataclass
class Overview:
    mine: list[RequestView]  # the caller's open requests
    incoming: list[RequestView]  # open requests the caller can still answer, nearest first
    muted_today: bool


def overview(db: Session, building: Building, profile: Profile, now: datetime) -> Overview:
    """Home's request card and screen 24."""
    user_id = profile.user_id
    rows = db.scalars(
        sa.select(BuildingRequest)
        .where(
            BuildingRequest.building_id == building.id,
            BuildingRequest.kind == RequestKind.PARKING,
            BuildingRequest.status == RequestStatus.OPEN,
        )
        .order_by(sa.func.lower(BuildingRequest.period), BuildingRequest.created_at)
    ).all()
    mine = [
        _view(db, row, RequestRole.REQUESTER, user_id, now)
        for row in rows
        if row.requester_id == user_id
    ]
    incoming = []
    for row in rows:
        if row.requester_id == user_id or not _is_live(row, now):
            continue
        if not _reached(row, user_id, now):
            continue
        item = _view(db, row, RequestRole.RECIPIENT, user_id, now)
        if item.can_offer:
            incoming.append(item)
    muted = request_prefs(profile, building).muted(now, zone_of(building))
    return Overview(mine, incoming, muted)


# --- a new request -------------------------------------------------------------------


@dataclass(frozen=True)
class RequestForm:
    start: datetime
    end: datetime
    quantity: int
    note: str | None = None
    for_guests: bool = False
    client_key: bytes | None = None  # app/api/idempotency.py


def _active_members(db: Session, building_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        db.scalars(
            sa.select(Role.user_id).where(
                Role.building_id == building_id, Role.status == MemberStatus.ACTIVE
            )
        )
    )


def choose_recipients(
    db: Session, building: Building, requester_id: uuid.UUID, period: Interval, now: datetime
) -> dict[uuid.UUID, datetime]:
    """Who is asked, and when each one hears (design 7.9 item 3)."""
    taken = occupancy(db, building.id, period)
    active = _active_members(db, building.id)
    owners: set[uuid.UUID] = set()
    for spot in building_spots(db, building.id):
        residents = residents_of(spot)
        if not spot.is_active or requester_id in residents:
            continue
        if taken.booked[spot.id] or taken.is_published(spot.id, period):
            continue  # booked, or the requester can simply book it
        owners |= residents & active
    owners.discard(requester_id)
    if not owners:
        return {}
    zone = zone_of(building)
    chosen: dict[uuid.UUID, datetime] = {}
    for profile in db.scalars(sa.select(Profile).where(Profile.user_id.in_(owners))):
        prefs = request_prefs(profile, building)
        if not prefs.enabled:
            continue
        at = first_delivery(prefs, now, zone)
        if at < period.start:  # hearing after the start helps nobody
            chosen[profile.user_id] = at
    return chosen


def _open_count(db: Session, building_id: uuid.UUID, user_id: uuid.UUID) -> int:
    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(BuildingRequest)
            .where(
                BuildingRequest.building_id == building_id,
                BuildingRequest.kind == RequestKind.PARKING,
                BuildingRequest.status == RequestStatus.OPEN,
                BuildingRequest.requester_id == user_id,
            )
        )
        or 0
    )


def create(
    db: Session, building: Building, user_id: uuid.UUID, form: RequestForm, now: datetime
) -> RequestView:
    # The membership row is locked first, as in booking, so two requests of one person
    # are counted one after the other.
    db.execute(
        sa.select(Role.id)
        .where(Role.building_id == building.id, Role.user_id == user_id)
        .with_for_update()
    )
    # A repeat of a request whose answer was lost (web CR-4): the first one, as it is now.
    if form.client_key is not None:
        earlier = db.scalar(
            sa.select(BuildingRequest).where(BuildingRequest.client_key == form.client_key)
        )
        if earlier is not None:
            return _view(db, earlier, RequestRole.REQUESTER, user_id, now)
    period = booking_period(building, form.start, form.end, now)
    if period.start <= now:
        raise ApiError(422, "REQUEST_STARTED")
    note = (form.note or "").strip() or None
    if not 1 <= form.quantity <= MAX_QUANTITY or (note and len(note) > NOTE_LENGTH):
        raise ApiError(422, "VALIDATION_ERROR")
    if _open_count(db, building.id, user_id) >= MAX_OPEN:
        raise ApiError(429, "TOO_MANY_REQUESTS")
    # Capped at what the future-bookings limit still allows, as in booking (CR-16).
    allowed = allowance_left(db, building, user_id, now)
    if allowed <= 0:
        raise ApiError(429, "LIMIT_REACHED")
    quantity = min(form.quantity, allowed)
    taken = occupancy(db, building.id, period)
    free = [
        spot
        for spot in building_spots(db, building.id)
        if bookable_by(spot, user_id) and taken.is_free(spot.id, period)
    ]
    if len(free) >= quantity:
        raise ApiError(409, "SPOTS_AVAILABLE")

    request = BuildingRequest(
        id=uuid.uuid4(),
        building_id=building.id,
        requester_id=user_id,
        kind=RequestKind.PARKING,
        status=RequestStatus.OPEN,
        note=note,
        quantity=quantity,
        period=period.as_range(),
        for_guests=form.for_guests,
        events=[],
        client_key=form.client_key,
    )
    db.add(request)
    db.flush()
    content = {
        "request": str(request.id),
        "count": quantity,
        "name": _name(db, request),
        "start": period.start.isoformat(),
        "end": period.end.isoformat(),
    }
    entries = []
    for recipient, at in choose_recipients(db, building, user_id, period, now).items():
        row = notify(
            db,
            recipient,
            "parking_request",
            content,
            building_id=building.id,
            now=now,
            deliver_after=at if at > now else None,
        )
        note = str(row.id) if row else None
        entries.append({"user": str(recipient), "at": at.isoformat(), "note": note})
    request.people = {"recipients": entries, "offers": []}
    _event(request, "created", now)
    db.commit()
    return _view(db, request, RequestRole.REQUESTER, user_id, now)


# --- closing -------------------------------------------------------------------------


def _close(db: Session, request: BuildingRequest, status: RequestStatus, now: datetime) -> None:
    """Close, and drop the notifications that were not sent yet (design 7.9 item 8)."""
    request.status = status
    _event(request, status.value, now)
    waiting = [uuid.UUID(item["note"]) for item in _recipients(request) if item.get("note")]
    if waiting:
        db.execute(
            sa.delete(Notification).where(
                Notification.id.in_(waiting),
                Notification.delivery == sa.text("'{}'::jsonb"),
            )
        )


def _require_live(db: Session, request: BuildingRequest, now: datetime) -> None:
    if request.status == RequestStatus.OPEN and request.requester_id is None:
        _close(db, request, RequestStatus.CANCELLED, now)  # the account was deleted
        db.commit()
    if not _is_live(request, now):
        raise ApiError(409, "REQUEST_CLOSED")


def cancel(
    db: Session, building: Building, user_id: uuid.UUID, request_id: uuid.UUID, now: datetime
) -> RequestView:
    """By the requester. Spots found so far stay booked."""
    request = _locked(db, building, request_id)
    if request is None or request.requester_id != user_id:
        raise ApiError(404, "REQUEST_NOT_FOUND")
    if request.status != RequestStatus.OPEN:
        raise ApiError(409, "REQUEST_CLOSED")
    _close(db, request, RequestStatus.CANCELLED, now)
    db.commit()
    return _view(db, request, RequestRole.REQUESTER, user_id, now)


def lock_open(db: Session, building_id: uuid.UUID, user_ids: Iterable[uuid.UUID]) -> None:
    """Lock these people's open parking requests, in id order. The paths where a resident
    leaves call it before they lock the spots, since ``departure`` closes the requests
    (app/services/locking.py)."""
    ids = list(user_ids)
    if not ids:
        return
    db.execute(
        sa.select(BuildingRequest.id)
        .where(
            BuildingRequest.building_id == building_id,
            BuildingRequest.requester_id.in_(ids),
            BuildingRequest.kind == RequestKind.PARKING,
            BuildingRequest.status == RequestStatus.OPEN,
        )
        .order_by(BuildingRequest.id)
        .with_for_update()
    )


def close_for_departure(
    db: Session, building_id: uuid.UUID, user_id: uuid.UUID, now: datetime
) -> int:
    """A resident left the building (tenant change): their open requests close. Spots
    found so far were booked in their name, so ``departure`` cancels them with the rest
    of their future bookings."""
    rows = db.scalars(
        sa.select(BuildingRequest)
        .where(
            BuildingRequest.building_id == building_id,
            BuildingRequest.requester_id == user_id,
            BuildingRequest.kind == RequestKind.PARKING,
            BuildingRequest.status == RequestStatus.OPEN,
        )
        .order_by(BuildingRequest.id)
        .with_for_update()
    ).all()
    for request in rows:
        _close(db, request, RequestStatus.CANCELLED, now)
    return len(rows)


def expire_requests(db: Session, now: datetime) -> int:
    """In the tick: an open request closes at its start, as partial or expired (7.9 item 9)."""
    rows = db.scalars(
        sa.select(BuildingRequest)
        .where(
            BuildingRequest.kind == RequestKind.PARKING,
            BuildingRequest.status == RequestStatus.OPEN,
            sa.func.lower(BuildingRequest.period) <= now,
        )
        .with_for_update(skip_locked=True)
    ).all()
    for request in rows:
        found = _found_count(db, request)
        _close(db, request, RequestStatus.PARTIAL if found else RequestStatus.EXPIRED, now)
    db.commit()
    return len(rows)


def _after_booking(db: Session, building: Building, request: BuildingRequest, now: datetime) -> int:
    """Close the request when it is filled, or when the requester may book no more.
    The requester's role row is locked (CR-16)."""
    db.flush()
    found = _found_count(db, request)
    if found >= (request.quantity or 0):
        _close(db, request, RequestStatus.FILLED, now)
    elif request.requester_id and allowance_left(db, building, request.requester_id, now) <= 0:
        _close(db, request, RequestStatus.PARTIAL, now)
    return found


def _made_with(db: Session, request: BuildingRequest, client_key: bytes | None) -> bool:
    """Whether an earlier call with this key booked through the request. Asked under the
    request's lock, so a repeat that ran alongside the first sees what the first made."""
    if client_key is None:
        return False
    found = sa.select(Booking.id).where(
        Booking.request_id == request.id, Booking.client_key == client_key
    )
    return db.scalar(found.limit(1)) is not None


def _lock_requester(db: Session, building: Building, request: BuildingRequest) -> None:
    """The requester's role row, so offers and their own bookings are counted against
    the limit one after the other (step 5 of app/services/locking.py)."""
    db.execute(
        sa.select(Role.id)
        .where(Role.building_id == building.id, Role.user_id == request.requester_id)
        .with_for_update()
    )


# --- answering -----------------------------------------------------------------------


def offer(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    request_id: uuid.UUID,
    spot_id: uuid.UUID | None,
    now: datetime,
    client_key: bytes | None = None,
) -> RequestView:
    """ "החנייה שלי פנויה": publish the period on the caller's spot and book it for the
    requester, in one transaction (design 7.9 item 6)."""
    request = _locked(db, building, request_id)
    if request is None or not _reached(request, user_id, now):
        raise ApiError(404, "REQUEST_NOT_FOUND")
    if _made_with(db, request, client_key):  # a repeat whose answer was lost (web CR-4)
        return _view(db, request, RequestRole.RECIPIENT, user_id, now)
    _require_live(db, request, now)
    requester = request.requester_id
    if requester is None:  # unreachable: _require_live
        raise ApiError(409, "REQUEST_CLOSED")
    if spot_id is None:
        options = _offerable(db, request, user_id)
        if not options:
            raise ApiError(409, "SPOT_TAKEN")
        if len(options) > 1:
            raise ApiError(422, "SPOT_REQUIRED")
        spot_id = options[0].id
    spot = held_spot(db, building.id, user_id, spot_id)  # locked from here on
    if not spot.is_active:
        raise ApiError(409, "SPOT_INACTIVE")
    _lock_requester(db, building, request)
    if allowance_left(db, building, requester, now) <= 0:
        # They booked elsewhere since asking (CR-16): the request can take no more.
        found = _found_count(db, request)
        _close(db, request, RequestStatus.PARTIAL if found else RequestStatus.EXPIRED, now)
        db.commit()
        raise ApiError(409, "REQUEST_CLOSED")
    period = _period(request)
    booked = occupancy(db, building.id, period, [spot.id]).booked[spot.id]
    if booked or not bookable_by(spot, requester):
        raise ApiError(409, "SPOT_TAKEN")
    add_window(db, spot, period, str(user_id))
    booking = Booking(
        building_id=building.id,
        spot_id=spot.id,
        user_id=requester,
        period=period.as_range(),
        status=BookingStatus.CONFIRMED,
        for_guest=request.for_guests,
        request_id=request.id,
        client_key=client_key,
        created_at=now,
    )
    try:
        with db.begin_nested():
            db.add(booking)
            db.flush()
    except sa.exc.IntegrityError as error:
        if not bookings.is_exclusion_violation(error):
            raise
        raise ApiError(409, "SPOT_TAKEN") from None  # nothing is committed
    _add_offer(request, user_id, booking, now)
    _event(request, "booked", now, spot=spot.number)
    found = _after_booking(db, building, request, now)
    content = {
        "request": str(request.id),
        "spot": spot.number,
        "found": found,
        "count": request.quantity,
        "start": period.start.isoformat(),
        "end": period.end.isoformat(),
    }
    notify(db, requester, "request_progress", content, building_id=building.id, now=now)
    db.commit()
    return _view(db, request, RequestRole.RECIPIENT, user_id, now)


def book_published(
    db: Session,
    building: Building,
    user_id: uuid.UUID,
    request_id: uuid.UUID,
    spot_ids: list[uuid.UUID],
    now: datetime,
    client_key: bytes | None = None,
) -> RequestView:
    """The requester books spots that were published after the request went out
    ("נמצאה חנייה", design 8.1 item 4). They count toward the request."""
    request = _locked(db, building, request_id)
    if request is None or request.requester_id != user_id:
        raise ApiError(404, "REQUEST_NOT_FOUND")
    if _made_with(db, request, client_key):  # a repeat whose answer was lost (web CR-4)
        return _view(db, request, RequestRole.REQUESTER, user_id, now)
    _require_live(db, request, now)
    missing = (request.quantity or 0) - _found_count(db, request)
    if not spot_ids or len(spot_ids) > missing:
        raise ApiError(422, "VALIDATION_ERROR")
    period = _period(request)
    result = bookings.book(
        db,
        building,
        user_id,
        BookingRequest(
            start=period.start,
            end=period.end,
            quantity=len(spot_ids),
            spot_ids=spot_ids,
            for_guest=request.for_guests,
            request_id=request.id,
            client_key=client_key,
        ),
        now,
        commit=False,
    )
    for booking in result.bookings:
        _event(request, "booked", now, spot=db.get_one(Spot, booking.spot_id).number)
    _after_booking(db, building, request, now)
    db.commit()
    return _view(db, request, RequestRole.REQUESTER, user_id, now)


# --- a window that was published (design 8.1 item 4) ---------------------------------


def notify_found(
    db: Session, building: Building, spot: Spot, window: Interval, now: datetime
) -> None:
    """Tell requesters whose open request the new window covers: "נמצאה חנייה"."""
    rows = db.scalars(
        sa.select(BuildingRequest).where(
            BuildingRequest.building_id == building.id,
            BuildingRequest.kind == RequestKind.PARKING,
            BuildingRequest.status == RequestStatus.OPEN,
            BuildingRequest.period.overlaps(window.as_range()),
        )
    ).all()
    for request in rows:
        requester = request.requester_id
        if requester is None or not _is_live(request, now) or not bookable_by(spot, requester):
            continue
        period = _period(request)
        if not occupancy(db, building.id, period, [spot.id]).is_free(spot.id, period):
            continue
        notify(
            db,
            requester,
            "request_spot_found",
            {
                "request": str(request.id),
                "spot": spot.number,
                "start": period.start.isoformat(),
                "end": period.end.isoformat(),
            },
            building_id=building.id,
            now=now,
            dedupe_key=f"found:{request.id}:{spot.id}",
        )
    db.commit()
