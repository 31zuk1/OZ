"""End-to-end tests for the Phase 0 CLI against PostgreSQL and S3."""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from sqlalchemy import Engine, text

from oz.config import Settings
from oz.db.repositories import ProvenanceRepository
from oz.db.session import create_session_factory
from oz.domain import AccessTier, SourceKind
from oz.storage.s3 import S3BlobStorage

pytestmark = pytest.mark.integration

CliRunner = Callable[..., subprocess.CompletedProcess[str]]


def _json_result(completed: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return dict(json.loads(completed.stdout))


def _ingest_file(
    run_oz: CliRunner,
    source: Path,
    *,
    source_uri: str,
    access_tier: str = "public",
) -> dict[str, Any]:
    return _json_result(
        run_oz(
            "ingest",
            "file",
            str(source),
            "--access-tier",
            access_tier,
            "--source-uri",
            source_uri,
            "--media-type",
            "application/octet-stream",
        )
    )


def _put_test_bytes(
    client: BaseClient,
    *,
    bucket: str,
    object_key: str,
    payload: bytes,
    expected_sha256: str,
) -> None:
    client.put_object(
        Bucket=bucket,
        Key=object_key,
        Body=payload,
        ContentLength=len(payload),
        ContentType="application/octet-stream",
        Metadata={
            "sha256": expected_sha256,
            "size-bytes": str(len(payload)),
        },
    )


def test_storage_init_is_idempotent(
    migrated_stack: Settings,
    run_oz: CliRunner,
) -> None:
    first = run_oz("storage", "init")
    second = run_oz("storage", "init")

    for bucket in migrated_stack.required_buckets:
        assert bucket in first.stdout
        assert f"{bucket}: already exists" in second.stdout


def test_normal_commands_do_not_load_storage_administrator_credentials(
    tmp_path: Path,
    run_oz: CliRunner,
) -> None:
    source = tmp_path / "application-only-command.bin"
    source.write_bytes(b"application-only-command-" + uuid.uuid4().bytes)
    ingested = _json_result(
        run_oz(
            "ingest",
            "file",
            str(source),
            "--access-tier",
            "public",
            "--source-uri",
            f"urn:oz:integration:application-only:{uuid.uuid4()}",
            disable_admin_credentials=True,
        )
    )

    verified = _json_result(
        run_oz(
            "blob",
            "verify",
            str(ingested["sha256"]),
            disable_admin_credentials=True,
        )
    )
    assert verified["verified"] is True
    assert run_oz("doctor", disable_admin_credentials=True).returncode == 0

    init = run_oz(
        "storage",
        "init",
        check=False,
        disable_admin_credentials=True,
    )
    assert init.returncode == 2
    assert "s3_admin_access_key_id" in init.stderr
    assert "s3_admin_secret_access_key" in init.stderr


def test_file_ingest_deduplicates_bytes_but_records_each_source_and_observation(
    tmp_path: Path,
    db_engine: Engine,
    s3_storage: S3BlobStorage,
    run_oz: CliRunner,
) -> None:
    payload = b"OZ integration immutable bytes\n" + uuid.uuid4().bytes
    source = tmp_path / "phase-0-source.bin"
    source.write_bytes(payload)
    source_uri_one = f"urn:oz:integration:first:{uuid.uuid4()}"
    source_uri_two = f"urn:oz:integration:second:{uuid.uuid4()}"

    first = _ingest_file(run_oz, source, source_uri=source_uri_one)
    second = _ingest_file(run_oz, source, source_uri=source_uri_two)

    expected_digest = hashlib.sha256(payload).hexdigest()
    assert first["sha256"] == second["sha256"] == expected_digest
    assert first["object_key"] == second["object_key"]
    assert first["artifact_id"] == second["artifact_id"]
    assert first["source_locator_id"] != second["source_locator_id"]
    assert first["observation_id"] != second["observation_id"]
    assert first["object_uploaded"] is True
    assert second["object_uploaded"] is False

    exact_keys = [
        key for key in s3_storage.iter_blob_keys(first["bucket"]) if key == first["object_key"]
    ]
    assert exact_keys == [first["object_key"]]

    with db_engine.connect() as connection:
        blob_count = connection.scalar(
            text("SELECT count(*) FROM blobs WHERE sha256 = :sha256"),
            {"sha256": expected_digest},
        )
        artifact_count = connection.scalar(
            text("SELECT count(*) FROM artifacts WHERE blob_sha256 = :sha256"),
            {"sha256": expected_digest},
        )
        observation_facts = connection.execute(
            text(
                """
                SELECT count(*) AS observations,
                       count(DISTINCT source_locator_id) AS locators
                FROM acquisition_observations
                WHERE artifact_id = CAST(:artifact_id AS uuid)
                """
            ),
            {"artifact_id": first["artifact_id"]},
        ).one()
        source_uris = set(
            connection.scalars(
                text(
                    """
                    SELECT uri
                    FROM source_locators
                    WHERE id IN (
                        CAST(:first_locator AS uuid),
                        CAST(:second_locator AS uuid)
                    )
                    """
                ),
                {
                    "first_locator": first["source_locator_id"],
                    "second_locator": second["source_locator_id"],
                },
            )
        )
        persisted_rows = connection.execute(
            text(
                """
                SELECT sl.uri, sl.normalized_uri, ar.config_json::text,
                       ao.source_metadata_json::text,
                       coalesce(ar.error_message, ''),
                       coalesce(ao.error_message, '')
                FROM acquisition_observations AS ao
                JOIN source_locators AS sl ON sl.id = ao.source_locator_id
                JOIN acquisition_runs AS ar ON ar.id = ao.run_id
                WHERE ao.id IN (
                    CAST(:first_observation AS uuid),
                    CAST(:second_observation AS uuid)
                )
                """
            ),
            {
                "first_observation": first["observation_id"],
                "second_observation": second["observation_id"],
            },
        ).all()
        persisted_text = " ".join(str(value) for row in persisted_rows for value in row)

    assert blob_count == 1
    assert artifact_count == 1
    assert observation_facts.observations == 2
    assert observation_facts.locators == 2
    assert source_uris == {source_uri_one, source_uri_two}
    assert str(source.resolve()) not in persisted_text

    verified = _json_result(run_oz("blob", "verify", expected_digest))
    assert verified == {
        "sha256": expected_digest,
        "size_bytes": len(payload),
        "verified": True,
    }

    destination = tmp_path / "exported.bin"
    exported = _json_result(run_oz("blob", "export", expected_digest, str(destination)))
    assert exported["sha256"] == expected_digest
    assert exported["size_bytes"] == len(payload)
    assert destination.read_bytes() == payload
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == expected_digest

    refused = run_oz(
        "blob",
        "export",
        expected_digest,
        str(destination),
        check=False,
    )
    assert refused.returncode == 1
    assert "FileExistsError" in refused.stderr


def test_same_sha_has_public_and_restricted_locations_with_exact_observation_links(
    tmp_path: Path,
    db_engine: Engine,
    s3_storage: S3BlobStorage,
    run_oz: CliRunner,
) -> None:
    payload = b"OZ dual-classification bytes\n" + uuid.uuid4().bytes
    source = tmp_path / "dual-classification.bin"
    source.write_bytes(payload)

    public = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:public-source:{uuid.uuid4()}",
        access_tier="public",
    )
    restricted = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:restricted-source:{uuid.uuid4()}",
        access_tier="restricted",
    )

    assert public["sha256"] == restricted["sha256"]
    assert public["storage_backend_id"] == restricted["storage_backend_id"]
    assert public["blob_location_id"] != restricted["blob_location_id"]
    assert public["artifact_id"] != restricted["artifact_id"]
    assert public["bucket"] != restricted["bucket"]
    assert public["object_key"] == restricted["object_key"]
    assert s3_storage.head_blob(public["bucket"], public["object_key"]) is not None
    assert s3_storage.head_blob(restricted["bucket"], restricted["object_key"]) is not None

    with db_engine.connect() as connection:
        counts = connection.execute(
            text(
                """
                SELECT
                    (SELECT count(*) FROM blobs WHERE sha256 = :sha256) AS blobs,
                    (SELECT count(*) FROM blob_locations WHERE blob_sha256 = :sha256)
                        AS locations,
                    (SELECT count(*) FROM artifacts WHERE blob_sha256 = :sha256)
                        AS artifacts
                """
            ),
            {"sha256": public["sha256"]},
        ).one()
        observation_links = connection.execute(
            text(
                """
                SELECT a.access_tier::text, bl.storage_classification, bl.bucket
                FROM acquisition_observations AS ao
                JOIN artifacts AS a ON a.id = ao.artifact_id
                JOIN blob_locations AS bl ON bl.id = ao.blob_location_id
                WHERE ao.id IN (
                    CAST(:public_observation AS uuid),
                    CAST(:restricted_observation AS uuid)
                )
                ORDER BY a.access_tier::text
                """
            ),
            {
                "public_observation": public["observation_id"],
                "restricted_observation": restricted["observation_id"],
            },
        ).all()

    assert counts == (1, 2, 2)
    assert {(row[0], row[1], row[2]) for row in observation_links} == {
        ("public", "public", public["bucket"]),
        ("restricted", "restricted", restricted["bucket"]),
    }


