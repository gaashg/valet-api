# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Key rotation (design 6.4 item 5): re-encrypting fields and re-hashing emails."""

import base64

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.gotrue import get_gotrue
from app.cli import main
from app.models import AuditLog, Building, Profile, Spot
from app.security.field_crypto import FieldCipher
from app.security.runtime import get_email_hasher, reset_security_caches
from app.services import audit, rotation
from app.services.accounts import alias_of
from app.services.spots import residents_of
from tests.conftest import TEST_KEY_1, TEST_KEY_2
from tests.db.conftest import make_profile
from tests.db.notify_helpers import make_people
from tests.fake_gotrue import FakeGoTrue, FakeUser

pytestmark = pytest.mark.db

NEW_FIELD_KEY = base64.b64encode(bytes(range(64, 96))).decode()
NEW_HASH_KEY = base64.b64encode(bytes(range(96, 128))).decode()
PASSWORD = "correct horse battery"


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch):
    """Change the configured keys for the rest of the test."""

    def set_keys(*, fields: str | None = None, hashes: str | None = None) -> None:
        if fields is not None:
            monkeypatch.setenv("FIELD_ENCRYPTION_KEYS", fields)
        if hashes is not None:
            monkeypatch.setenv("EMAIL_HASH_KEYS", hashes)
        reset_security_caches()

    yield set_keys
    monkeypatch.undo()
    reset_security_caches()


@pytest.fixture
def gotrue(app: FastAPI) -> FakeGoTrue:
    fake = FakeGoTrue()
    app.dependency_overrides[get_gotrue] = lambda: fake.client
    return fake


@pytest.fixture
def run(owner_engine: sa.Engine, gotrue: FakeGoTrue):
    # The owner runs these with the owner's connection: app_rw may not rewrite the audit
    # log's entries (design review DR-5).
    def run(*argv: str) -> int:
        return main(
            list(argv),
            session=lambda: Session(owner_engine, expire_on_commit=False),
            gotrue=lambda: gotrue.client,
        )

    return run


def raw_versions(db: Session) -> dict[str, set[int]]:
    """Key versions straight from the stored bytes, per column."""
    found: dict[str, set[int]] = {}
    for column in rotation.encrypted_columns():
        table, _, raw = rotation._raw(column)
        blobs = db.scalars(sa.select(raw).select_from(table).where(raw.is_not(None))).all()
        if blobs:
            found[column.name] = {FieldCipher.key_version(bytes(b)) for b in blobs}
    return found


# --- fields ------------------------------------------------------------------------------


def test_every_encrypted_column_is_found() -> None:
    names = {column.name for column in rotation.encrypted_columns()}
    assert {
        "profiles.full_name_enc",
        "profiles.email_enc",
        "profiles.phone_enc",
        "spots.assigned_residents_enc",
        "audit_log.change_enc",
        "notifications.content_enc",
        "building_requests.people_enc",
        "roles.requested_spots_enc",
        "join_requests.email_enc",
        "join_requests.full_name_enc",
        "join_requests.phone_enc",
        "join_requests.requested_spots_enc",
    } <= names
    assert len(names) == 16


def test_reencrypt_moves_every_value_to_the_new_key(
    run, db: Session, building: Building, spots: list[Spot], keys, capsys
) -> None:
    people = make_people(db, building, spots)
    audit.record(
        db, action="test", entity="profile", entity_id=people["admin"].user_id, change={"a": 1}
    )
    db.commit()
    assert set().union(*raw_versions(db).values()) == {1}

    keys(fields=f"1:{TEST_KEY_1},2:{NEW_FIELD_KEY}")
    assert run("reencrypt-fields", "--check") == 0
    assert "values are not on key 2" in capsys.readouterr().out
    assert set().union(*raw_versions(db).values()) == {1}  # --check changes nothing

    assert run("reencrypt-fields") == 0
    out = capsys.readouterr().out
    assert "profiles.full_name_enc: key 1: 4 (re-encrypted 4)" in out
    assert "every value is on key 2" in out
    assert set().union(*raw_versions(db).values()) == {2}

    # The old key can go, and everything still reads.
    keys(fields=f"2:{NEW_FIELD_KEY}")
    db.expire_all()
    owner = db.get_one(Profile, people["owner7"].user_id)
    assert (owner.full_name, owner.email) == ("נועה לוי", "owner7@example.org")
    assert residents_of(db.get_one(Spot, spots[0].id)) == {owner.user_id}
    [entry] = db.scalars(sa.select(AuditLog).where(AuditLog.action == "test")).all()
    assert entry.change == {"a": 1}
    assert rotation.reencrypt_fields(db).reencrypted.total() == 0  # nothing left to do


