# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""How much of Supabase's free 500 MB one building uses in a year (design review DR-14).

Local only, never deployed. Starts a throwaway portable PostgreSQL in a temp folder,
migrates it, and writes a year of one building's activity straight into the tables,
encrypted with the throwaway test keys from tests/conftest.py, at the rates below. Then
it runs the daily purge (services/retention.py) once, at the year's end, with the
default retention times, and prints each table's size with its indexes: before the
purge (a year, nothing deleted) and after it, with VACUUM FULL (what stays).

    uv run python -m devtools.estimate_volume [--residents 80] [--spots 40]
        [--bookings-per-day 30] [--days 365]

The rates are a busy building's, on purpose: an estimate that errs high. Per booking:
one window of free time; "spot_booked" to the owner and a reminder to the booker; a
thank-you for 3 in 10; 1 in 10 cancelled (one more notification) and 1 in 10 for a guest
(a guest link, "parked" and "left"). Each day also: 3 requests to the building, each
sent to 20 owners; 5 audit log entries; 20 security events; a day of rate hits. Each
month: 2 messages to the whole building and 2 invites. 10 spots have a weekly rule.

Not measured here: Supabase's own schemas (auth, storage, cron, realtime), pg_cron's
run history (cleaned to 7 days in ops/tick-schedule.sql) and the auth audit log (turned
off). The /system screen shows the real database's five largest tables, those included.
"""

import argparse
import os
import random
import secrets
import shutil
import tempfile
import uuid
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from tests import conftest as _test_env  # noqa: F401  (sets the throwaway test keys)

MB = 1024 * 1024
LIMIT_MB = 500
END = datetime(2027, 12, 1, 10, tzinfo=UTC)  # the purge runs at this moment

THANKS_SHARE = 0.3
CANCELLED_SHARE = 0.1
GUEST_SHARE = 0.1
REQUESTS_PER_DAY = 3
REQUEST_RECIPIENTS = 20
AUDIT_PER_DAY = 5
SECURITY_PER_DAY = 20
RATE_HITS_PER_DAY = 500
MESSAGES_PER_MONTH = 2
INVITES_PER_MONTH = 2
WEEKLY_RULES = 10

NAMES = ("דנה כהן", "נועה לוי", "אבי מזרחי", "רון פרץ", "מיכל אברהם", "יוסי ביטון")
MESSAGE = (
    "שלום לכולם, ביום שלישי בין 9:00 ל-13:00 יש עבודות ניקיון בחניון. "
    "נא לא להשאיר רכבים בקומה מינוס 1 בשעות האלה. תודה רבה ושבוע טוב!"
)


def push_subscription() -> dict[str, object]:
    token = secrets.token_urlsafe(110)
    return {
        "endpoint": f"https://fcm.googleapis.com/fcm/send/{token}",
        "keys": {"p256dh": secrets.token_urlsafe(65), "auth": secrets.token_urlsafe(16)},
        "added_at": END.isoformat(),
    }


def seed(db, residents: int, spot_count: int):
    """One building, its spots and its residents: one resident per spot, the rest none."""
    from sqlalchemy.dialects.postgresql import insert

    from app.models import Building, Profile, Role, Spot
    from app.models.enums import MemberRole, MemberStatus
    from app.privacy import PRIVACY_VERSION
    from app.security.runtime import get_email_hasher

    start = END - timedelta(days=400)
    building = Building(id=uuid.uuid4(), name="בניין ההערכה", join_code="VOLUME23")
    db.add(building)
    db.flush()
    people = []
    for n in range(residents):
        email = f"resident{n}@example.org"
        people.append(
            {
                "user_id": uuid.uuid4(),
                "full_name": NAMES[n % len(NAMES)],
                "phone": f"+97254{n:07d}",
                "email": email,
                "email_hash": get_email_hasher().hash(email),
                "push_subscriptions": [push_subscription() for _ in range(1 + n % 2)],
                "notification_prefs": {"spot_booked": True, "channels": ["push"]},
                "privacy_version": PRIVACY_VERSION,
                "privacy_accepted_at": start,
                "adult_confirmed_at": start,
                "created_at": start,
            }
        )
    db.execute(insert(Profile), people)
    ids = [p["user_id"] for p in people]
    db.execute(
        insert(Role),
        [
            {
                "user_id": user_id,
                "building_id": building.id,
                "role": MemberRole.BUILDING_ADMIN if n == 0 else MemberRole.RESIDENT,
                "status": MemberStatus.ACTIVE,
                "created_at": start,
                "status_changed_at": start,
            }
            for n, user_id in enumerate(ids)
        ],
    )
    spots = [
        {
            "id": uuid.uuid4(),
            "building_id": building.id,
            "number": str(n + 1),
            "floor": "-1" if n % 2 else "-2",
            "assigned_residents": [{"user": str(ids[n % residents]), "since": start.isoformat()}],
            "map_polygon": [[0.1, 0.1], [0.2, 0.1], [0.2, 0.3], [0.1, 0.3]],
            "created_at": start,
        }
        for n in range(spot_count)
    ]
    db.execute(insert(Spot), spots)
    db.commit()
    owners = {s["id"]: ids[n % residents] for n, s in enumerate(spots)}
    return building.id, ids, [s["id"] for s in spots], owners


def note(recipient, building_id, kind, content, at, rng):
    return {
        "id": uuid.uuid4(),
        "recipient_id": recipient,
        "building_id": building_id,
        "kind": kind,
        "content": content,
        "read_at": at + timedelta(hours=2) if rng.random() < 0.7 else None,
        "delivery": {"push": "sent", "state": "done"},
        "created_at": at,
    }


def a_day(db, rng, day, building_id, people, spots, owners, bookings_per_day):
    """One day's rows, written at once."""
    from sqlalchemy.dialects.postgresql import Range, insert

    from app.models import (
        Availability,
        Booking,
        BuildingRequest,
        GuestPass,
        Notification,
        SecurityEvent,
    )
    from app.models.enums import BookingActor, BookingStatus, RequestKind, RequestStatus
    from app.services import audit

    windows, bookings, passes, notes, requests, events = [], [], [], [], [], []
    for n in range(bookings_per_day):
        spot = spots[n % len(spots)]
        owner = owners[spot]
        booker = rng.choice([p for p in people if p != owner])
        start = day + timedelta(hours=5 + 6 * (n // len(spots)) + rng.choice((0, 1, 2)))
        end = start + timedelta(minutes=10 * rng.randint(6, 30))
        created = start - timedelta(hours=rng.randint(1, 30))
        windows.append(
            {
                "building_id": building_id,
                "spot_id": spot,
                "period": Range(start - timedelta(hours=1), end + timedelta(hours=1)),
                "created_by": "owner",
                "created_at": created - timedelta(hours=2),
            }
        )
        booking_id = uuid.uuid4()
        cancelled = rng.random() < CANCELLED_SHARE
        guest = not cancelled and rng.random() < GUEST_SHARE
        pass_id = None
        if guest:
            pass_id = uuid.uuid4()
            passes.append(
                {
                    "id": pass_id,
                    "building_id": building_id,
                    "created_by": booker,
                    "token_hash": secrets.token_bytes(32),
                    "expires_at": end + timedelta(hours=2),
                    "first_opened_at": start,
                    "open_count": 3,
                    "created_at": created,
                }
            )
        bookings.append(
            {
                "id": booking_id,
                "building_id": building_id,
                "spot_id": spot,
                "user_id": booker,
                "period": Range(start, end),
                "status": BookingStatus.CANCELLED if cancelled else BookingStatus.COMPLETED,
                "reminder_at": None if cancelled else end - timedelta(minutes=15),
                "for_guest": guest,
                "guest_pass_id": pass_id,
                "claimed_device_hash": secrets.token_bytes(32) if guest else None,
                "claimed_by": None if cancelled else BookingActor.GUEST if guest else None,
                "claimed_at": None if cancelled else start + timedelta(minutes=5),
                "vacated_by": None if cancelled else BookingActor.BOOKER,
                "vacated_at": None if cancelled else end - timedelta(minutes=10),
                "cancelled_at": created + timedelta(hours=1) if cancelled else None,
                "cancel_reason": "booker" if cancelled else None,
                "thanked_at": end if rng.random() < THANKS_SHARE else None,
                "client_key": secrets.token_bytes(32),
                "created_at": created,
                "updated_at": end,
            }
        )
        period = {
            "spot": str(n % len(spots) + 1),
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        notes.append(note(owner, building_id, "spot_booked", period, created, rng))
        if cancelled:
            notes.append(note(owner, building_id, "spot_booking_cancelled", period, created, rng))
            continue
        reminder = {**period, "booking": str(booking_id), "extend": False}
        kind = "guest_reminder" if guest else "booking_reminder"
        notes.append(note(booker, building_id, kind, reminder, end - timedelta(minutes=15), rng))
        if guest:
            for kind in ("guest_parked", "guest_vacated"):
                notes.append(note(booker, building_id, kind, period, start, rng))
        if bookings[-1]["thanked_at"]:
            thanks = {**period, "name": NAMES[0]}
            notes.append(note(owner, building_id, "spot_thanks", thanks, end, rng))

    for n in range(REQUESTS_PER_DAY):
        requester = rng.choice(people)
        start = day + timedelta(hours=12 + n)
        at = start - timedelta(hours=6)
        recipients = rng.sample([p for p in people if p != requester], REQUEST_RECIPIENTS)
        content = {
            "quantity": 1,
            "start": start.isoformat(),
            "end": (start + timedelta(hours=3)).isoformat(),
        }
        entries = []
        for user in recipients:
            row = note(user, building_id, "parking_request", content, at, rng)
            notes.append(row)
            entries.append({"user": str(user), "at": at.isoformat(), "note": str(row["id"])})
        offer = {
            "user": str(recipients[0]),
            "spot": str(spots[0]),
            "booking": str(uuid.uuid4()),
            "at": at.isoformat(),
        }
        notes.append(note(requester, building_id, "request_progress", content, at, rng))
        requests.append(
            {
                "building_id": building_id,
                "requester_id": requester,
                "kind": RequestKind.PARKING,
                "status": RequestStatus.FILLED,
                "quantity": 1,
                "period": Range(start, start + timedelta(hours=3)),
                "events": [
                    {"type": "created", "at": at.isoformat()},
                    {"type": "offered", "at": at.isoformat(), "count": 1},
                    {"type": "filled", "at": at.isoformat()},
                ],
                "people": {"recipients": entries, "offers": [offer]},
                "client_key": secrets.token_bytes(32),
                "created_at": at,
                "updated_at": at + timedelta(hours=1),
            }
        )

    for n in range(SECURITY_PER_DAY):
        events.append(
            {
                "kind": "login_failed",
                "building_id": building_id if n % 2 else None,
                "user_id": rng.choice(people) if n % 3 == 0 else None,
                "detail": {"route": "/api/auth/login"},
                "created_at": day + timedelta(minutes=37 * n),
            }
        )
    for n in range(AUDIT_PER_DAY):
        audit.record(
            db,
            action="booking.cancel" if n % 2 else "settings.update",
            entity="booking" if n % 2 else "building",
            entity_id=uuid.uuid4(),
            building_id=building_id,
            actor_id=people[0],
            change={"field": "booking_max_hours", "old": 12, "new": 10, "spot": "12"},
        )
    for row in db.new:
        row.created_at = day + timedelta(hours=9)

    for model, rows in (
        (Availability, windows),
        (GuestPass, passes),
        (Booking, bookings),
        (BuildingRequest, requests),
        (Notification, notes),
        (SecurityEvent, events),
    ):
        if rows:
            db.execute(insert(model), rows)


def a_month(db, rng, day, building_id, people, spots):
    from sqlalchemy.dialects.postgresql import insert

    from app.models import Invite, Notification
    from app.models.enums import InviteKind

    notes = []
    for n in range(MESSAGES_PER_MONTH):
        at = day + timedelta(days=10 * n, hours=8)
        notes += [
            note(p, building_id, "building_message", {"text": MESSAGE}, at, rng) for p in people
        ]
    db.execute(insert(Notification), notes)
    db.execute(
        insert(Invite),
        [
            {
                "building_id": building_id,
                "spot_ids": [rng.choice(spots)],
                "kind": InviteKind.ADD,
                "token_hash": secrets.token_bytes(32),
                "expires_at": day + timedelta(days=7),
                "invited_by": people[0],
                "used_at": day + timedelta(days=1),
                "used_by": rng.choice(people),
                "created_at": day,
            }
            for _ in range(INVITES_PER_MONTH)
        ],
    )


def rules(db, building_id, spots, first_day):
    """Weekly rules, and their windows of the coming WINDOW_DAYS days."""
    from sqlalchemy.dialects.postgresql import Range, insert

    from app.models import Availability, AvailabilityRule

    rows, windows = [], []
    for spot in spots[:WEEKLY_RULES]:
        rule_id = uuid.uuid4()
        rows.append(
            {
                "id": rule_id,
                "building_id": building_id,
                "spot_id": spot,
                "created_by": "owner",
                "weekdays": [0, 1, 2, 3, 4],
                "start_time": time(8),
                "end_time": time(17),
                "valid_from": first_day.date(),
                "skip_dates": [],
                "expanded_until": (END + timedelta(days=14)).date(),
                "created_at": first_day,
            }
        )
        day = first_day
        while day < END + timedelta(days=14):
            if day.weekday() < 5:
                period = Range(day + timedelta(hours=6), day + timedelta(hours=15))
                windows.append(
                    {
                        "building_id": building_id,
                        "spot_id": spot,
                        "period": period,
                        "rule_id": rule_id,
                        "created_by": "owner",
                        "created_at": day,
                    }
                )
            day += timedelta(days=1)
    db.execute(insert(AvailabilityRule), rows)
    db.execute(insert(Availability), windows)


def rate_hits(db, rng):
    from sqlalchemy.dialects.postgresql import insert

    from app.models import RateHit

    rows = [
        {
            "bucket": "login",
            "key": secrets.token_bytes(32),
            "at": END - timedelta(minutes=rng.randint(1, 600)),
        }
        for _ in range(RATE_HITS_PER_DAY)
    ]
    db.execute(insert(RateHit), rows)


SIZES = """
SELECT c.relname, pg_total_relation_size(c.oid), c.reltuples
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname <> 'alembic_version'
"""


def sizes(engine) -> dict[str, tuple[int, int]]:
    import sqlalchemy as sa

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(sa.text("VACUUM ANALYZE"))
        return {
            name: (int(size), max(int(rows), 0))
            for name, size, rows in connection.execute(sa.text(SIZES))
        }


def report(args, before, after, database_bytes) -> None:
    def mb(value: int) -> str:
        return f"{value / MB:8.2f}"

    print(
        f"\nOne building: {args.residents} residents, {args.spots} spots, {args.days} days, "
        f"{args.bookings_per_day} bookings a day.\n"
    )
    print(f"{'':<20}{'before the purge':>23}{'after it':>21}")
    print(f"{'table':<20}{'rows':>14}{'MB':>9}{'rows':>12}{'MB':>9}")
    for name in sorted(before, key=lambda t: -before[t][0]):
        (size, rows), (kept, kept_rows) = before[name], after[name]
        print(f"{name:<20}{rows:>14,}{mb(size):>9}{kept_rows:>12,}{mb(kept):>9}")
    total, kept = sum(s for s, _ in before.values()), sum(s for s, _ in after.values())
    print(f"{'total':<20}{'':>14}{mb(total):>9}{'':>12}{mb(kept):>9}")
    print(
        "\nThe whole database after the purge, with PostgreSQL's catalogs: "
        f"{database_bytes / MB:.1f} MB of {LIMIT_MB} MB "
        f"({100 * database_bytes / (LIMIT_MB * MB):.1f}%)."
    )
    print("Before the purge: nothing deleted in the whole period, the most a stopped purge leaves.")


def run(args) -> None:
    from app.config import normalize_database_url
    from devtools.portable_pg import PortableServer, find_bin_dir, free_port

    bin_dir = find_bin_dir()
    if bin_dir is None:
        raise SystemExit("No PostgreSQL: add the portable binaries (see tests/db/conftest.py)")
    folder = Path(tempfile.mkdtemp(prefix="valet-volume-"))
    server = PortableServer(bin_dir, folder / "data", free_port(), fast_and_unsafe=True)
    server.init()
    server.start()
    try:
        server.create_database("parking_volume")
        url = normalize_database_url(server.url("parking_volume"))
        os.environ["DATABASE_URL"] = url  # the purge's own session reads it
        os.environ.pop("RETENTION_DATABASE_URL", None)
        measure(args, url)
    finally:
        server.stop()
        shutil.rmtree(folder, ignore_errors=True)


def measure(args, url: str) -> None:
    import sqlalchemy as sa
    from sqlalchemy.orm import Session

    from app.db.session import create_db_engine
    from app.services import retention
    from tests.db.conftest import migrate

    engine = create_db_engine(url)
    migrate(engine)
    rng = random.Random(14)  # noqa: S311  (made-up data, the same in every run)
    first = (END - timedelta(days=args.days)).replace(hour=0)
    with Session(engine) as db:
        building_id, people, spots, owners = seed(db, args.residents, args.spots)
        rules(db, building_id, spots, first)
        day = first
        while day < END.replace(hour=0):
            a_day(db, rng, day, building_id, people, spots, owners, args.bookings_per_day)
            if day.day == 1:
                a_month(db, rng, day, building_id, people, spots)
                db.commit()
                print(f"{day:%Y-%m}", end=" ", flush=True)
            day += timedelta(days=1)
        rate_hits(db, rng)
        db.commit()
    before = sizes(engine)
    with Session(engine) as db:
        deleted = retention.purge(db, END)
    print(f"\nThe purge deleted {deleted:,} rows.")
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(sa.text("VACUUM FULL"))
    after = sizes(engine)
    with engine.connect() as connection:
        database_bytes = connection.scalar(sa.text("SELECT pg_database_size(current_database())"))
    engine.dispose()
    report(args, before, after, int(database_bytes))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--residents", type=int, default=80)
    parser.add_argument("--spots", type=int, default=40)
    parser.add_argument("--bookings-per-day", type=int, default=30)
    parser.add_argument("--days", type=int, default=365)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
