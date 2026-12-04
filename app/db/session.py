from collections.abc import Iterator
from functools import cache

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def create_db_engine(url: str) -> sa.Engine:
    return sa.create_engine(
        url,
        pool_pre_ping=True,
        # Supabase's transaction pooler cannot keep server-side prepared statements, and
        # psycopg 3 prepares a query automatically after 5 runs. Turn that off.
        connect_args={"prepare_threshold": None},
    )


@cache
def get_engine() -> sa.Engine:
    return create_db_engine(get_settings().database_url.get_secret_value())


@cache
def _session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    with _session_factory()() as session:
        yield session
