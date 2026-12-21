"""Database engine and session setup."""

import ssl
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from setlist_finder.config import get_settings
from setlist_finder.models import Base

# libpq-style options that hosted Postgres (e.g. Neon) puts in its connection
# strings. pg8000 doesn't understand them as URL options, so we translate.
_LIBPQ_ONLY_PARAMS = ("sslmode", "channel_binding")


def make_engine(url: str | None = None) -> Engine:
    parsed = make_url(url or get_settings().database_url)
    if parsed.drivername in ("postgres", "postgresql"):
        # Plain URLs (as Neon and most hosts give them) would make SQLAlchemy
        # look for psycopg2; we use the pure-Python pg8000 driver instead.
        parsed = parsed.set(drivername="postgresql+pg8000")
    connect_args: dict = {}
    if parsed.drivername == "postgresql+pg8000":
        if parsed.query.get("sslmode", "disable") != "disable":
            connect_args["ssl_context"] = ssl.create_default_context()
        parsed = parsed.difference_update_query(_LIBPQ_ONLY_PARAMS)
    return create_engine(parsed, pool_pre_ping=True, connect_args=connect_args)


def init_db(engine: Engine) -> None:
    """Create any tables that don't exist yet."""
    Base.metadata.create_all(engine)


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """Open a session that commits on success and rolls back on error."""
    session = sessionmaker(bind=engine)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
