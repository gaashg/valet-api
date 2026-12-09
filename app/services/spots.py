# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Who is assigned to which spot.

Assignments live encrypted inside each spot (``spots.assigned_residents``), so these
helpers load a building's spots and decrypt them in Python. A building has tens of
spots, so this is cheap.

Each entry is a resident's id as text, or ``{"user": id, "since": ISO time}`` with when
they were assigned to the spot (CR-23). Every reader accepts both, and a rewrite keeps
each remaining resident's entry as it was, so their time isn't reset.
"""

import csv
import io
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Role, Spot
from app.models.enums import MemberStatus
from app.services import audit


def building_spots(db: Session, building_id: uuid.UUID, *, for_update: bool = False) -> list[Spot]:
    query = sa.select(Spot).where(Spot.building_id == building_id).order_by(Spot.id)
    if for_update:
        query = query.with_for_update()
    return list(db.scalars(query))


def residents_of(spot: Spot) -> set[uuid.UUID]:
    """Everyone assigned to the spot, in any status. Since migration 0015 a pending
    member's spots wait on the request (``Role.requested_spots``), but one who joined
    before it, or a suspended member, is still assigned. So anything shown to other
    people, or sent to the owners, uses ``active_residents_of`` instead."""
    return set(_entries(spot))


def assigned_since(spot: Spot, user_id: uuid.UUID) -> datetime | None:
    """When the resident was assigned to the spot. None for an entry without a time."""
    entry = _entries(spot).get(user_id)
    if isinstance(entry, dict) and entry.get("since"):
        return datetime.fromisoformat(entry["since"])
    return None


type Entry = str | dict[str, str]


def _entries(spot: Spot) -> dict[uuid.UUID, Entry]:
    found: dict[uuid.UUID, Entry] = {}
    for entry in spot.assigned_residents or []:
        found[uuid.UUID(entry["user"] if isinstance(entry, dict) else entry)] = entry
    return found


def _store(spot: Spot, entries: dict[uuid.UUID, Entry]) -> None:
    # A new list, so it is saved.
    spot.assigned_residents = [entries[user_id] for user_id in sorted(entries)] or None


def only_active(db: Session, building_id: uuid.UUID, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """The ids among these that are active members of the building."""
    wanted = set(ids)
    if not wanted:
        return set()
    return set(
        db.scalars(
            sa.select(Role.user_id).where(
                Role.building_id == building_id,
                Role.user_id.in_(wanted),
                Role.status == MemberStatus.ACTIVE,
            )
        )
    )


def active_residents_of(db: Session, spot: Spot) -> set[uuid.UUID]:
    """The spot's owners as others see them: residents who are active members.
    Pending and suspended residents get no notifications about the spot, and bookers
    never see their names or phones (design 6.1)."""
    return only_active(db, spot.building_id, residents_of(spot))


def spots_held_by(spots: Iterable[Spot], user_id: uuid.UUID) -> list[Spot]:
    return [spot for spot in spots if user_id in residents_of(spot)]


def _new_entry(user_id: uuid.UUID, now: datetime) -> Entry:
    return {"user": str(user_id), "since": now.isoformat()}


def assign(spot: Spot, user_id: uuid.UUID, now: datetime) -> None:
    """Assign the resident to the spot from now. Already assigned: their time stays."""
    entries = _entries(spot)
    entries.setdefault(user_id, _new_entry(user_id, now))
    _store(spot, entries)


def unassign(spot: Spot, user_id: uuid.UUID) -> None:
    entries = _entries(spot)
    entries.pop(user_id, None)
    _store(spot, entries)


def spot_numbers(spots: Iterable[Spot]) -> list[str]:
    return sorted((spot.number for spot in spots), key=natural_key)


def natural_key(number: str) -> tuple[int, str]:
    return (int(number), "") if number.isdigit() else (10**9, number)


# --- spot management by the building admin (design 7.2, item 2) ------------------------


@dataclass
class SpotFields:
    """Editable fields. ``None`` means "keep"; an empty string clears a text field."""

    number: str | None = None
    floor: str | None = None
    entrance: str | None = None
    notes: str | None = None
    is_active: bool | None = None


def _blank_to_none(value: str) -> str | None:
    value = value.strip()
    return value or None


def _number_taken(
    db: Session, building_id: uuid.UUID, number: str, spot_id: uuid.UUID | None
) -> bool:
    query = sa.select(Spot.id).where(Spot.building_id == building_id, Spot.number == number)
    if spot_id is not None:
        query = query.where(Spot.id != spot_id)
    return db.scalar(query) is not None


def apply_fields(db: Session, spot: Spot, fields: SpotFields) -> list[str]:
    """Set the given fields. Returns the names of the fields that changed."""
    changed = []
    if fields.number is not None and fields.number != spot.number:
        if _number_taken(db, spot.building_id, fields.number, spot.id):
            raise ApiError(409, "SPOT_NUMBER_TAKEN")
        spot.number = fields.number
        changed.append("number")
    for name in ("floor", "entrance", "notes"):
        value = getattr(fields, name)
        if value is not None and _blank_to_none(value) != getattr(spot, name):
            setattr(spot, name, _blank_to_none(value))
            changed.append(name)
    if fields.is_active is not None and fields.is_active != spot.is_active:
        spot.is_active = fields.is_active
        changed.append("is_active")
    return changed


def add_spot(db: Session, building_id: uuid.UUID, admin_id: uuid.UUID, fields: SpotFields) -> Spot:
    if not fields.number:
        raise ApiError(422, "VALIDATION_ERROR")
    if _number_taken(db, building_id, fields.number, None):
        raise ApiError(409, "SPOT_NUMBER_TAKEN")
    spot = Spot(building_id=building_id, number=fields.number)
    apply_fields(db, spot, SpotFields(**{**vars(fields), "number": None}))
    db.add(spot)
    db.flush()
    audit.record(
        db,
        action="spot.add",
        entity="spot",
        entity_id=spot.id,
        building_id=building_id,
        actor_id=admin_id,
        change={"number": spot.number},
    )
    return spot


def get_spot(
    db: Session, building_id: uuid.UUID, spot_id: uuid.UUID, *, for_update: bool = False
) -> Spot:
    """A spot of this building. Another building's spot is "not found", like a missing one."""
    query = sa.select(Spot).where(Spot.id == spot_id, Spot.building_id == building_id)
    if for_update:
        query = query.with_for_update()
    spot = db.scalar(query)
    if spot is None:
        raise ApiError(404, "SPOT_NOT_FOUND")
    return spot


