# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Setup commands for the system admin, run against DATABASE_URL.

    uv run python -m app.cli create-building "<name>"
    uv run python -m app.cli add-spots <building-id> 1 2 3 --floor -1
    uv run python -m app.cli grant-system-admin <email>
    uv run python -m app.cli make-building-admin <email> <building-id>
    uv run python -m app.cli create-storage-bucket
    uv run python -m app.cli gen-vapid-keys
    uv run python -m app.cli telegram-set-webhook https://<api-host>

The emails must belong to accounts that already signed up. Nothing personal is printed,
and no secret either: gen-vapid-keys writes the private key into .env, not the screen.
"""

import argparse
import re
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Building, Spot
from app.notify import channels as channel_config
from app.notify.webpush import generate_keys
from app.services import audit
from app.services.accounts import find_profile
from app.services.members import appoint_admin, new_join_code
from app.storage import StorageClient, StorageUnavailable, get_storage


class CliError(Exception):
    pass


def create_building(db: Session, name: str, join_code: str | None) -> str:
    building = Building(name=name, join_code=(join_code or new_join_code()).upper())
    db.add(building)
    db.flush()
    audit.record(db, action="building.create", entity="building", entity_id=building.id)
    return f"building {building.id}, join code {building.join_code}"


def add_spots(
    db: Session, building_id: uuid.UUID, numbers: Sequence[str], floor: str | None
) -> str:
    if db.get(Building, building_id) is None:
        raise CliError("no such building")
    existing = set(db.scalars(sa.select(Spot.number).where(Spot.building_id == building_id)))
    new = [n for n in dict.fromkeys(numbers) if n not in existing]
    db.add_all(Spot(building_id=building_id, number=n, floor=floor) for n in new)
    audit.record(
        db,
        action="spot.add",
        entity="building",
        entity_id=building_id,
        building_id=building_id,
        change={"spots": new},
    )
    return f"added {len(new)} spots, skipped {len(numbers) - len(new)} that exist"


def grant_system_admin(db: Session, email: str) -> str:
    profile = find_profile(db, email)
    if profile is None:
        raise CliError("no account with this email; sign up first")
    profile.is_system_admin = True
    audit.record(db, action="system_admin.grant", entity="profile", entity_id=profile.user_id)
    return f"user {profile.user_id} is now the system admin; log in with two-factor to use it"


def revoke_system_admin(db: Session, email: str) -> str:
    profile = find_profile(db, email)
    if profile is None or not profile.is_system_admin:
        raise CliError("no system admin with this email")
    profile.is_system_admin = False
    audit.record(db, action="system_admin.revoke", entity="profile", entity_id=profile.user_id)
    return f"user {profile.user_id} is no longer the system admin"


def make_building_admin(db: Session, email: str, building_id: uuid.UUID) -> str:
    profile = find_profile(db, email)
    if profile is None:
        raise CliError("no account with this email; sign up first")
    if db.get(Building, building_id) is None:
        raise CliError("no such building")
    appoint_admin(db, building_id, profile.user_id, actor_id=None)
    return f"user {profile.user_id} is a building admin; log in with two-factor to use it"


def create_storage_bucket(storage: StorageClient) -> str:
    try:
        created = storage.create_bucket()
    except StorageUnavailable as error:
        raise CliError(f"storage answered {error.status_code}") from None
    state = "created" if created else "already exists"
    return f"private bucket {storage.bucket} {state}"


def gen_vapid_keys(env_file: Path) -> str:
    """A new Web Push key pair, written into ``env_file``. Only the public key is printed.

    Refuses to replace a key that is set: browsers subscribed with the old public key
    would stop getting notifications until they subscribe again.
    """
    # newline="": keep the file's own line endings.
    text = env_file.read_text(encoding="utf-8", newline="") if env_file.exists() else ""
    if re.search(r"^VAPID_PRIVATE_KEY=[^\s#]", text, re.MULTILINE):
        raise CliError(f"VAPID_PRIVATE_KEY is already set in {env_file}")
    private, public = generate_keys()
    line = f"VAPID_PRIVATE_KEY={private}"
    empty = re.compile(r"^VAPID_PRIVATE_KEY=[ \t]*(?=\r?$)", re.MULTILINE)
    if empty.search(text):
        text = empty.sub(line, text, count=1)
    else:
        text += ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    env_file.write_text(text, encoding="utf-8", newline="")
    return (
        f"VAPID_PRIVATE_KEY written to {env_file}. Copy it to Vercel too, and set\n"
        "VAPID_SUBJECT to mailto:<the system Gmail address>.\n"
        f"public key (not secret): {public}"
    )


def telegram_set_webhook(api_url: str) -> str:
    """Telegram sends the bot's messages to ``<api_url>/api/internal/telegram``."""
    parts = urlsplit(api_url)
    if parts.scheme != "https" or not parts.hostname:
        raise CliError("the API address must start with https://")
    bot = channel_config.get_channels().telegram
    secret = get_settings().telegram_webhook_secret
    if bot is None or secret is None:
        raise CliError(
            "set TELEGRAM_BOT_TOKEN, TELEGRAM_BOT_USERNAME and TELEGRAM_WEBHOOK_SECRET first"
        )
    url = f"{api_url.rstrip('/')}/api/internal/telegram"
    if not bot.set_webhook(url, secret.get_secret_value()):
        raise CliError("Telegram refused the webhook")
    return f"webhook set: {url}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("create-building")
    p.add_argument("name")
    p.add_argument("--join-code")
    p = sub.add_parser("add-spots")
    p.add_argument("building_id", type=uuid.UUID)
    p.add_argument("numbers", nargs="+")
    p.add_argument("--floor")
    p = sub.add_parser("grant-system-admin")
    p.add_argument("email")
    p = sub.add_parser("revoke-system-admin", help="before deleting the system admin's account")
    p.add_argument("email")
    p = sub.add_parser("make-building-admin")
    p.add_argument("email")
    p.add_argument("building_id", type=uuid.UUID)
    sub.add_parser("create-storage-bucket", help="the private bucket for parking-lot plans")
    p = sub.add_parser("gen-vapid-keys", help="Web Push keys, written into .env")
    p.add_argument("--env-file", type=Path, default=Path(".env"))
    p = sub.add_parser("telegram-set-webhook", help="point the bot at this server")
    p.add_argument("api_url", help="the API's public address, such as https://<api-host>")
    return parser


def _default_session() -> Session:
    from app.db.session import get_engine

    return Session(get_engine(), expire_on_commit=False)


def main(
    argv: Sequence[str] | None = None,
    session: Callable[[], Session] | None = None,
    storage: Callable[[], StorageClient] = get_storage,
) -> int:
    args = _parser().parse_args(argv)
    no_database: dict[str, Callable[[], str]] = {
        "create-storage-bucket": lambda: create_storage_bucket(storage()),
        "gen-vapid-keys": lambda: gen_vapid_keys(args.env_file),
        "telegram-set-webhook": lambda: telegram_set_webhook(args.api_url),
    }
    if args.command in no_database:
        try:
            print(no_database[args.command]())
        except (CliError, RuntimeError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
        return 0
    with (session or _default_session)() as db:
        try:
            match args.command:
                case "create-building":
                    message = create_building(db, args.name, args.join_code)
                case "add-spots":
                    message = add_spots(db, args.building_id, args.numbers, args.floor)
                case "grant-system-admin":
                    message = grant_system_admin(db, args.email)
                case "revoke-system-admin":
                    message = revoke_system_admin(db, args.email)
                case _:
                    message = make_building_admin(db, args.email, args.building_id)
            db.commit()
        except CliError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
