# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Key rotation (design 6.4 item 5): move stored values onto the newest key.

Field encryption: add the new key to ``FIELD_ENCRYPTION_KEYS`` with a higher version.
New values use it at once and old ones still decrypt. ``reencrypt-fields`` then
re-encrypts what is left. Then the old key leaves the server's settings, but stays in the
password manager for 9 weeks: a backup can be up to 8 weeks old, and restoring it needs
the keys it was written with (design review DR-6). The same goes for an old email hash
key.

Email hash: add the new key to ``EMAIL_HASH_KEYS``. Logins still find people through
every key. ``rehash-emails`` recomputes each hash from the encrypted email, and moves the
Supabase Auth alias with it, since the alias is derived from the hash.

Both commands are safe to stop and run again. They print counts only, never values.
"""

import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.auth.gotrue import AuthServiceError, GoTrueClient
from app.db.base import Base
from app.db.types import EncryptedJSON, EncryptedText
from app.models import JoinRequest, Profile
from app.security.field_crypto import DecryptionError
from app.security.runtime import get_email_hasher, get_field_cipher
from app.services.accounts import alias_of

BATCH = 500


@dataclass(frozen=True)
class EncryptedColumn:
    table: sa.Table
    column: sa.Column
    context: str

    @property
    def name(self) -> str:
        return f"{self.table.name}.{self.column.name}"


def encrypted_columns() -> list[EncryptedColumn]:
    """Every column of an encrypted type, found from the models."""
    found = []
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, EncryptedText | EncryptedJSON):
                found.append(EncryptedColumn(table, column, column.type.context))
    return found


class RotationError(Exception):
    """Something the admin has to fix first. The message holds no data."""


@dataclass
class FieldReport:
    # Per "table.column": values by key version, before the run.
    versions: dict[str, Counter[int]] = field(default_factory=dict)
    reencrypted: Counter[str] = field(default_factory=Counter)

    def stale(self, active: int) -> int:
        return sum(n for c in self.versions.values() for v, n in c.items() if v != active)


def _raw(column: EncryptedColumn) -> tuple[sa.TableClause, list[sa.ColumnClause], sa.ColumnClause]:
    """The table with the column as plain bytes, so nothing decrypts on the way."""
    keys = [sa.column(c.name, c.type) for c in column.table.primary_key.columns]
    raw = sa.column(column.column.name, sa.LargeBinary)
    return sa.table(column.table.name, *keys, raw), keys, raw


def _rows(db: Session, column: EncryptedColumn) -> Iterator[tuple[tuple, bytes]]:
    table, keys, raw = _raw(column)
    query = sa.select(*keys, raw).select_from(table).where(raw.is_not(None)).order_by(*keys)
    for row in db.execute(query).all():
        yield tuple(row[:-1]), bytes(row[-1])


def reencrypt_fields(db: Session, *, check: bool = False) -> FieldReport:
    """Re-encrypt every value that isn't on the active key. Commits every BATCH rows.
    With ``check``, only count, and decrypt every value to prove the keys work.

    A row the app changed meanwhile is left alone: the app wrote it with the active key.
    """
    cipher = get_field_cipher()
    report = FieldReport()
    for column in encrypted_columns():
        table, keys, raw = _raw(column)
        versions: Counter[int] = Counter()
        pending = 0
        for key, blob in _rows(db, column):
            try:
                version = cipher.key_version(blob)
            except DecryptionError:
                raise RotationError(f"{column.name}: a value is malformed") from None
            versions[version] += 1
            if check:  # prove the keys open it (a restore drill), and change nothing
                try:
                    cipher.decrypt(blob, context=column.context)
                except DecryptionError:
                    raise RotationError(
                        f"{column.name}: a value on key version {version} does not decrypt "
                        "with FIELD_ENCRYPTION_KEYS"
                    ) from None
                continue
            if version == cipher.active_version:
                continue
            try:
                fresh = cipher.reencrypt(blob, context=column.context)
            except DecryptionError:
                raise RotationError(
                    f"{column.name}: a value uses key version {version}, which is missing "
                    "or wrong in FIELD_ENCRYPTION_KEYS"
                ) from None
            same_row = [k == v for k, v in zip(keys, key, strict=True)]
            done = db.execute(sa.update(table).where(*same_row, raw == blob).values({raw: fresh}))
            report.reencrypted[column.name] += done.rowcount
            pending += 1
            if pending == BATCH:
                db.commit()
                pending = 0
        db.commit()
        report.versions[column.name] = versions
    return report


@dataclass
class EmailReport:
    total: int = 0
    stale: int = 0
    rehashed: int = 0
    not_in_auth: int = 0


def rehash_emails(db: Session, gotrue: GoTrueClient | None, *, check: bool = False) -> EmailReport:
    """Hash every email with the active key, and move its Supabase Auth alias to match.

    Supabase goes first, then the hash commits. If the run stops between the two, the
    next run sends the same alias again and commits. Until then that one person can't
    log in with a password; a magic link doesn't help either, so rerun promptly.
    """
    hasher = get_email_hasher()
    report = EmailReport()
    user_ids: list[uuid.UUID] = list(db.scalars(sa.select(Profile.user_id)))
    for user_id in user_ids:
        profile = db.get(Profile, user_id)
        if profile is None:  # deleted meanwhile
            continue
        report.total += 1
        fresh = hasher.hash(profile.email)
        if fresh == profile.email_hash:
            continue
        report.stale += 1
        if check:
            continue
        if gotrue is None:
            raise RotationError("Supabase Auth is needed to move the aliases")
        profile.email_hash = fresh
        try:
            gotrue.admin_set_email(user_id, alias_of(profile))
        except AuthServiceError as error:
            if error.status_code != 404:
                db.rollback()
                raise RotationError(
                    f"Supabase Auth refused an alias change ({error.status_code})"
                ) from None
            report.not_in_auth += 1  # no auth user to keep in step
        db.commit()
        report.rehashed += 1
    _rehash_requests(db, report, check=check)
    return report


def _rehash_requests(db: Session, report: EmailReport, *, check: bool) -> None:
    """Join requests have no Supabase user (open issue 13): only the hash moves."""
    hasher = get_email_hasher()
    for request in db.scalars(sa.select(JoinRequest)).all():
        report.total += 1
        fresh = hasher.hash(request.email)
        if fresh == request.email_hash:
            continue
        report.stale += 1
        if not check:
            request.email_hash = fresh
            report.rehashed += 1
    if not check:
        db.commit()
