"""Integration coverage for byte identity separated from storage copies."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from oz.config import Settings
from oz.db.repositories import ProvenanceRepository
from oz.db.session import create_session_factory
from oz.domain import AccessTier, SourceKind
from oz.storage.s3 import S3BlobStorage

pytestmark = pytest.mark.integration


def test_same_blob_has_public_and_nda_locations_with_exact_observation_links(
    tmp_path: Path,
    migrated_stack: Settings,
    db_engine: Engine,
    s3_storage: S3BlobStorage,
) -> None:
    payload = b"multi-location-" + uuid.uuid4().bytes
    source = tmp_path / "multi-location.bin"
    source.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    repository = ProvenanceRepository(create_session_factory(db_engine))

    location_ids = []
    for tier, bucket in (
        (AccessTier.PUBLIC, migrated_stack.s3_bucket_public_raw),
        (AccessTier.NDA, migrated_stack.s3_bucket_restricted_raw),
    ):
        put = s3_storage.put_blob(
            bucket=bucket,
            source_path=source,
            sha256=digest,
            size_bytes=len(payload),
            media_type="application/octet-stream",
        )
        run_id = repository.create_run(
            tool_name="blob location integration test",
            tool_version="0.1",
        )
        recorded = repository.record_success(
            run_id=run_id,
            sha256=digest,
            size_bytes=len(payload),
            media_type="application/octet-stream",
            storage_backend_name=migrated_stack.oz_storage_backend_name,
            storage_backend_type=migrated_stack.oz_storage_backend_type,
            bucket=bucket,
            object_key=put.head.object_key,
            storage_etag=put.head.etag,
            storage_classification=tier.value,
            locator_kind=SourceKind.MANUAL,
            locator_uri=f"urn:oz:integration:multi-location:{tier.value}:{uuid.uuid4()}",
            normalized_uri=f"urn:oz:integration:multi-location:{tier.value}",
            access_tier=tier,
        )
        location_ids.append(recorded.blob_location_id)

    with db_engine.connect() as connection:
        blob_count = connection.scalar(
            text("SELECT count(*) FROM blobs WHERE sha256 = :sha256"),
            {"sha256": digest},
        )
        rows = connection.execute(
            text(
                """
                SELECT
                    bl.id AS location_id,
                    bl.bucket,
                    bl.storage_classification,
                    ao.id AS observation_id
                FROM blob_locations AS bl
                JOIN acquisition_observations AS ao ON ao.blob_location_id = bl.id
                WHERE bl.blob_sha256 = :sha256
                ORDER BY bl.bucket
                """
            ),
            {"sha256": digest},
        ).all()
    assert blob_count == 1
    assert len(rows) == 2
    assert {row.location_id for row in rows} == set(location_ids)
    assert {row.storage_classification for row in rows} == {"public", "nda"}
    assert all(row.observation_id is not None for row in rows)

    repository.mark_blob_location_state(location_ids[0], state="missing")
    repository.mark_blob_location_verified(location_ids[1])
    public_location = repository.get_blob_location(
        digest,
        storage_backend_name=migrated_stack.oz_storage_backend_name,
        bucket=migrated_stack.s3_bucket_public_raw,
    )
    nda_location = repository.get_blob_location(
        digest,
        storage_backend_name=migrated_stack.oz_storage_backend_name,
        bucket=migrated_stack.s3_bucket_restricted_raw,
    )
    assert public_location is not None
    assert public_location.state == "missing"
    assert nda_location is not None
    assert nda_location.state == "available"
    assert nda_location.last_verified_at is not None
    repository.mark_blob_location_state(location_ids[0], state="available")
