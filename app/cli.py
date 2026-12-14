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
    uv run python -m app.cli end-all-sessions
    uv run python -m app.cli list-deletions > deletions.txt
    uv run python -m app.cli reapply-deletions deletions.txt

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
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth.access import ALL_SESSIONS_ENDED_KEY
from app.auth.gotrue import AuthServiceUnavailable, GoTrueClient, get_gotrue
from app.config import get_settings
from app.errors import ApiError
from app.mail.sender import Mailer, get_mailer
from app.models import Building, JoinRequest, Spot, SystemSetting
from app.notify import channels as channel_config
from app.notify.webpush import generate_keys
from app.security.runtime import get_email_hasher, get_field_cipher
from app.services import (
    audit,
    deletion,
    deletion_journal,
    email_change,
    join_requests,
    rotation,
    security_events,
)
from app.services.accounts import find_profile
from app.services.buildings import clean_building_name
from app.services.members import appoint_admin, new_join_code
from app.storage import StorageClient, StorageUnavailable, get_storage
from app.timeslots import utc_now


class CliError(Exception):
    pass


def create_building(db: Session, name: str, join_code: str | None) -> str:
    """The name is a working name: the building admin keeps or changes it in the app."""
    try:
        name = clean_building_name(name)
    except ValueError as error:
        raise CliError(str(error)) from None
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


def reencrypt_fields(db: Session, check: bool) -> str:
    try:
        report = rotation.reencrypt_fields(db, check=check)
    except rotation.RotationError as error:
        raise CliError(str(error)) from None
    active = get_field_cipher().active_version
    lines = []
    for name, versions in report.versions.items():
        if versions:
            counts = ", ".join(f"key {v}: {n}" for v, n in sorted(versions.items()))
            done = report.reencrypted[name]
            lines.append(f"{name}: {counts}" + (f" (re-encrypted {done})" if done else ""))
    stale = report.stale(active)
    if check:
        lines.append(f"every value decrypts. {stale} values are not on key {active}")
    else:
        lines.append(
            f"every value is on key {active}. Keep the older keys until the last backup "
            "made with them has expired (8 weeks), then remove them"
        )
    return "\n".join(lines)


def rehash_emails(db: Session, check: bool, gotrue: Callable[[], GoTrueClient]) -> str:
    try:
        report = rotation.rehash_emails(db, None if check else gotrue(), check=check)
    except rotation.RotationError as error:
        raise CliError(f"{error}. Run again to continue") from None
    except AuthServiceUnavailable:
        raise CliError("Supabase Auth is not answering. Run again to continue") from None
    except RuntimeError as error:  # Supabase Auth isn't configured
        raise CliError(str(error)) from None
    active = get_email_hasher().active_version
    if check:
        return f"{report.total} accounts, {report.stale} hashed with an older key than {active}"
    return (
        f"{report.rehashed} of {report.total} accounts moved to key {active} "
        f"({report.not_in_auth} had no Supabase Auth user). Remove the older keys now"
    )


def make_building_admin(
    db: Session,
    email: str,
    building_id: uuid.UUID,
    gotrue: Callable[[], GoTrueClient],
    mailer: Callable[[], Mailer],
) -> str:
    """Appoint a building admin. The building's first admin has no account yet: they asked
    to join, and there is no admin to approve them. Then this approves their join request
    (the account is made, as an admin's approval makes it), appoints them, and sends the
    welcome email with the link to choose a password."""
    building = db.get(Building, building_id)
    if building is None:
        raise CliError("no such building")
    profile = find_profile(db, email)
    if profile is not None:
        appoint_admin(db, building_id, profile.user_id, actor_id=None, now=utc_now())
        return f"user {profile.user_id} is a building admin; log in with two-factor to use it"
    request = db.scalar(
        sa.select(JoinRequest).where(
            JoinRequest.building_id == building_id,
            JoinRequest.email_hash.in_(get_email_hasher().candidates(email)),
        )
    )
    if request is None:
        raise CliError(
            "no account or join request with this email in this building; ask to join "
            "first (or EMAIL_HASH_KEYS is not this database's)"
        )
    if not get_settings().app_base_url.startswith("https://"):
        raise CliError(
            "APP_BASE_URL must be the app's https address: the welcome email links there"
        )
    now = utc_now()
    client = gotrue()
    try:
        answered = join_requests.approve(db, client, building, None, request.id, now)
    except ApiError as error:
        raise CliError(f"approving the join request failed: {error.code}") from None
    if answered is None:  # the email got an account meanwhile; nothing is committed
        raise CliError("the email has an account now; run the command again")
    appoint_admin(db, building_id, request.id, actor_id=None, now=now)
    try:
        db.commit()
    except Exception:
        db.rollback()
        client.admin_delete_user(request.id)  # made in Supabase, but not here: take it back
        raise
    join_requests.send_answer(db, client, mailer(), answered, now)
    return (
        f"user {request.id}: the join request is approved, and the user is a building admin. "
        "The welcome email has a link to choose a password; then log in with two-factor"
    )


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