def test_concurrent_file_ingest_converges_on_one_blob_and_two_observations(
    tmp_path: Path,
    db_engine: Engine,
    s3_storage: S3BlobStorage,
    run_oz: CliRunner,
) -> None:
    payload = b"OZ concurrent immutable bytes\n" + uuid.uuid4().bytes
    source = tmp_path / "concurrent-source.bin"
    source.write_bytes(payload)
    source_uris = (
        f"urn:oz:integration:concurrent:first:{uuid.uuid4()}",
        f"urn:oz:integration:concurrent:second:{uuid.uuid4()}",
    )
    start = threading.Barrier(2)

    def ingest(source_uri: str) -> dict[str, Any]:
        start.wait(timeout=10)
        return _ingest_file(run_oz, source, source_uri=source_uri)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(ingest, source_uris))

    first, second = results
    digest = hashlib.sha256(payload).hexdigest()
    assert first["sha256"] == second["sha256"] == digest
    assert first["object_key"] == second["object_key"]
    assert first["artifact_id"] == second["artifact_id"]
    assert first["source_locator_id"] != second["source_locator_id"]
    assert first["observation_id"] != second["observation_id"]
    assert sum(bool(result["object_uploaded"]) for result in results) == 1

    exact_keys = [
        key for key in s3_storage.iter_blob_keys(first["bucket"]) if key == first["object_key"]
    ]
    assert exact_keys == [first["object_key"]]

    with db_engine.connect() as connection:
        counts = connection.execute(
            text(
                """
                SELECT
                    (SELECT count(*) FROM blobs WHERE sha256 = :sha256) AS blobs,
                    (SELECT count(*) FROM artifacts WHERE blob_sha256 = :sha256) AS artifacts,
                    (SELECT count(*)
                       FROM acquisition_observations
                      WHERE artifact_id = CAST(:artifact_id AS uuid)) AS observations,
                    (SELECT count(*)
                       FROM acquisition_runs
                      WHERE id IN (CAST(:first_run AS uuid), CAST(:second_run AS uuid))) AS runs
                """
            ),
            {
                "sha256": digest,
                "artifact_id": first["artifact_id"],
                "first_run": first["run_id"],
                "second_run": second["run_id"],
            },
        ).one()

    assert counts.blobs == 1
    assert counts.artifacts == 1
    assert counts.observations == 2
    assert counts.runs == 2


