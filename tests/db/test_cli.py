# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The setup commands in app.cli."""

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.cli import main
from app.models import Building, Profile, Role, Spot
from app.models.enums import MemberRole, MemberStatus
from tests.db.conftest import make_member

pytestmark = pytest.mark.db


@pytest.fixture
def run(engine: sa.Engine):
    def run(*argv: str) -> int:
        return main(list(argv), session=lambda: Session(engine, expire_on_commit=False))

    return run


def test_create_building_and_spots(run, db: Session, capsys: pytest.CaptureFixture[str]) -> None:
    assert run("create-building", "הדקל 5") == 0
    building = db.scalars(sa.select(Building)).one()
    assert len(building.join_code) == 8
    assert building.join_code in capsys.readouterr().out
    assert run("add-spots", str(building.id), "1", "2", "2", "--floor", "-1") == 0
    assert run("add-spots", str(building.id), "2", "3") == 0
    numbers = db.scalars(sa.select(Spot.number).where(Spot.building_id == building.id)).all()
    assert sorted(numbers) == ["1", "2", "3"]


def test_grant_system_admin(
    run, db: Session, resident: Profile, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("grant-system-admin", "  DANA@example.org ") == 0
    db.refresh(resident)
    assert resident.is_system_admin
    assert "dana" not in capsys.readouterr().out


def test_revoke_system_admin(run, db: Session, resident: Profile) -> None:
    assert run("revoke-system-admin", "dana@example.org") == 1  # not the system admin
    assert run("grant-system-admin", "dana@example.org") == 0
    assert run("revoke-system-admin", "dana@example.org") == 0
    db.refresh(resident)
    assert not resident.is_system_admin


def test_make_building_admin(run, db: Session, resident: Profile, building: Building) -> None:
    make_member(db, building, resident, status=MemberStatus.PENDING)
    assert run("make-building-admin", "dana@example.org", str(building.id)) == 0
    db.expire_all()
    role = db.scalars(sa.select(Role)).one()
    assert (role.role, role.status) == (MemberRole.BUILDING_ADMIN, MemberStatus.ACTIVE)


def test_unknown_email(run, db: Session, capsys: pytest.CaptureFixture[str]) -> None:
    assert run("grant-system-admin", "nobody@example.org") == 1
    assert "sign up first" in capsys.readouterr().err


def test_create_storage_bucket(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.fake_storage import FakeStorage

    fake = FakeStorage()
    assert main(["create-storage-bucket"], storage=fake.client) == 0
    assert main(["create-storage-bucket"], storage=fake.client) == 0
    out = capsys.readouterr().out
    assert "parking-maps created" in out and "already exists" in out
    assert fake.buckets == {"parking-maps"}
    fake.fail_with = 500
    assert main(["create-storage-bucket"], storage=fake.client) == 1


def test_gen_vapid_keys_writes_the_private_key_only_to_the_file(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.notify.webpush import VapidKeys

    env = tmp_path / ".env"
    env.write_bytes(b"DATABASE_URL=x\r\nVAPID_PRIVATE_KEY=\r\nVAPID_SUBJECT=\r\n")
    assert main(["gen-vapid-keys", "--env-file", str(env)]) == 0
    raw = env.read_bytes()
    assert raw.startswith(b"DATABASE_URL=x\r\nVAPID_PRIVATE_KEY=") and raw.count(b"\r\n") == 3
    private = raw.split(b"\r\n")[1].removeprefix(b"VAPID_PRIVATE_KEY=").decode()
    out = capsys.readouterr().out
    assert private not in out
    public = VapidKeys.from_private(private, "mailto:a@example.org").public_b64
    assert f"public key (not secret): {public}" in out

    # Never replaces a key that is set: subscribed browsers would stop getting pushes.
    assert main(["gen-vapid-keys", "--env-file", str(env)]) == 1
    assert env.read_bytes() == raw


def test_gen_vapid_keys_appends_when_the_name_is_missing(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("# VAPID_PRIVATE_KEY=\nX=1", encoding="utf-8")
    assert main(["gen-vapid-keys", "--env-file", str(env)]) == 0
    lines = env.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == ["# VAPID_PRIVATE_KEY=", "X=1"]
    assert lines[2].startswith("VAPID_PRIVATE_KEY=") and len(lines) == 3


def test_telegram_set_webhook(channels, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["telegram-set-webhook", "https://api.example.org/"]) == 0
    [hook] = channels.telegram_api.webhooks
    assert hook["url"] == "https://api.example.org/api/internal/telegram"
    assert hook["secret_token"] == "test-telegram-webhook-secret-0123456789"
    assert hook["secret_token"] not in capsys.readouterr().out
    assert main(["telegram-set-webhook", "http://api.example.org"]) == 1
