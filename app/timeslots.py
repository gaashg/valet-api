# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Time on the server: the clock, 10-minute slots, local days and interval math.

Every period is UTC and half-open, ``[start, end)``, so 10:00-12:00 and 12:00-14:00
touch but don't overlap (design 5.3). The server rounds to 10-minute slots. Local
times exist only at the edges: rule expansion and "today" use the building's time zone.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends
from sqlalchemy.dialects.postgresql import Range

SLOT = timedelta(minutes=10)
DAY = timedelta(days=1)


# Buildings without a time zone use this one.
DEFAULT_TIMEZONE = "Asia/Jerusalem"


def utc_now() -> datetime:
    return datetime.now(UTC)


def get_now() -> datetime:
    """The request's "now". Tests override this dependency to move the clock."""
    return utc_now()


Now = Annotated[datetime, Depends(get_now)]


def floor_slot(moment: datetime) -> datetime:
    moment = moment.astimezone(UTC)
    return moment - (moment - datetime.min.replace(tzinfo=UTC)) % SLOT


def ceil_slot(moment: datetime) -> datetime:
    floored = floor_slot(moment)
    return floored if floored == moment else floored + SLOT


@dataclass(frozen=True, order=True)
class Interval:
    """A half-open UTC period. Empty or reversed intervals are not valid."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("interval times must be timezone-aware")

    @property
    def length(self) -> timedelta:
        return self.end - self.start

    @property
    def is_empty(self) -> bool:
        return self.end <= self.start

    def rounded_out(self) -> "Interval":
        """Start down and end up to whole slots, so the result covers the input."""
        return Interval(floor_slot(self.start), ceil_slot(self.end))

    def as_range(self) -> Range[datetime]:
        return Range(self.start, self.end, bounds="[)")

    @classmethod
    def of(cls, period: Range[datetime]) -> "Interval":
        if period.lower is None or period.upper is None:
            raise ValueError("unbounded period")
        return cls(period.lower.astimezone(UTC), period.upper.astimezone(UTC))


def union(intervals: Iterable[Interval]) -> list[Interval]:
    """Sorted, with overlapping or touching intervals merged into one."""
    merged: list[Interval] = []
    for current in sorted(i for i in intervals if not i.is_empty):
        if merged and current.start <= merged[-1].end:
            last = merged[-1]
            merged[-1] = Interval(last.start, max(last.end, current.end))
        else:
            merged.append(current)
    return merged


def subtract(base: Iterable[Interval], cuts: Iterable[Interval]) -> list[Interval]:
    """What is left of ``base`` after removing every ``cut``."""
    cut_list = union(cuts)
    left: list[Interval] = []
    for piece in union(base):
        start = piece.start
        for cut in cut_list:
            if cut.end <= start or cut.start >= piece.end:
                continue
            if cut.start > start:
                left.append(Interval(start, cut.start))
            start = max(start, cut.end)
        if start < piece.end:
            left.append(Interval(start, piece.end))
    return left


def clip(intervals: Iterable[Interval], window: Interval) -> list[Interval]:
    """The parts of ``intervals`` inside ``window``."""
    clipped = (
        Interval(max(i.start, window.start), min(i.end, window.end)) for i in union(intervals)
    )
    return [i for i in clipped if not i.is_empty]


def total(intervals: Iterable[Interval]) -> timedelta:
    return sum((i.length for i in union(intervals)), timedelta())


# --- local time ---------------------------------------------------------------------


def local_to_utc(day: date, at: time, zone: ZoneInfo) -> datetime:
    """A wall-clock time on a local day, in UTC.

    At the spring change a skipped time (02:00-02:59 in Israel) moves forward by the
    gap, so 02:30 becomes 03:30. At the autumn change a repeated time (01:00-01:59)
    means its first occurrence. Both follow Python's ``fold=0``.
    """
    return datetime.combine(day, at, tzinfo=zone).astimezone(UTC)


def local_today(now: datetime, zone: ZoneInfo) -> date:
    return now.astimezone(zone).date()


def daily_window(day: date, start: time, end: time, zone: ZoneInfo) -> Interval | None:
    """A rule's window on one local day, rounded to slots.

    An end at or before the start means the next day: 18:00-00:00 ends at midnight,
    22:00-06:00 runs overnight, and 00:00-00:00 is the whole day. ``None`` when a clock
    change leaves nothing.
    """
    end_day = day if end > start else day + DAY
    window = Interval(local_to_utc(day, start, zone), local_to_utc(end_day, end, zone))
    window = window.rounded_out()
    return None if window.is_empty else window


def nominal_length(start: time, end: time) -> timedelta:
    """A rule window's length on an ordinary day (no clock change)."""
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return timedelta(minutes=minutes if minutes > 0 else minutes + 24 * 60)
