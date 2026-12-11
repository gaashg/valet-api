# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

from collections.abc import Iterator
from functools import cache

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.config import get_settings

TRANSACTION_POOLER_PORT = 6543  # Supabase's transaction pooler (production, CR-22)


def create_db_engine(url: str, *, pool_size: int = 2, max_overflow: int = 3) -> sa.Engine:
    # Supabase's transaction pooler cannot keep server-side prepared statements, and
    # psycopg 3 prepares a query automatically after 5 runs. Turn that off.
    connect_args = {"prepare_threshold": None}
    if sa.make_url(url).port == TRANSACTION_POOLER_PORT:
        # The pooler pools on its side. A pool here too would keep idle connections in
        # every warm function instance, against the free tier's client limit, and a
        # pre-ping proves little when the server connection changes per transaction.
        return sa.create_engine(url, poolclass=NullPool, connect_args=connect_args)
    # A direct connection or a session pooler: a small pool, checked before use.
    return sa.create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=300,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


@cache
def get_engine() -> sa.Engine:
    return create_db_engine(get_settings().database_url.get_secret_value())


@cache
def get_retention_engine() -> sa.Engine:
    """The audit-log purge's connection, as app_retention (RETENTION_DATABASE_URL). Without
    that setting, the main one: tests and local runs, where one role may do it all."""
    url = get_settings().retention_database_url
    if url is None:
        return get_engine()
    return create_db_engine(url.get_secret_value(), pool_size=1, max_overflow=0)


def retention_session() -> Session:
    """A session of its own, on the purge's connection. Commit it before it closes."""
    return Session(get_retention_engine(), expire_on_commit=False)


@cache
def _session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    with _session_factory()() as session:
        yield session
