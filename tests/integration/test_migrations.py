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
    "blob_locations",
    "blobs",
    "source_locators",
    "storage_backends",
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

        command.upgrade(_migration_config(migration_url), "0001_initial_provenance")
        legacy_sha = "ab" * 32
        legacy_key = f"sha256/ab/ab/{legacy_sha}"
        migration_engine = create_engine(migration_url)
        with migration_engine.begin() as connection:
            artifact_id = connection.scalar(
                text(
                    """
                    WITH inserted_blob AS (
                        INSERT INTO blobs (
                            sha256, size_bytes, media_type, bucket, object_key,
                            storage_etag, storage_metadata_json
                        ) VALUES (
                            :sha256, 7, 'application/pdf', 'legacy-custom-raw',
                            :object_key, 'legacy-etag', '{"provider": "legacy"}'::jsonb
                        )
                        RETURNING sha256
                    )
                    INSERT INTO artifacts (blob_sha256, role, access_tier)
                    SELECT sha256, 'raw_source', 'nda' FROM inserted_blob
                    RETURNING id
                    """
                ),
                {"sha256": legacy_sha, "object_key": legacy_key},
            )
            run_id = connection.scalar(
                text(
                    """
                    INSERT INTO acquisition_runs (
                        status, started_at, finished_at, tool_name, tool_version
                    ) VALUES ('succeeded', now(), now(), 'migration-test', '0.1')
                    RETURNING id
                    """
                )
            )
            locator_id = connection.scalar(
                text(
                    """
                    INSERT INTO source_locators (kind, uri, normalized_uri)
                    VALUES ('manual', 'urn:oz:migration:test', 'urn:oz:migration:test')
                    RETURNING id
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO acquisition_observations (
                        run_id, source_locator_id, artifact_id
                    ) VALUES (:run_id, :locator_id, :artifact_id)
                    """
                ),
                {
                    "run_id": run_id,
                    "locator_id": locator_id,
                    "artifact_id": artifact_id,
                },
            )
        migration_engine.dispose()
        migration_engine = None

        command.upgrade(_migration_config(migration_url), "head")
        command.check(_migration_config(migration_url))

        migration_engine = create_engine(migration_url)
        assert set(inspect(migration_engine).get_table_names()) == EXPECTED_TABLES
        with migration_engine.connect() as connection:
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            assert revision == "0002_separate_blob_locations"
            migrated = connection.execute(
                text(
                    """
                    SELECT
                        b.detected_media_type,
                        sb.name,
                        sb.backend_type,
                        bl.bucket,
                        bl.object_key,
                        bl.storage_etag,
                        bl.storage_classification,
                        bl.state,
                        bl.storage_metadata_json,
                        ao.blob_location_id
                    FROM blobs AS b
                    JOIN blob_locations AS bl ON bl.blob_sha256 = b.sha256
                    JOIN storage_backends AS sb ON sb.id = bl.storage_backend_id
                    JOIN acquisition_observations AS ao
                        ON ao.blob_location_id = bl.id
                    WHERE b.sha256 = :sha256
                    """
                ),
                {"sha256": legacy_sha},
            ).one()
            assert migrated.detected_media_type == "application/pdf"
            assert migrated.name == "local-seaweedfs"
            assert migrated.backend_type == "s3-compatible"
            assert migrated.bucket == "legacy-custom-raw"
            assert migrated.object_key == legacy_key
            assert migrated.storage_etag == "legacy-etag"
            assert migrated.storage_classification == "nda"
            assert migrated.state == "available"
            assert migrated.storage_metadata_json == {"provider": "legacy"}
            assert migrated.blob_location_id is not None
    finally:
        if migration_engine is not None:
            migration_engine.dispose()
        if database_created:
            with admin_engine.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        admin_engine.dispose()