def test_reingest_refreshes_provider_specific_etag_without_changing_byte_identity(
    tmp_path: Path,
    db_engine: Engine,
    run_oz: CliRunner,
) -> None:
    payload = b"provider-portable-etag-" + uuid.uuid4().bytes
    source = tmp_path / "etag-source.bin"
    source.write_bytes(payload)
    first = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:etag:first:{uuid.uuid4()}",
    )
    stale_etag = "stale-provider-specific-etag"
    with db_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE blob_locations SET storage_etag = :etag "
                "WHERE id = CAST(:location_id AS uuid)"
            ),
            {"etag": stale_etag, "location_id": first["blob_location_id"]},
        )

    second = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:etag:second:{uuid.uuid4()}",
    )

    with db_engine.connect() as connection:
        stored_etag = connection.scalar(
            text("SELECT storage_etag FROM blob_locations WHERE id = CAST(:location_id AS uuid)"),
            {"location_id": first["blob_location_id"]},
        )
    assert second["sha256"] == first["sha256"]
    assert second["object_uploaded"] is False
    assert stored_etag == second["storage_etag"]
    assert stored_etag != stale_etag


def test_locator_seen_bounds_follow_observation_time_not_insert_order(
    tmp_path: Path,
    db_engine: Engine,
    migrated_stack: Settings,
    run_oz: CliRunner,
) -> None:
    source = tmp_path / "locator-time-source.bin"
    source.write_bytes(b"locator-time-" + uuid.uuid4().bytes)
    ingested = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:locator-seed:{uuid.uuid4()}",
    )
    repository = ProvenanceRepository(create_session_factory(db_engine))
    locator_uri = f"urn:oz:integration:locator-order:{uuid.uuid4()}"
    later = datetime.now(UTC) - timedelta(minutes=1)
    earlier = later - timedelta(days=1)

    for observed_at in (later, earlier):
        run_id = repository.create_run(tool_name="locator order probe", tool_version="0.1")
        repository.record_success(
            run_id=run_id,
            sha256=str(ingested["sha256"]),
            size_bytes=int(ingested["size_bytes"]),
            media_type=str(ingested["media_type"]),
            bucket=str(ingested["bucket"]),
            object_key=str(ingested["object_key"]),
            storage_etag=str(ingested["storage_etag"]),
            storage_backend_name=migrated_stack.oz_storage_backend_name,
            storage_backend_type=migrated_stack.oz_storage_backend_type,
            storage_classification=AccessTier.PUBLIC.value,
            locator_kind=SourceKind.FILE,
            locator_uri=locator_uri,
            normalized_uri=locator_uri,
            access_tier=AccessTier.PUBLIC,
            observed_at=observed_at,
        )

    with db_engine.connect() as connection:
        first_seen, last_seen = connection.execute(
            text(
                """
                SELECT first_seen_at, last_seen_at
                FROM source_locators
                WHERE kind = 'file' AND uri = :uri
                """
            ),
            {"uri": locator_uri},
        ).one()
    assert first_seen == earlier
    assert last_seen == later