def email_link(db: Session, email: str) -> str:
    """A one-time link to change an account's email address (decision 30), for someone
    who lost access to it. Building admins make it for residents in the app; an admin's
    account gets it only here. Pass it to the person yourself, after making sure it is
    them. The caller commits."""
    profile = find_profile(db, email)
    if profile is None:
        raise CliError("no account with this email")
    db.refresh(profile, with_for_update=True)
    url, expires_at = email_change.make_link(
        db, profile, building_id=None, actor_id=None, now=utc_now()
    )
    return (
        f"one-time link for user {profile.user_id}, until {expires_at:%Y-%m-%d %H:%M} UTC:\n{url}"
    )


def end_all_sessions(db: Session) -> str:
    """The kill switch, for a leak (DR-8 item 6). The caller commits.

    Every session that began before now is refused: ``get_caller`` compares the login
    time in the token's "amr", which a refresh keeps, with this moment. Deleting
    ``auth.sessions`` also revokes the refresh tokens; if this role may not, the output
    says so, and the login time check still holds. Everyone logs in again.
    """
    now = utc_now()  # the real clock: it is compared with the tokens' times
    ended = int(now.timestamp())
    db.execute(
        insert(SystemSetting)
        .values(key=ALL_SESSIONS_ENDED_KEY, value=ended)
        .on_conflict_do_update(index_elements=["key"], set_={"value": ended, "updated_at": now})
    )
    security_events.record(db, security_events.ALL_SESSIONS_ENDED, now)
    try:
        with db.begin_nested():
            deleted = db.execute(sa.text("DELETE FROM auth.sessions")).rowcount
    except sa.exc.DBAPIError as error:
        return (
            "every session that began before now is refused. Deleting auth.sessions failed "
            f"({type(error.orig).__name__}): delete them in the Supabase dashboard too "
            "(Authentication > Users > sign out), or as a role that may."
        )
    return f"every session that began before now is refused; {deleted} deleted in auth.sessions"


UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def list_deletions(db: Session) -> str:
    """Before a restore, against the database that is still there: keep the output. The
    lines are the same as the system admin's Telegram lines (DR-6)."""
    found = deletion_journal.lines(db)
    return "\n".join(found) if found else "the deletion journal is empty"


def reapply_deletions(db: Session, text: str, gotrue: Callable[[], GoTrueClient]) -> str:
    """After a restore (its steps live with the backup, in a private repo): delete again
    the ids in ``text`` (the output of list-deletions, or the Telegram lines pasted into a
    file) and those in this database's journal. No one is notified. Safe to run again."""
    wanted = {uuid.UUID(found) for found in UUID_PATTERN.findall(text)}
    wanted |= set(deletion_journal.ids(db))
    try:
        auth = gotrue()
    except RuntimeError as error:  # it deletes in Supabase Auth too
        raise CliError(str(error)) from None
    result = deletion.reapply(db, wanted, gotrue=auth, now=utc_now())
    message = (
        f"{len(wanted)} ids: {result.deleted} deleted, {result.gone} already gone, "
        f"{result.skipped} skipped (the system admin: revoke the flag first), "
        f"{result.failed} failed"
    )
    return message + (" (Supabase Auth refused: run again)" if result.failed else "")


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
    p = sub.add_parser("reencrypt-fields", help="after adding a field encryption key")
    p.add_argument("--check", action="store_true", help="count per key, and check all decrypt")
    p = sub.add_parser("rehash-emails", help="after adding an email hash key")
    p.add_argument("--check", action="store_true", help="only count old hashes")
    p = sub.add_parser("gen-vapid-keys", help="Web Push keys, written into .env")
    p.add_argument("--env-file", type=Path, default=Path(".env"))
    p = sub.add_parser("telegram-set-webhook", help="point the bot at this server")
    p.add_argument("api_url", help="the API's public address, such as https://<api-host>")
    p = sub.add_parser("email-link", help="a link to change a lost email address")
    p.add_argument("email", help="the account's current address")
    sub.add_parser("end-all-sessions", help="after a leak: everyone logs in again (DR-8)")
    sub.add_parser("list-deletions", help="before a restore: the deleted accounts' ids (DR-6)")
    p = sub.add_parser("reapply-deletions", help="after a restore: delete them again, quietly")
    p.add_argument("source", nargs="?", help="a file of ids (list-deletions, Telegram), or -")
    return parser


def _read_source(source: str | None) -> str:
    if source is None:
        return ""
    if source == "-":
        return sys.stdin.read()
    try:
        return Path(source).read_text(encoding="utf-8")
    except OSError as error:
        raise CliError(f"can't read {source}: {error.strerror}") from None


def _default_session() -> Session:
    from app.db.session import get_engine

    return Session(get_engine(), expire_on_commit=False)


def main(
    argv: Sequence[str] | None = None,
    session: Callable[[], Session] | None = None,
    storage: Callable[[], StorageClient] = get_storage,
    gotrue: Callable[[], GoTrueClient] = get_gotrue,
    mailer: Callable[[], Mailer] = get_mailer,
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
                case "reencrypt-fields":
                    message = reencrypt_fields(db, args.check)
                case "rehash-emails":
                    message = rehash_emails(db, args.check, gotrue)
                case "email-link":
                    message = email_link(db, args.email)
                case "end-all-sessions":
                    message = end_all_sessions(db)
                case "list-deletions":
                    message = list_deletions(db)
                case "reapply-deletions":
                    message = reapply_deletions(db, _read_source(args.source), gotrue)
                case _:
                    message = make_building_admin(db, args.email, args.building_id, gotrue, mailer)
            db.commit()
        except CliError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
