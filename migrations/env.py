"""Alembic environment.

The connection comes from, in order:
1. ``config.attributes["connection"]`` (tests pass an open connection), or
2. ``DATABASE_URL`` through ``app.config.DatabaseSettings``.

Only online mode is supported: every migration runs against a real database.
"""

import sqlalchemy as sa
from alembic import context

import app.models  # noqa: F401  # registers every table on Base.metadata
from app.config import DatabaseSettings
from app.db.base import Base
from app.db.session import create_db_engine

config = context.config
target_metadata = Base.metadata


def run(connection: sa.Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=False,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        run(connection)
        return

    url = DatabaseSettings().database_url.get_secret_value()  # type: ignore[call-arg]
    engine = create_db_engine(url)
    try:
        with engine.connect() as connection:
            run(connection)
            connection.commit()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline (--sql) mode is not supported: run against a database.")
run_migrations_online()
