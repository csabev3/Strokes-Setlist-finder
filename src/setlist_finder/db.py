"""Database engine and session setup."""

import ssl
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect, text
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
    """Create any tables that don't exist yet, and add any new columns to old ones."""
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)


def _add_missing_columns(engine: Engine) -> None:
    """A tiny migration step: `ALTER TABLE ... ADD COLUMN` for columns added to models.py.

    create_all() only creates missing *tables*. New columns must be nullable (old
    rows have no value for them). Anything bigger (renames, type changes) would
    need a real migration tool such as Alembic.
    """
    existing = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not existing.has_table(table.name):
                continue
            have = {c["name"] for c in existing.get_columns(table.name)}
            for column in table.columns:
                if column.name in have:
                    continue
                if not column.nullable:
                    raise RuntimeError(f"Can't add NOT NULL column {table.name}.{column.name}")
                type_sql = column.type.compile(dialect=engine.dialect)
                conn.execute(
                    text(f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {type_sql}')
                )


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
