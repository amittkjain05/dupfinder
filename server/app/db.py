# SPDX-License-Identifier: Apache-2.0
"""Database engine and session handling."""

import logging
import time
from collections.abc import Iterator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def init_engine(database_url: str) -> Engine:
    global _engine, _SessionLocal
    kwargs = {}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in database_url or database_url.endswith("sqlite://"):
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
    else:
        kwargs["pool_pre_ping"] = True
    _engine = create_engine(database_url, **kwargs)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def wait_for_db(engine: Engine, attempts: int = 30, delay: float = 2.0) -> None:
    """Retry until the database accepts connections (Postgres may still be starting)."""
    for i in range(1, attempts + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("Database not ready (attempt %d/%d): %s", i, attempts, exc)
            time.sleep(delay)
    raise RuntimeError("Database did not become ready in time")


def create_schema(engine: Engine) -> None:
    """Create missing tables, then add any columns that newer versions introduced.

    This is a deliberately small "migration" step: new columns are always nullable, so
    adding them to an existing database is safe. Proper migrations (Alembic) are on the roadmap.
    """
    from . import models  # noqa: F401  (register tables)

    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    col_type = column.type.compile(dialect=engine.dialect)
                    log.info("Adding column %s.%s", table.name, column.name)
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {col_type}'))


def get_session() -> Iterator[Session]:
    assert _SessionLocal is not None, "init_engine() was not called"
    session = _SessionLocal()
    try:
        yield session
    finally:
        session.close()
