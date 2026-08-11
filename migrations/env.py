"""Alembic environment for the PostgreSQL-only OZ schema."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from oz.config import Settings
from oz.db.models import Base
from oz.db.session import normalize_database_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> object:
    """Resolve a programmatic override before normal application settings."""

    override = config.attributes.get("database_url")
    if override is not None:
        return override
    ini_url = (config.get_main_option("sqlalchemy.url") or "").strip()
    if ini_url:
        return ini_url
    return Settings().database_url


def run_migrations_offline() -> None:
    """Emit SQL without opening a database connection."""

    context.configure(
        url=normalize_database_url(_database_url()),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Apply migrations through a short-lived UTC PostgreSQL connection."""

    connectable = create_engine(
        normalize_database_url(_database_url()),
        poolclass=pool.NullPool,
        connect_args={"options": "-c timezone=UTC"},
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()

    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
