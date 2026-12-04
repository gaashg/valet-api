# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Slots, interval math and local time, including midnight and clock changes."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.timeslots import (
    Interval,
    ceil_slot,
    clip,
    daily_window,
    floor_slot,
    local_to_utc,
    local_today,
    nominal_length,
    subtract,
    total,
    union,
)

ISRAEL = ZoneInfo("Asia/Jerusalem")


def at(hour: int, minute: int = 0, day: int = 10) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def iv(start: datetime, end: datetime) -> Interval:
    return Interval(start, end)


def test_rounding_to_ten_minutes() -> None:
    assert floor_slot(at(10, 7)) == at(10, 0)
    assert ceil_slot(at(10, 7)) == at(10, 10)
    assert floor_slot(at(10, 10)) == ceil_slot(at(10, 10)) == at(10, 10)
    assert ceil_slot(at(23, 55)) == at(0, 0, day=11)
    assert floor_slot(datetime(2026, 12, 10, 10, 9, 59, 999, tzinfo=UTC)) == at(10, 0)
    # Any time zone in, UTC out.
    assert floor_slot(datetime(2026, 12, 10, 12, 7, tzinfo=ISRAEL)) == at(10, 0)
    assert Interval(at(10, 3), at(11, 51)).rounded_out() == Interval(at(10, 0), at(12, 0))


def test_naive_times_are_refused() -> None:
    with pytest.raises(ValueError):
        Interval(datetime(2026, 12, 10, 10), at(11))


def test_union_merges_overlapping_and_touching() -> None:
    assert union([iv(at(12), at(14)), iv(at(8), at(10)), iv(at(10), at(11))]) == [
        iv(at(8), at(11)),
        iv(at(12), at(14)),
    ]
    assert union([iv(at(8), at(12)), iv(at(9), at(10))]) == [iv(at(8), at(12))]
    assert union([iv(at(8), at(8))]) == []


def test_subtract_cuts_holes_and_edges() -> None:
    free = subtract([iv(at(8), at(17))], [iv(at(10), at(12))])
    assert free == [iv(at(8), at(10)), iv(at(12), at(17))]
    # Touching cuts leave the window whole; covering cuts leave nothing.
    assert subtract([iv(at(8), at(10))], [iv(at(10), at(12))]) == [iv(at(8), at(10))]
    assert subtract([iv(at(8), at(10))], [iv(at(7), at(11))]) == []
    assert subtract(
        [iv(at(8), at(17))], [iv(at(8), at(9)), iv(at(16), at(17)), iv(at(12), at(13))]
    ) == [iv(at(9), at(12)), iv(at(13), at(16))]


def test_clip_and_total() -> None:
    windows = [iv(at(6), at(9)), iv(at(11), at(20))]
    assert clip(windows, iv(at(8), at(12))) == [iv(at(8), at(9)), iv(at(11), at(12))]
    assert total(clip(windows, iv(at(8), at(12)))) == timedelta(hours=2)
    assert clip(windows, iv(at(9), at(11))) == []


def test_across_midnight() -> None:
    evening = iv(at(20), at(0, day=11))
    night = iv(at(0, day=11), at(6, day=11))
    assert union([evening, night]) == [iv(at(20), at(6, day=11))]
    assert subtract([iv(at(20), at(6, day=11))], [iv(at(23), at(1, day=11))]) == [
        iv(at(20), at(23)),
        iv(at(1, day=11), at(6, day=11)),
    ]


def test_local_days_in_israel() -> None:
    # 23:30 UTC on 10 December is already 11 December in Israel (UTC+2).
    assert local_today(at(23, 30), ISRAEL) == date(2026, 12, 11)
    assert local_to_utc(date(2026, 12, 10), time(8), ISRAEL) == at(6)


def test_rule_windows_follow_the_spring_clock_change() -> None:
    # Israel moves to summer time on Friday 26 March 2027, at 02:00 -> 03:00.
    before = daily_window(date(2027, 3, 25), time(8), time(17), ISRAEL)
    after = daily_window(date(2027, 3, 26), time(8), time(17), ISRAEL)
    assert before == Interval(
        datetime(2027, 3, 25, 6, tzinfo=UTC), datetime(2027, 3, 25, 15, tzinfo=UTC)
    )
    assert after == Interval(
        datetime(2027, 3, 26, 5, tzinfo=UTC), datetime(2027, 3, 26, 14, tzinfo=UTC)
    )
    # A skipped wall time moves forward: 02:30 doesn't exist that night, so it is 03:30.
    assert local_to_utc(date(2027, 3, 26), time(2, 30), ISRAEL) == datetime(
        2027, 3, 26, 0, 30, tzinfo=UTC
    )
    # The overnight window that crosses the change is an hour shorter.
    overnight = daily_window(date(2027, 3, 25), time(22), time(6), ISRAEL)
    assert overnight is not None and overnight.length == timedelta(hours=7)


def test_rule_windows_follow_the_autumn_clock_change() -> None:
    # Back to winter time on Sunday 31 October 2027, at 02:00 -> 01:00.
    overnight = daily_window(date(2027, 10, 30), time(22), time(6), ISRAEL)
    assert overnight is not None and overnight.length == timedelta(hours=9)
    after = daily_window(date(2027, 10, 31), time(8), time(17), ISRAEL)
    assert after == Interval(
        datetime(2027, 10, 31, 6, tzinfo=UTC), datetime(2027, 10, 31, 15, tzinfo=UTC)
    )
    # The repeated hour means its first occurrence (still summer time).
    assert local_to_utc(date(2027, 10, 31), time(1, 30), ISRAEL) == datetime(
        2027, 10, 30, 22, 30, tzinfo=UTC
    )


def test_rule_window_shapes() -> None:
    day = date(2026, 12, 10)
    until_midnight = daily_window(day, time(18), time(0), ISRAEL)
    assert until_midnight == Interval(at(16), at(22))
    whole_day = daily_window(day, time(0), time(0), ISRAEL)
    assert whole_day is not None and whole_day.length == timedelta(hours=24)
    assert nominal_length(time(22), time(6)) == timedelta(hours=8)
    assert nominal_length(time(0), time(0)) == timedelta(hours=24)
    assert nominal_length(time(8), time(8, 30)) == timedelta(minutes=30)