def test_a_missing_old_key_stops_the_run(
    run, db: Session, building: Building, spots: list[Spot], keys, capsys
) -> None:
    make_people(db, building, spots)
    keys(fields=f"2:{NEW_FIELD_KEY}")  # key 1 removed too early
    assert run("reencrypt-fields") == 1
    error = capsys.readouterr().err
    assert "key version 1" in error
    assert "@" not in error  # no values in messages
    keys(fields=f"1:{TEST_KEY_1},2:{NEW_FIELD_KEY}")
    assert run("reencrypt-fields") == 0


def test_check_counts_values_per_key(run, db: Session, keys, capsys) -> None:
    make_profile(db, "dana@example.org")
    assert run("reencrypt-fields", "--check") == 0
    out = capsys.readouterr().out
    assert "profiles.email_enc: key 1: 1" in out
    assert "every value decrypts. 0 values are not on key 1" in out
    assert "dana" not in out


def test_check_fails_when_a_value_does_not_decrypt(run, db: Session, keys, capsys) -> None:
    make_profile(db, "dana@example.org")
    wrong = base64.b64encode(bytes(32)).decode()
    keys(fields=f"1:{wrong}")  # the right version, the wrong key (say, after a bad restore)
    assert run("reencrypt-fields", "--check") == 1
    assert "does not decrypt" in capsys.readouterr().err


# --- email hashes ------------------------------------------------------------------------


def account(db: Session, gotrue: FakeGoTrue, email: str) -> Profile:
    profile = make_profile(db, email)
    key = str(profile.user_id)
    gotrue.users[key] = FakeUser(key, alias_of(profile), PASSWORD, confirmed=True)
    return profile


def login(client: TestClient, email: str) -> int:
    body = {"email": email, "password": PASSWORD}
    return client.post("/api/auth/login", json=body).status_code


def test_rehash_moves_hashes_and_aliases_together(
    run, client: TestClient, db: Session, gotrue: FakeGoTrue, keys, capsys
) -> None:
    dana = account(db, gotrue, "dana@example.org")
    lone = make_profile(db, "lone@example.org")  # no Supabase Auth user
    old_hash = dana.email_hash

    keys(hashes=f"1:{TEST_KEY_2},2:{NEW_HASH_KEY}")
    assert login(client, "dana@example.org") == 200  # old hashes still log in
    assert run("rehash-emails", "--check") == 0
    assert "2 accounts, 2 hashed with an older key" in capsys.readouterr().out
    assert gotrue.calls[-1].path != f"/admin/users/{dana.user_id}"

    assert run("rehash-emails") == 0
    assert "2 of 2 accounts moved to key 2 (1 had no Supabase Auth user)" in capsys.readouterr().out
    db.expire_all()
    dana = db.get_one(Profile, dana.user_id)
    assert dana.email_hash == get_email_hasher().hash("dana@example.org") != old_hash
    assert gotrue.users[str(dana.user_id)].email == alias_of(dana)
    [put] = [c for c in gotrue.calls if c.path == f"/admin/users/{dana.user_id}"]
    assert put.body == {"email": alias_of(dana)}  # never confirms a pending signup
    assert db.get_one(Profile, lone.user_id).email_hash == get_email_hasher().hash(
        "lone@example.org"
    )

    keys(hashes=f"2:{NEW_HASH_KEY}")  # the old key is gone
    assert login(client, "dana@example.org") == 200
    assert run("rehash-emails") == 0
    assert "0 of 2 accounts" in capsys.readouterr().out


def test_rehash_stops_cleanly_when_supabase_is_down(
    run, db: Session, gotrue: FakeGoTrue, keys, capsys
) -> None:
    dana = account(db, gotrue, "dana@example.org")
    old_hash = dana.email_hash
    keys(hashes=f"1:{TEST_KEY_2},2:{NEW_HASH_KEY}")
    gotrue.down = True
    assert run("rehash-emails") == 1
    assert "Run again" in capsys.readouterr().err
    db.expire_all()
    assert db.get_one(Profile, dana.user_id).email_hash == old_hash

    gotrue.down = False
    assert run("rehash-emails") == 0
    db.expire_all()
    assert db.get_one(Profile, dana.user_id).email_hash != old_hash
