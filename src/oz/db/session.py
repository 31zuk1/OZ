"""PostgreSQL engine and session construction.

This module intentionally exposes no ``create_all`` helper.  Schema changes are
applied only through Alembic migrations.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Protocol

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker


class DatabaseSettings(Protocol):
    """The subset of :class:`oz.config.Settings` needed by the DB layer."""

    @property
    def database_url(self) -> object:
        """SQLAlchemy-compatible PostgreSQL URL."""

        ...


SessionFactory = sessionmaker[Session]


def normalize_database_url(database_url: object) -> URL:
    """Return a psycopg 3 PostgreSQL URL and reject non-PostgreSQL databases."""

    # ``str(URL)`` deliberately hides passwords as ``***``. Preserve URL
    # objects passed programmatically by migration/integration tooling.
    url = database_url if isinstance(database_url, URL) else make_url(str(database_url))
    if url.get_backend_name() != "postgresql":
        raise ValueError("OZ requires PostgreSQL as its authoritative database")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    elif url.drivername != "postgresql+psycopg":
        raise ValueError("OZ requires SQLAlchemy's psycopg 3 PostgreSQL driver")
    return url


def build_engine(
    database_url: object,
    *,
    echo: bool = False,
    pool_pre_ping: bool = True,
) -> Engine:
    """Build a synchronous PostgreSQL engine with UTC database sessions."""

    return create_engine(
        normalize_database_url(database_url),
        echo=echo,
        pool_pre_ping=pool_pre_ping,
        connect_args={"options": "-c timezone=UTC"},
    )


def engine_from_settings(
    settings: DatabaseSettings,
    *,
    echo: bool = False,
    pool_pre_ping: bool = True,
) -> Engine:
    """Build an engine from the application settings object."""

    return build_engine(
        settings.database_url,
        echo=echo,
        pool_pre_ping=pool_pre_ping,
    )


def create_session_factory(engine: Engine) -> SessionFactory:
    """Create the application session factory.

    ``expire_on_commit=False`` permits repository methods to return loaded ORM
    objects without triggering an unexpected connection after their transaction
    has closed.
    """

    return sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        expire_on_commit=False,
    )


@contextmanager
def session_scope(factory: SessionFactory) -> Iterator[Session]:
    """Yield a session in one commit-or-rollback transaction."""

    with factory.begin() as session:
        yield session


__all__ = [
    "DatabaseSettings",
    "SessionFactory",
    "build_engine",
    "create_session_factory",
    "engine_from_settings",
    "normalize_database_url",
    "session_scope",
]
