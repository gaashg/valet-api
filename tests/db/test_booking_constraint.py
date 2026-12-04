# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""bookings_no_overlap: the one rule in the database (design 5.2, 9.2, 14.2)."""

import threading
import uuid
from collections import Counter
from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.orm import Session

from app.models import Booking, Building, Profile, Spot
from app.models.enums import BookingStatus
from tests.db.conftest import slot

pytestmark = pytest.mark.db

EXCLUSION_VIOLATION = "23P01"
# Under load, PostgreSQL may break a wait between two conflicting inserts as a
# deadlock. That transaction is rolled back too: it is a refusal, like 23P01.
DEADLOCK = "40P01"


def book(
    db: Session,
    spot: Spot,
    period: Range[datetime],
    status: BookingStatus = BookingStatus.CONFIRMED,
    user: Profile | None = None,
) -> Booking:
    booking = Booking(
        building_id=spot.building_id,
        spot_id=spot.id,
        user_id=user.user_id if user else None,
        period=period,
        status=status,
    )
    db.add(booking)
    db.flush()
    return booking


def sqlstate(error: sa.exc.DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


def test_overlap_on_same_spot_is_rejected(db: Session, spots: list[Spot]) -> None:
    book(db, spots[0], slot(10, 12))
    with pytest.raises(sa.exc.IntegrityError) as info:
        book(db, spots[0], slot(11, 13))
    assert sqlstate(info.value) == EXCLUSION_VIOLATION


def test_booking_inside_another_is_rejected(db: Session, spots: list[Spot]) -> None:
    book(db, spots[0], slot(8, 18))
    with pytest.raises(sa.exc.IntegrityError):
        book(db, spots[0], slot(12, 12 + 1 / 6))  # 10 minutes


def test_back_to_back_bookings_are_allowed(db: Session, spots: list[Spot]) -> None:
    book(db, spots[0], slot(10, 12))
    book(db, spots[0], slot(12, 14))
    book(db, spots[0], slot(8, 10))
    db.commit()


def test_other_spot_is_independent(db: Session, spots: list[Spot]) -> None:
    book(db, spots[0], slot(10, 12))
    book(db, spots[1], slot(10, 12))
    db.commit()


@pytest.mark.parametrize("status", [BookingStatus.CANCELLED, BookingStatus.COMPLETED])
def test_finished_bookings_do_not_block(
    db: Session, spots: list[Spot], status: BookingStatus
) -> None:
    book(db, spots[0], slot(10, 12), status=status)
    book(db, spots[0], slot(10, 12))
    db.commit()


@pytest.mark.parametrize("status", [BookingStatus.ACTIVE, BookingStatus.OVERSTAY])
def test_holding_bookings_block(db: Session, spots: list[Spot], status: BookingStatus) -> None:
    book(db, spots[0], slot(10, 12), status=status)
    with pytest.raises(sa.exc.IntegrityError):
        book(db, spots[0], slot(11, 12))


def test_cancelling_frees_the_slot(db: Session, spots: list[Spot]) -> None:
    first = book(db, spots[0], slot(10, 12))
    first.status = BookingStatus.CANCELLED
    db.flush()
    book(db, spots[0], slot(10, 12))
    db.commit()


def test_reactivating_into_a_taken_slot_is_rejected(db: Session, spots: list[Spot]) -> None:
    cancelled = book(db, spots[0], slot(10, 12), status=BookingStatus.CANCELLED)
    book(db, spots[0], slot(10, 12))
    cancelled.status = BookingStatus.CONFIRMED
    with pytest.raises(sa.exc.IntegrityError):
        db.flush()


def test_savepoint_rolls_back_only_the_rejected_booking(db: Session, spots: list[Spot]) -> None:
    """Multi-spot booking (design 9.2): a rejected spot is skipped, the rest are kept."""
    book(db, spots[0], slot(10, 12))
    db.commit()

    booked = []
    for spot in spots:  # wants all three; spot 0 is taken
        try:
            with db.begin_nested():
                booked.append(book(db, spot, slot(11, 13)))
        except sa.exc.IntegrityError as error:
            assert sqlstate(error) == EXCLUSION_VIOLATION
    db.commit()

    assert [b.spot_id for b in booked] == [spots[1].id, spots[2].id]
    assert db.scalar(sa.select(sa.func.count()).select_from(Booking)) == 3


def test_concurrent_bookings_of_one_slot_let_exactly_one_win(
    engine: sa.Engine, db: Session, building: Building, spots: list[Spot]
) -> None:
    """Eight residents press "book" in the same instant. The database keeps one."""
    attempts = 8
    barrier = threading.Barrier(attempts)
    outcomes: list[str] = []
    lock = threading.Lock()
    spot_id = spots[0].id

    def attempt() -> None:
        try:
            with engine.connect() as connection:
                barrier.wait()
                connection.execute(
                    sa.insert(Booking.__table__).values(
                        id=uuid.uuid4(),
                        building_id=building.id,
                        spot_id=spot_id,
                        period=slot(18, 20),
                        status=BookingStatus.CONFIRMED.value,
                    )
                )
                connection.commit()
            result = "ok"
        except sa.exc.IntegrityError as error:
            result = sqlstate(error) or "integrity"
        except sa.exc.OperationalError as error:
            result = EXCLUSION_VIOLATION if sqlstate(error) == DEADLOCK else repr(error)
        except Exception as error:  # surfaced below through the outcome list
            result = repr(error)
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert Counter(outcomes) == {"ok": 1, EXCLUSION_VIOLATION: attempts - 1}
    assert db.scalar(sa.select(sa.func.count()).select_from(Booking)) == 1