def test_verify_detects_missing_and_modified_objects_then_accepts_restoration(
    tmp_path: Path,
    db_engine: Engine,
    s3_storage: S3BlobStorage,
    s3_test_admin_client: BaseClient,
    run_oz: CliRunner,
) -> None:
    payload = b"integrity-test-payload-" + uuid.uuid4().bytes
    source = tmp_path / "integrity-source.bin"
    source.write_bytes(payload)
    result = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:integrity:{uuid.uuid4()}",
    )
    digest = str(result["sha256"])
    bucket = str(result["bucket"])
    object_key = str(result["object_key"])

    try:
        s3_test_admin_client.delete_object(Bucket=bucket, Key=object_key)
        assert s3_storage.head_blob(bucket, object_key) is None
        missing = run_oz("blob", "verify", digest, check=False)
        assert missing.returncode == 1
        assert "BlobNotFoundError" in missing.stderr
        with db_engine.connect() as connection:
            assert (
                connection.scalar(
                    text("SELECT state FROM blob_locations WHERE id = CAST(:location_id AS uuid)"),
                    {"location_id": result["blob_location_id"]},
                )
                == "missing"
            )

        _put_test_bytes(
            s3_test_admin_client,
            bucket=bucket,
            object_key=object_key,
            payload=payload,
            expected_sha256=digest,
        )
        modified = bytes([payload[0] ^ 0xFF]) + payload[1:]
        _put_test_bytes(
            s3_test_admin_client,
            bucket=bucket,
            object_key=object_key,
            payload=modified,
            expected_sha256=digest,
        )
        mismatch = run_oz("blob", "verify", digest, check=False)
        assert mismatch.returncode == 1
        assert "BlobIntegrityError" in mismatch.stderr
        with db_engine.connect() as connection:
            assert (
                connection.scalar(
                    text("SELECT state FROM blob_locations WHERE id = CAST(:location_id AS uuid)"),
                    {"location_id": result["blob_location_id"]},
                )
                == "corrupt"
            )
    finally:
        _put_test_bytes(
            s3_test_admin_client,
            bucket=bucket,
            object_key=object_key,
            payload=payload,
            expected_sha256=digest,
        )

    restored = _json_result(run_oz("blob", "verify", digest))
    assert restored["verified"] is True
    with db_engine.connect() as connection:
        state, last_verified_at = connection.execute(
            text(
                "SELECT state, last_verified_at FROM blob_locations "
                "WHERE id = CAST(:location_id AS uuid)"
            ),
            {"location_id": result["blob_location_id"]},
        ).one()
    assert state == "available"
    assert last_verified_at is not None


