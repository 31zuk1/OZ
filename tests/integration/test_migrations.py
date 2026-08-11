"""Integration coverage for applying Alembic to an empty PostgreSQL database."""

from __future__ import annotations

import re
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL

from oz.config import Settings
from oz.db.session import normalize_database_url

pytestmark = pytest.mark.integration

EXPECTED_TABLES = {
    "acquisition_observations",
    "acquisition_runs",
    "alembic_version",
    "artifacts",
    "blobs",
    "source_locators",
}


def _migration_config(database_url: URL) -> Config:
    config = Config("alembic.ini")
    config.attributes["database_url"] = database_url
    return config


def test_migration_applies_to_a_truly_empty_database(integration_settings: Settings) -> None:
    """Create a throwaway database so the test never downgrades operator data."""

    base_url = normalize_database_url(integration_settings.database_url)
    database_name = f"oz_migration_it_{uuid.uuid4().hex[:16]}"
    assert re.fullmatch(r"[a-z0-9_]+", database_name)
    migration_url = base_url.set(database=database_name)
    admin_engine = create_engine(base_url, isolation_level="AUTOCOMMIT")
    migration_engine = None
    database_created = False
    try:
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{database_name}" TEMPLATE template0')
        database_created = True

        migration_engine = create_engine(migration_url)
        assert inspect(migration_engine).get_table_names() == []
        migration_engine.dispose()
        migration_engine = None

        command.upgrade(_migration_config(migration_url), "head")
        command.check(_migration_config(migration_url))

        migration_engine = create_engine(migration_url)
        assert set(inspect(migration_engine).get_table_names()) == EXPECTED_TABLES
        with migration_engine.connect() as connection:
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            assert revision == "0001_initial_provenance"
    finally:
        if migration_engine is not None:
            migration_engine.dispose()
        if database_created:
            with admin_engine.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        admin_engine.dispose()