def set_residents(
    db: Session,
    building_id: uuid.UUID,
    admin_id: uuid.UUID,
    spot_id: uuid.UUID,
    user_ids: list[uuid.UUID],
    now: datetime,
) -> Spot:
    """Replace the residents assigned to a spot. Each must be a member of the building
    (pending, active or suspended). Several residents may share a spot (design 7.3)."""
    spot = get_spot(db, building_id, spot_id, for_update=True)
    wanted = set(user_ids)
    members = set(
        db.scalars(
            sa.select(Role.user_id).where(
                Role.building_id == building_id,
                Role.user_id.in_(wanted),
                Role.status != MemberStatus.LEFT,
            )
        )
    )
    if wanted - members:
        raise ApiError(404, "MEMBER_NOT_FOUND")
    entries = _entries(spot)
    before = set(entries)
    if wanted != before:
        _store(spot, {r: entries.get(r) or _new_entry(r, now) for r in wanted})
        audit.record(
            db,
            action="spot.residents",
            entity="spot",
            entity_id=spot.id,
            building_id=building_id,
            actor_id=admin_id,
            change={
                "added": sorted(str(r) for r in wanted - before),
                "removed": sorted(str(r) for r in before - wanted),
            },
        )
    return spot


# --- CSV import -------------------------------------------------------------------------

MAX_IMPORT_ROWS = 500
_HEADERS = {
    "number": "number",
    "מספר": "number",
    "מספר חנייה": "number",
    "floor": "floor",
    "קומה": "floor",
    "entrance": "entrance",
    "כניסה": "entrance",
    "notes": "notes",
    "הערות": "notes",
}
_COLUMNS = ("number", "floor", "entrance", "notes")
_LIMITS = {"number": 16, "floor": 16, "entrance": 32, "notes": 500}