def test_url_ingest_uses_only_a_local_http_server_and_records_http_evidence(
    tmp_path: Path,
    db_engine: Engine,
    migrated_stack: Settings,
    run_oz: CliRunner,
) -> None:
    payload = b"local HTTP fixture " + uuid.uuid4().bytes
    user_agents: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            user_agents.append(self.headers.get("User-Agent"))
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/final?kept=2&order=1")
                self.end_headers()
                return
            if self.path == "/final?kept=2&order=1":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("X-OZ-Local-Test", "recorded")
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_error(404)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        result = _json_result(run_oz("ingest", "url", url, "--access-tier", "public"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert user_agents == [migrated_stack.oz_user_agent, migrated_stack.oz_user_agent]

    with db_engine.connect() as connection:
        observation = connection.execute(
            text(
                """
                SELECT ao.http_status, ao.response_headers_json,
                       ao.redirect_chain_json, ao.source_metadata_json,
                       sl.uri, sl.normalized_uri
                FROM acquisition_observations AS ao
                JOIN source_locators AS sl ON sl.id = ao.source_locator_id
                WHERE ao.id = CAST(:observation_id AS uuid)
                """
            ),
            {"observation_id": result["observation_id"]},
        ).one()

    assert observation.http_status == 200
    assert observation.response_headers_json["x-oz-local-test"] == "recorded"
    assert observation.redirect_chain_json == [
        {
            "url": url,
            "status": 302,
            "location": "/final?kept=2&order=1",
        }
    ]
    assert observation.source_metadata_json["final_url"].endswith("/final?kept=2&order=1")
    assert observation.uri == url
    assert observation.normalized_uri == url


def test_doctor_accepts_the_consistent_local_integration_stack(
    migrated_stack: Settings,
    run_oz: CliRunner,
) -> None:
    completed = run_oz("doctor")

    assert "[OK] PostgreSQL connection" in completed.stdout
    assert "[OK] Alembic migration" in completed.stdout
    assert "[OK] S3 endpoint" in completed.stdout
    assert "[OK] blob/object consistency" in completed.stdout


def test_doctor_warns_about_running_runs_and_scratch_residue_without_deleting_them(
    migrated_stack: Settings,
    db_engine: Engine,
    run_oz: CliRunner,
) -> None:
    repository = ProvenanceRepository(create_session_factory(db_engine))
    run_id = repository.create_run(tool_name="integration crash probe", tool_version="0.1")
    scratch = migrated_stack.resolved_scratch_root()
    scratch.mkdir(parents=True, exist_ok=True)
    residue = scratch / f"oz-ingest-{uuid.uuid4().hex}.partial"
    residue.write_bytes(b"simulated crash residue")
    try:
        completed = run_oz("doctor")
        assert "[WARN] unfinished acquisition runs" in completed.stdout
        assert "[WARN] scratch directory" in completed.stdout
        assert "may be active or crash residue" in completed.stdout
        assert residue.read_bytes() == b"simulated crash residue"
    finally:
        residue.unlink(missing_ok=True)
        repository.fail_run(run_id, "integration probe cleanup")


def test_doctor_rejects_nonpublic_artifact_referencing_public_raw(
    tmp_path: Path,
    db_engine: Engine,
    run_oz: CliRunner,
) -> None:
    source = tmp_path / "tier-invariant.bin"
    source.write_bytes(b"tier-invariant-" + uuid.uuid4().bytes)
    result = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:tier-invariant:{uuid.uuid4()}",
    )
    unsafe_artifact_id = uuid.uuid4()
    original_artifact_id = str(result["artifact_id"])
    with db_engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO artifacts (id, blob_sha256, role, access_tier)
                VALUES (
                    CAST(:id AS uuid),
                    :sha256,
                    CAST('raw_source' AS artifact_role),
                    CAST('restricted' AS access_tier)
                )
                """
            ),
            {"id": str(unsafe_artifact_id), "sha256": result["sha256"]},
        )
        connection.execute(
            text(
                "UPDATE acquisition_observations SET artifact_id = CAST(:artifact_id AS uuid) "
                "WHERE id = CAST(:observation_id AS uuid)"
            ),
            {
                "artifact_id": str(unsafe_artifact_id),
                "observation_id": result["observation_id"],
            },
        )
    try:
        completed = run_oz("doctor", check=False)
        assert completed.returncode == 1
        assert "non-public observation(s) reference public raw locations" in completed.stdout
    finally:
        with db_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE acquisition_observations "
                    "SET artifact_id = CAST(:artifact_id AS uuid) "
                    "WHERE id = CAST(:observation_id AS uuid)"
                ),
                {
                    "artifact_id": original_artifact_id,
                    "observation_id": result["observation_id"],
                },
            )
            connection.execute(
                text("DELETE FROM artifacts WHERE id = CAST(:id AS uuid)"),
                {"id": str(unsafe_artifact_id)},
            )


def test_doctor_rejects_blob_in_unconfigured_raw_bucket(
    tmp_path: Path,
    db_engine: Engine,
    run_oz: CliRunner,
) -> None:
    source = tmp_path / "bucket-invariant.bin"
    source.write_bytes(b"bucket-invariant-" + uuid.uuid4().bytes)
    result = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:bucket-invariant:{uuid.uuid4()}",
    )
    original_bucket = str(result["bucket"])
    with db_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE blob_locations SET bucket = 'retired-raw-bucket' "
                "WHERE id = CAST(:location_id AS uuid)"
            ),
            {"location_id": result["blob_location_id"]},
        )
    try:
        completed = run_oz("doctor", check=False)
        assert completed.returncode == 1
        assert "unconfigured raw bucket" in completed.stdout
    finally:
        with db_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE blob_locations SET bucket = :bucket "
                    "WHERE id = CAST(:location_id AS uuid)"
                ),
                {"bucket": original_bucket, "location_id": result["blob_location_id"]},
            )


def test_application_credential_cannot_delete_raw_objects_or_change_bucket_policy(
    tmp_path: Path,
    migrated_stack: Settings,
    s3_application_client: BaseClient,
    run_oz: CliRunner,
) -> None:
    source = tmp_path / "application-permissions.bin"
    source.write_bytes(b"application-permissions-" + uuid.uuid4().bytes)
    ingested = _ingest_file(
        run_oz,
        source,
        source_uri=f"urn:oz:integration:application-permissions:{uuid.uuid4()}",
    )

    with pytest.raises(ClientError) as delete_error:
        s3_application_client.delete_object(
            Bucket=str(ingested["bucket"]),
            Key=str(ingested["object_key"]),
        )
    assert str(delete_error.value.response.get("Error", {}).get("Code")) in {
        "AccessDenied",
        "Forbidden",
        "403",
    }

    with pytest.raises(ClientError) as policy_error:
        s3_application_client.put_bucket_policy(
            Bucket=migrated_stack.s3_bucket_public_raw,
            Policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [],
                }
            ),
        )
    assert str(policy_error.value.response.get("Error", {}).get("Code")) in {
        "AccessDenied",
        "Forbidden",
        "403",
    }

    assert _json_result(run_oz("blob", "verify", str(ingested["sha256"]))) == {
        "sha256": ingested["sha256"],
        "size_bytes": ingested["size_bytes"],
        "verified": True,
    }


def test_application_credential_cannot_change_iam_policy(
    migrated_stack: Settings,
    s3_application_iam_client: BaseClient,
) -> None:
    with pytest.raises(ClientError) as error:
        s3_application_iam_client.put_user_policy(
            UserName=migrated_stack.s3_application_user,
            PolicyName="forbidden-self-escalation",
            PolicyDocument=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "s3:*",
                            "Resource": "*",
                        }
                    ],
                }
            ),
        )
    response = error.value.response
    error_code = response.get("Error", {}).get("Code") or response.get("Code")
    assert str(error_code) in {
        "AccessDenied",
        "Forbidden",
        "403",
    }


def test_anonymous_s3_write_is_rejected(
    migrated_stack: Settings,
    s3_unsigned_client: BaseClient,
) -> None:
    key = f"anonymous-write-probe/{uuid.uuid4().hex}"
    error_code: str | None = None
    try:
        s3_unsigned_client.put_object(
            Bucket=migrated_stack.s3_bucket_exports,
            Key=key,
            Body=b"must not be stored",
        )
    except ClientError as exc:
        error_code = str(exc.response.get("Error", {}).get("Code"))
    else:
        pytest.fail("SeaweedFS accepted an anonymous object write")
    assert error_code in {"AccessDenied", "Forbidden", "403"}
