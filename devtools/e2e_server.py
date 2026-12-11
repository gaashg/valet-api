# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The real API, for the web app's end-to-end tests (parking-web/e2e). Local and CI only.

Never deployed: nothing in app/ imports it, and Vercel runs app.main.

- PostgreSQL: ``E2E_DATABASE_URL`` (CI; its database name must contain "e2e"), or a
  throwaway portable server in a temp folder, removed on exit.
- Supabase Auth, email and push are the in-memory fakes from tests/, and the keys are the
  throwaway test keys from tests/conftest.py. Nothing leaves the machine.
- Real time, so the browser and the server agree on "now".
- Routes under ``/__e2e``, only here: reset and seed the building, read an auth email.

    uv run python -m devtools.e2e_server [--port 8100] [--web http://localhost:3100]
"""

import argparse
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tests import conftest as _test_env  # noqa: F401  (sets the throwaway test keys)

WEB_ORIGIN = "http://localhost:3100"
PASSWORD = "e2e-password-1"  # noqa: S105  (a throwaway test account)
JOIN_CODE = "BLDG2345"
BUILDING_NAME = "בניין הבדיקות"

# key -> (email, full name, spot number or None, role, status)
PEOPLE = {
    "dana": ("dana@example.org", "דנה כהן", "7", "resident", "active"),
    "noa": ("noa@example.org", "נועה לוי", "12", "resident", "active"),
    "avi": ("avi@example.org", "אבי מזרחי", None, "building_admin", "active"),
    "ron": ("ron@example.org", "רון פרץ", None, "resident", "pending"),
}
SPOTS = ("7", "12", "15")


@contextmanager
def database() -> Iterator[str]:
    from app.config import normalize_database_url
    from devtools.portable_pg import PortableServer, find_bin_dir, free_port

    configured = os.environ.get("E2E_DATABASE_URL")
    if configured:
        if "e2e" not in configured.rsplit("/", 1)[-1]:
            raise SystemExit("E2E_DATABASE_URL must name a database containing 'e2e'")
        yield normalize_database_url(configured)
        return
    bin_dir = find_bin_dir()
    if bin_dir is None:
        raise SystemExit("No PostgreSQL: set E2E_DATABASE_URL or add portable binaries")
    # One fixed folder: a run that was killed (Playwright kills its servers) leaves its
    # PostgreSQL running, and the next run stops it here before starting fresh.
    data_dir = Path(tempfile.gettempdir()) / "valet-e2e" / "data"
    server = PortableServer(bin_dir, data_dir, free_port(), fast_and_unsafe=True)
    if server.initialized() and server.running():
        server.stop()
    shutil.rmtree(data_dir.parent, ignore_errors=True)
    server.init()
    server.start()
    try:
        server.create_database("parking_e2e")
        yield server.url("parking_e2e")
    finally:
        server.stop()
        shutil.rmtree(data_dir.parent, ignore_errors=True)


def build_app(database_url: str, web_origin: str):
    os.environ["DATABASE_URL"] = database_url
    os.environ["APP_BASE_URL"] = web_origin
    # No time floor on login and the email routes: the browser tests would wait seconds.
    os.environ["AUTH_EMAIL_FLOOR_SECONDS"] = "0"
    os.environ["AUTH_LOGIN_FLOOR_SECONDS"] = "0"

    import sqlalchemy as sa
    from fastapi import APIRouter, HTTPException
    from sqlalchemy.orm import Session

    from app.auth.access import get_token_verifier
    from app.auth.gotrue import get_gotrue, get_gotrue_factory
    from app.db.session import create_db_engine, get_session
    from app.mail.sender import get_mailer
    from app.main import create_app
    from app.models import Base, Building, Profile, Role, Spot
    from app.models.enums import MemberRole, MemberStatus

    # The seeded people agreed to the current privacy policy (open issue 29).
    from app.privacy import PRIVACY_VERSION
    from app.ratelimit import ALL_REQUESTS, PASS_FAILURES, PASS_REQUESTS
    from app.security.runtime import get_email_hasher
    from app.services import availability
    from app.services.accounts import alias_of
    from app.services.spots import assign
    from app.timeslots import floor_slot
    from tests.auth_helpers import fake_verifier
    from tests.db.conftest import LONG_AGO, migrate
    from tests.fake_gotrue import TOTP_CODE, FakeGoTrue, FakeUser
    from tests.fake_mail import FakeMailer

    engine = create_db_engine(database_url)
    migrate(engine)

    class State:
        gotrue = FakeGoTrue()
        mailer = FakeMailer()

    def session() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as db:
            yield db

    app = create_app()
    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_token_verifier] = fake_verifier
    app.dependency_overrides[get_gotrue] = lambda: State.gotrue.client
    app.dependency_overrides[get_gotrue_factory] = lambda: lambda: State.gotrue.client
    app.dependency_overrides[get_mailer] = lambda: State.mailer

    e2e = APIRouter(prefix="/__e2e")

    @e2e.post("/reset")
    def reset(free_minutes: int = 240) -> dict[str, object]:
        """Empty every table and the fakes, then seed one building. Returns its facts."""
        tables = ", ".join(Base.metadata.tables)
        with engine.begin() as connection:
            connection.execute(sa.text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        State.gotrue = FakeGoTrue()
        State.mailer = FakeMailer()
        for limiter in (ALL_REQUESTS, PASS_REQUESTS, PASS_FAILURES):
            limiter.reset()

        now = datetime.now(UTC)
        with Session(engine, expire_on_commit=False) as db:
            building = Building(name=BUILDING_NAME, join_code=JOIN_CODE, named_at=now)
            db.add(building)
            db.flush()
            spots = {n: Spot(building_id=building.id, number=n, floor="-1") for n in SPOTS}
            db.add_all(spots.values())
            people: dict[str, uuid.UUID] = {}
            for key, (email, name, spot, role, status) in PEOPLE.items():
                profile = Profile(
                    user_id=uuid.uuid4(),
                    full_name=name,
                    phone="+972541234567",
                    email=email,
                    email_hash=get_email_hasher().hash(email),
                    privacy_version=PRIVACY_VERSION,
                    privacy_accepted_at=now,
                    adult_confirmed_at=now,
                )
                db.add(profile)
                db.add(
                    Role(
                        user_id=profile.user_id,
                        building_id=building.id,
                        role=MemberRole(role),
                        status=MemberStatus(status),
                    )
                )
                if spot:
                    assign(spots[spot], profile.user_id, LONG_AGO)
                user = FakeUser(str(profile.user_id), alias_of(profile), PASSWORD, confirmed=True)
                if role == "building_admin":
                    user.factors.append(
                        {"id": str(uuid.uuid4()), "factor_type": "totp", "status": "verified"}
                    )
                State.gotrue.users[user.id] = user
                people[key] = profile.user_id
            db.commit()
            if free_minutes:
                start = floor_slot(now)
                availability.publish(
                    db,
                    building,
                    people["noa"],
                    spots["12"].id,
                    start,
                    start + timedelta(minutes=free_minutes),
                    now,
                )
            return {
                "password": PASSWORD,
                "totp": TOTP_CODE,
                "join_code": JOIN_CODE,
                "building": BUILDING_NAME,
                "people": {key: value[0] for key, value in PEOPLE.items()},
                "spots": {n: str(spot.id) for n, spot in spots.items()},
            }

    @e2e.post("/forget-consent")
    def forget_consent(person: str) -> None:
        """As if this seeded person never agreed to the privacy policy (design review DR-16)."""
        email = PEOPLE[person][0]
        with Session(engine) as db:
            profile = db.scalar(
                sa.select(Profile).where(Profile.email_hash == get_email_hasher().hash(email))
            )
            if profile is None:
                raise HTTPException(404)
            profile.privacy_version = None
            profile.privacy_accepted_at = None
            profile.adult_confirmed_at = None
            db.commit()

    @e2e.post("/forget-name")
    def forget_name() -> None:
        """As if no building admin saved the name yet: a new building (2026-12-11)."""
        with Session(engine) as db:
            db.execute(sa.update(Building).values(named_at=None))
            db.commit()

    @e2e.post("/forget-factor")
    def forget_factor(person: str) -> None:
        """As if this seeded person never set up two-factor login: a new admin (issue 16)."""
        email = PEOPLE[person][0]
        with Session(engine) as db:
            user_id = db.scalar(
                sa.select(Profile.user_id).where(
                    Profile.email_hash == get_email_hasher().hash(email)
                )
            )
        if user_id is None:
            raise HTTPException(404)
        State.gotrue.users[str(user_id)].factors.clear()

    @e2e.get("/email")
    def last_email(to: str) -> dict[str, str]:
        """The last auth email Supabase would have sent this address: its link token and code."""
        with Session(engine) as db:
            profile = db.scalar(
                sa.select(Profile).where(Profile.email_hash == get_email_hasher().hash(to))
            )
            if profile is None:
                raise HTTPException(404)
            sent = [e for e in State.gotrue.emails if e.user_id == str(profile.user_id)]
            if not sent:
                raise HTTPException(404)
            return {"type": sent[-1].type, "token_hash": sent[-1].token_hash, "code": sent[-1].code}

    @e2e.get("/mail")
    def last_mail(to: str) -> dict[str, str]:
        """The last email the API itself sent this address (not Supabase's): its text, and
        the first 6-digit code in it, such as a join request's email code (open issue 13)."""
        sent = [email for address, email in State.mailer.sent if address == to]
        if not sent:
            raise HTTPException(404)
        code = re.search(r"\b(\d{6})\b", sent[-1].text)
        return {
            "subject": sent[-1].subject,
            "text": sent[-1].text,
            "code": code.group(1) if code else "",
        }

    app.include_router(e2e)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--web", default=WEB_ORIGIN, help="the web app's origin, for email links")
    args = parser.parse_args()

    import uvicorn

    with database() as url:
        app = build_app(url, args.web)
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
