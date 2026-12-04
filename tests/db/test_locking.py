# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.


"""The lock order (app/services/locking.py, CR-5): a resident leaving at the same moment
as a booking or an offer that involves them never deadlocks, and a deadlock that still
happens is a 409 the person can retry.

Each race pauses both sides right after the first lock they took in the old order, until
the other side gets there too. In the old order each then held a row the other needed.
In the right order the second side waits for the first one's lock before its pause, so
the first side's pause times out and it finishes first.
"""

import contextlib
import threading
from collections.abc import Callable

import psycopg
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Booking, Building, Profile, Role, Spot
from app.models.enums import BookingStatus, MemberStatus
from app.services import bookings, members, parking_requests
from tests.auth_helpers import bearer
from tests.db.conftest import Clock
from tests.db.notify_helpers import at, free, iso, make_people

pytestmark = pytest.mark.db

PAUSE = 2.0  # seconds a side waits for the other at its pause


@pytest.fixture
def people(db: Session, building: Building, spots: list[Spot], clock: Clock) -> dict[str, Profile]:
    return make_people(db, building, spots)


def _pause_before(monkeypatch: pytest.MonkeyPatch, *targets: tuple[object, str]) -> None:
    barrier = threading.Barrier(2)

    def paused(real: Callable) -> Callable:
        def wrapper(*args, **kwargs):
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait(timeout=PAUSE)
            return real(*args, **kwargs)

        return wrapper

    for module, name in targets:
        monkeypatch.setattr(module, name, paused(getattr(module, name)))


def _together(app: FastAPI, *calls: Callable[[TestClient], object]) -> list[tuple[int, str]]:
    """Run the calls at once, each on its own connection. Returns (status, code) each."""
    start = threading.Barrier(len(calls))
    results: list[tuple[int, str]] = [(0, "")] * len(calls)

    def run(index: int, call: Callable) -> None:
        client = TestClient(app)
        start.wait()
        try:
            response = call(client)
            body = response.json() if response.content else {}
            results[index] = (response.status_code, body.get("code", ""))
        except Exception as error:  # a deadlock without the handler: surfaced here
            results[index] = (500, type(error).__name__)

    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results


def _leave(admin: Profile, user: Profile) -> Callable[[TestClient], object]:
    return lambda client: client.post(
        f"/api/admin/members/{user.user_id}/left", headers=bearer(admin.user_id, aal="aal2")
    )


def test_booking_while_the_admin_marks_the_booker_as_left(
    app: FastAPI,
    clock: Clock,
    db: Session,
    people: dict[str, Profile],
    spots: list[Spot],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old order: the booking held the booker's role and waited for the spots; the
    admin held the spots and waited for the role."""
    free(db, spots[0], at(10), at(12))
    booker = people["booker"]
    body = {"start": iso(at(10)), "end": iso(at(11)), "spot_ids": [str(spots[0].id)]}
    _pause_before(monkeypatch, (bookings, "open_booking_count"), (members, "_lock_role"))

    booked, left = _together(
        app,
        lambda client: client.post("/api/bookings", json=body, headers=bearer(booker.user_id)),
        _leave(people["admin"], booker),
    )

    assert left == (204, ""), left
    # Booked first and then cancelled by the leaving, or refused after it: never kept.
    assert booked in {(200, ""), (403, "NOT_ACTIVE_MEMBER")}, booked
    db.expire_all()
    role = db.scalar(sa.select(Role).where(Role.user_id == booker.user_id))
    assert role is not None and role.status == MemberStatus.LEFT
    kept = db.scalars(
        sa.select(Booking).where(
            Booking.user_id == booker.user_id, Booking.status == BookingStatus.CONFIRMED
        )
    ).all()
    assert kept == []


def test_an_offer_while_the_admin_marks_the_requester_as_left(
    app: FastAPI,
    clock: Clock,
    db: Session,
    people: dict[str, Profile],
    spots: list[Spot],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old order: the offer held the request and waited for the owner's spot; the
    admin held the spots and waited for the request, to close it."""
    booker = people["booker"]
    period = {"start": iso(at(16)), "end": iso(at(18)), "quantity": 1}
    response = TestClient(app).post("/api/requests", json=period, headers=bearer(booker.user_id))
    assert response.status_code == 200, response.text
    request_id = response.json()["id"]
    _pause_before(monkeypatch, (parking_requests, "_require_live"), (members, "_lock_role"))

    offered, left = _together(
        app,
        lambda client: client.post(
            f"/api/requests/{request_id}/offer", json={}, headers=bearer(people["owner7"].user_id)
        ),
        _leave(people["admin"], booker),
    )

    assert left == (204, ""), left
    assert offered in {(200, ""), (409, "REQUEST_CLOSED")}, offered
    db.expire_all()
    kept = db.scalars(
        sa.select(Booking).where(
            Booking.user_id == booker.user_id, Booking.status == BookingStatus.CONFIRMED
        )
    ).all()
    assert kept == []


def test_a_deadlock_is_a_409_to_try_again(
    client: TestClient, people: dict[str, Profile], monkeypatch: pytest.MonkeyPatch
) -> None:
    def deadlock(*args, **kwargs):
        raise sa.exc.OperationalError("SELECT", {}, psycopg.errors.DeadlockDetected("deadlock"))

    monkeypatch.setattr(bookings, "book", deadlock)
    body = {"start": iso(at(10)), "end": iso(at(11))}

    response = client.post("/api/bookings", json=body, headers=bearer(people["booker"].user_id))

    assert response.status_code == 409
    assert response.json()["code"] == "TRY_AGAIN"


def test_other_database_errors_are_not_retried(
    client: TestClient, people: dict[str, Profile], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args, **kwargs):
        raise sa.exc.OperationalError("SELECT", {}, psycopg.errors.AdminShutdown("gone"))

    monkeypatch.setattr(bookings, "book", broken)
    body = {"start": iso(at(10)), "end": iso(at(11))}

    response = client.post("/api/bookings", json=body, headers=bearer(people["booker"].user_id))
    assert (response.status_code, response.json()["code"]) == (500, "INTERNAL_ERROR")
