# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The connection pool follows the database URL (CR-22). No connection is opened."""

from sqlalchemy.pool import NullPool, QueuePool

from app.db.session import create_db_engine

POOLER = "postgresql+psycopg://u:p@aws-0-eu.pooler.supabase.com:6543/postgres"
DIRECT = "postgresql+psycopg://u:p@db.example.supabase.co:5432/postgres"


def test_the_transaction_pooler_gets_no_pool_of_our_own() -> None:
    engine = create_db_engine(POOLER)
    assert isinstance(engine.pool, NullPool)
    assert engine.pool._pre_ping is False


def test_other_urls_get_a_small_checked_pool() -> None:
    engine = create_db_engine(DIRECT)
    assert isinstance(engine.pool, QueuePool)
    assert (engine.pool.size(), engine.pool._max_overflow) == (2, 3)
    assert (engine.pool._pre_ping, engine.pool._recycle) == (True, 300)