class ImportProblem(StrEnum):
    NO_NUMBER = "no_number"
    TOO_LONG = "too_long"
    DUPLICATE = "duplicate"
    TOO_MANY_COLUMNS = "too_many_columns"
    TOO_MANY_ROWS = "too_many_rows"


@dataclass
class ImportResult:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    problems: list[tuple[int, ImportProblem]] = field(default_factory=list)


def _parse_csv(
    text: str,
) -> tuple[list[tuple[int, dict[str, str]]], list[tuple[int, ImportProblem]]]:
    """Rows as (line, {column: value}). The first row is a header if it names columns;
    otherwise the columns are number, floor, entrance, notes. Comma, semicolon or tab."""
    text = text.lstrip("﻿")  # Excel's byte order mark
    try:
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    lines = [(n, row) for n, row in enumerate(csv.reader(io.StringIO(text), dialect), 1)]
    lines = [(n, row) for n, row in lines if any(cell.strip() for cell in row)]
    columns: list[str | None] = list(_COLUMNS)
    if lines and any(cell.strip().lower() in _HEADERS for cell in lines[0][1]):
        columns = [_HEADERS.get(cell.strip().lower()) for cell in lines[0][1]]
        lines = lines[1:]
    rows, problems = [], []
    for n, row in lines:
        if len(row) > len(columns) and any(cell.strip() for cell in row[len(columns) :]):
            problems.append((n, ImportProblem.TOO_MANY_COLUMNS))
            continue
        values = {
            name: cell.strip() for name, cell in zip(columns, row, strict=False) if name is not None
        }
        rows.append((n, values))
    return rows, problems


def import_spots(
    db: Session, building_id: uuid.UUID, admin_id: uuid.UUID, text: str, *, apply: bool
) -> ImportResult:
    """Add new spots and update existing ones by number. An empty cell keeps the current
    value. Nothing is saved if any row has a problem, or when ``apply`` is false."""
    result = ImportResult()
    rows, result.problems = _parse_csv(text)
    if len(rows) > MAX_IMPORT_ROWS:
        result.problems.append((rows[MAX_IMPORT_ROWS][0], ImportProblem.TOO_MANY_ROWS))
        return result
    existing = {spot.number: spot for spot in building_spots(db, building_id, for_update=apply)}
    seen: set[str] = set()
    plan: list[tuple[str, SpotFields]] = []
    for n, values in rows:
        number = values.get("number", "")
        if not number:
            result.problems.append((n, ImportProblem.NO_NUMBER))
        elif any(len(values.get(k, "")) > limit for k, limit in _LIMITS.items()):
            result.problems.append((n, ImportProblem.TOO_LONG))
        elif number in seen:
            result.problems.append((n, ImportProblem.DUPLICATE))
        else:
            seen.add(number)
            fields = SpotFields(
                **{k: values[k] for k in ("floor", "entrance", "notes") if values.get(k)}
            )
            plan.append((number, fields))
    for number, fields in plan:
        spot = existing.get(number)
        if spot is None:
            result.created.append(number)
        elif any(
            getattr(fields, k) is not None and getattr(fields, k) != getattr(spot, k)
            for k in ("floor", "entrance", "notes")
        ):
            result.updated.append(number)
        else:
            result.unchanged.append(number)
    result.problems.sort()
    if not apply or result.problems:
        return result
    created = set(result.created)
    updated = set(result.updated)
    for number, fields in plan:
        if number in created:
            spot = Spot(building_id=building_id, number=number)
            apply_fields(db, spot, fields)
            db.add(spot)
        elif number in updated:
            apply_fields(db, existing[number], fields)
    audit.record(
        db,
        action="spot.import",
        entity="building",
        entity_id=building_id,
        building_id=building_id,
        actor_id=admin_id,
        change={"created": result.created, "updated": result.updated},
    )
    return result
