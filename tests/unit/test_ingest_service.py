"""Unit tests for orchestration across scratch, storage, and provenance boundaries."""

from __future__ import annotations

import hashlib
import io
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

import pytest

from oz.config import Settings
from oz.domain import AccessTier
from oz.ingest.file_source import StagedBlob
from oz.ingest.service import IngestService
from oz.storage.base import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobVerification,
    ObjectHead,
    PutResult,
    content_addressed_key,
)


@dataclass(slots=True)
class FakeBlob:
    sha256: str
    size_bytes: int
    detected_media_type: str | None


@dataclass(slots=True)
class FakeLocation:
    id: UUID
    blob_sha256: str
    bucket: str
    object_key: str
    storage_etag: str | None
    storage_classification: str
    state: str = "available"


@dataclass(frozen=True, slots=True)
class FakeSuccessRecord:
    run_id: UUID
    storage_backend_id: UUID
    blob_location_id: UUID
    artifact_id: UUID
    source_locator_id: UUID
    observation_id: UUID


class FakeRepository:
    """Preserve the service-visible uniqueness and observation semantics in memory."""

    def __init__(self) -> None:
        self._next_id = 0
        self.blobs: dict[str, FakeBlob] = {}
        self.backends: dict[str, UUID] = {}
        self.locations: dict[tuple[str, str, str], FakeLocation] = {}
        self.artifacts: dict[tuple[str, object, object], UUID] = {}
        self.locators: dict[tuple[object, str], UUID] = {}
        self.run_calls: list[dict[str, Any]] = []
        self.success_calls: list[dict[str, Any]] = []
        self.failure_calls: list[dict[str, Any]] = []
        self.failed_runs: list[tuple[UUID, str]] = []
        self.verified: list[UUID] = []
        self.record_success_error: BaseException | None = None

    def _uuid(self) -> UUID:
        self._next_id += 1
        return UUID(int=self._next_id)

    def create_run(self, **facts: Any) -> UUID:
        run_id = self._uuid()
        self.run_calls.append({"run_id": run_id, **facts})
        return run_id

    def get_blob(self, sha256: str) -> FakeBlob | None:
        return self.blobs.get(sha256)

    def record_success(self, **facts: Any) -> FakeSuccessRecord:
        if self.record_success_error is not None:
            raise self.record_success_error
        self.success_calls.append(facts)
        digest = facts["sha256"]
        if digest not in self.blobs:
            self.blobs[digest] = FakeBlob(
                sha256=digest,
                size_bytes=facts["size_bytes"],
                detected_media_type=facts["media_type"],
            )
        backend_id = self.backends.setdefault(facts["storage_backend_name"], self._uuid())
        location_key = (
            facts["storage_backend_name"],
            facts["bucket"],
            facts["object_key"],
        )
        location = self.locations.get(location_key)
        if location is None:
            location = FakeLocation(
                id=self._uuid(),
                blob_sha256=digest,
                bucket=facts["bucket"],
                object_key=facts["object_key"],
                storage_etag=facts["storage_etag"],
                storage_classification=facts["storage_classification"],
            )
            self.locations[location_key] = location
        artifact_key = (digest, facts["artifact_role"], facts["access_tier"])
        locator_key = (facts["locator_kind"], facts["locator_uri"])
        artifact_id = self.artifacts.setdefault(artifact_key, self._uuid())
        locator_id = self.locators.setdefault(locator_key, self._uuid())
        return FakeSuccessRecord(
            run_id=facts["run_id"],
            storage_backend_id=backend_id,
            blob_location_id=location.id,
            artifact_id=artifact_id,
            source_locator_id=locator_id,
            observation_id=self._uuid(),
        )

    def record_failed_observation(self, **facts: Any) -> None:
        self.failure_calls.append(facts)

    def fail_run(self, run_id: UUID, error: str) -> None:
        self.failed_runs.append((run_id, error))

    def list_blob_locations(
        self,
        *,
        sha256: str | None = None,
        storage_backend_name: str | None = None,
    ) -> list[FakeLocation]:
        return [
            location
            for (backend_name, _bucket, _key), location in self.locations.items()
            if (sha256 is None or location.blob_sha256 == sha256)
            and (storage_backend_name is None or backend_name == storage_backend_name)
        ]

    def mark_blob_location_verified(self, location_id: UUID) -> None:
        self.verified.append(location_id)
        for location in self.locations.values():
            if location.id == location_id:
                location.state = "available"

    def mark_blob_location_state(self, location_id: UUID, *, state: str) -> None:
        for location in self.locations.values():
            if location.id == location_id:
                location.state = state
                return
        raise KeyError(location_id)


class FakeStorage:
    """Content-addressed in-memory storage with immutable put semantics."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.heads: dict[tuple[str, str], ObjectHead] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.upload_count = 0
        self.put_error: BaseException | None = None

    def initialize_buckets(self, buckets: tuple[str, ...]) -> tuple[str, ...]:
        return buckets

    def bucket_exists(self, bucket: str) -> bool:
        return True

    def head_blob(self, bucket: str, object_key: str) -> ObjectHead | None:
        return self.heads.get((bucket, object_key))

    def put_blob(
        self,
        *,
        bucket: str,
        source_path: Path,
        sha256: str,
        size_bytes: int,
        media_type: str,
    ) -> PutResult:
        facts = {
            "bucket": bucket,
            "source_path": source_path,
            "sha256": sha256,
            "size_bytes": size_bytes,
            "media_type": media_type,
        }
        self.put_calls.append(facts)
        if self.put_error is not None:
            raise self.put_error
        payload = source_path.read_bytes()
        assert hashlib.sha256(payload).hexdigest() == sha256
        assert len(payload) == size_bytes
        key = content_addressed_key(sha256)
        existing = self.head_blob(bucket, key)
        if existing is not None:
            if self.objects[(bucket, key)] != payload:
                raise BlobIntegrityError("fake existing object differs")
            return PutResult(head=existing, uploaded=False)
        head = ObjectHead(
            bucket=bucket,
            object_key=key,
            size_bytes=size_bytes,
            etag="fake-etag",
            metadata={"sha256": sha256, "size-bytes": str(size_bytes)},
            media_type=media_type,
        )
        self.objects[(bucket, key)] = payload
        self.heads[(bucket, key)] = head
        self.upload_count += 1
        return PutResult(head=head, uploaded=True)

    @contextmanager
    def get_blob(self, bucket: str, object_key: str) -> Iterator[BinaryIO]:
        try:
            payload = self.objects[(bucket, object_key)]
        except KeyError as exc:
            raise BlobNotFoundError("fake object missing") from exc
        body = io.BytesIO(payload)
        try:
            yield body
        finally:
            body.close()

    def verify_blob(
        self,
        *,
        bucket: str,
        object_key: str,
        expected_sha256: str,
        expected_size: int,
    ) -> BlobVerification:
        try:
            payload = self.objects[(bucket, object_key)]
        except KeyError as exc:
            raise BlobNotFoundError("fake object missing") from exc
        actual_sha256 = hashlib.sha256(payload).hexdigest()
        return BlobVerification(
            sha256=actual_sha256,
            size_bytes=len(payload),
            matches=actual_sha256 == expected_sha256 and len(payload) == expected_size,
        )


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://oz:password@127.0.0.1:5432/oz",
        s3_endpoint_url="http://127.0.0.1:8333",
        s3_access_key_id="test-access-key",
        s3_secret_access_key="test-secret-key",
        oz_scratch_root=tmp_path / "scratch",
        oz_max_download_bytes=1_000_000,
    )


def make_service(
    tmp_path: Path,
) -> tuple[IngestService, FakeRepository, FakeStorage, Settings]:
    settings = make_settings(tmp_path)
    repository = FakeRepository()
    storage = FakeStorage()
    service = IngestService(
        settings=settings,
        repository=repository,  # type: ignore[arg-type]
        storage=storage,
    )
    return service, repository, storage, settings


def assert_scratch_empty(settings: Settings) -> None:
    scratch = settings.resolved_scratch_root()
    assert not scratch.exists() or list(scratch.iterdir()) == []


def test_ingest_same_bytes_twice_keeps_one_object_and_two_observations(
    tmp_path: Path,
) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"same immutable bytes")

    first = service.ingest_file(
        source,
        source_uri="urn:unit:source:first",
        access_tier=AccessTier.PUBLIC,
        media_type="application/octet-stream",
    )
    second = service.ingest_file(
        source,
        source_uri="urn:unit:source:second",
        access_tier=AccessTier.PUBLIC,
        media_type="application/octet-stream",
    )

    assert first.sha256 == second.sha256
    assert first.artifact_id == second.artifact_id
    assert first.source_locator_id != second.source_locator_id
    assert first.observation_id != second.observation_id
    assert first.uploaded is True
    assert second.uploaded is False
    assert storage.upload_count == 1
    assert len(storage.objects) == 1
    assert len(repository.blobs) == 1
    assert len(repository.success_calls) == 2
    assert_scratch_empty(settings)
    assert str(source.resolve()) not in repr(repository.run_calls)
    assert str(source.resolve()) not in repr(repository.success_calls)


def test_url_with_credential_query_is_rejected_before_run_or_observation(
    tmp_path: Path,
) -> None:
    service, repository, _storage, settings = make_service(tmp_path)

    with pytest.raises(ValueError, match="credential"):
        service.ingest_url(
            "https://unit.test/source?token=must-not-persist",
            access_tier=AccessTier.RESTRICTED,
            media_type=None,
        )

    assert repository.run_calls == []
    assert repository.success_calls == []
    assert repository.failure_calls == []
    assert_scratch_empty(settings)


def test_same_blob_can_have_public_and_restricted_locations_and_artifacts(
    tmp_path: Path,
) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"sensitive after public")
    public = service.ingest_file(
        source,
        source_uri="urn:unit:public-observation",
        access_tier=AccessTier.PUBLIC,
        media_type=None,
    )

    restricted = service.ingest_file(
        source,
        source_uri="urn:unit:restricted-observation",
        access_tier=AccessTier.RESTRICTED,
        media_type=None,
    )

    assert public.sha256 == restricted.sha256
    assert public.bucket == settings.s3_bucket_public_raw
    assert restricted.bucket == settings.s3_bucket_restricted_raw
    assert public.blob_location_id != restricted.blob_location_id
    assert public.artifact_id != restricted.artifact_id
    assert storage.upload_count == 2
    assert len(storage.put_calls) == 2
    assert len(repository.blobs) == 1
    assert len(repository.locations) == 2
    assert len(repository.success_calls) == 2
    assert repository.failure_calls == []
    assert_scratch_empty(settings)


def test_restricted_then_public_also_creates_two_classified_copies(tmp_path: Path) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"same bytes from private and public sources")
    first = service.ingest_file(
        source,
        source_uri="urn:unit:restricted-first",
        access_tier=AccessTier.NDA,
        media_type=None,
    )
    second = service.ingest_file(
        source,
        source_uri="urn:unit:public-second",
        access_tier=AccessTier.PUBLIC,
        media_type=None,
    )

    assert first.bucket == settings.s3_bucket_restricted_raw
    assert second.bucket == settings.s3_bucket_public_raw
    assert {location.storage_classification for location in repository.locations.values()} == {
        "nda",
        "public",
    }
    assert storage.upload_count == 2
    assert_scratch_empty(settings)


def test_ingest_cleans_scratch_and_records_safe_failure_when_storage_put_fails(
    tmp_path: Path,
) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"upload will fail")
    storage.put_error = RuntimeError(f"upload failed for {source.resolve()}")

    with pytest.raises(RuntimeError, match="upload failed"):
        service.ingest_file(
            source,
            source_uri=None,
            access_tier=AccessTier.PUBLIC,
            media_type=None,
        )

    assert len(repository.failure_calls) == 1
    failure = repository.failure_calls[0]
    assert failure["error_message"] == "RuntimeError: acquisition failed"
    assert str(source.resolve()) not in repr(failure)
    assert failure["locator_uri"].startswith("urn:oz:local-file-observation:")
    assert_scratch_empty(settings)


def test_database_failure_leaves_recoverable_orphan_object_and_cleans_scratch(
    tmp_path: Path,
) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"database commit will fail")
    repository.record_success_error = RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        service.ingest_file(
            source,
            source_uri="urn:unit:db-failure",
            access_tier=AccessTier.PUBLIC,
            media_type=None,
        )

    assert storage.upload_count == 1
    assert len(storage.objects) == 1
    assert repository.blobs == {}
    assert len(repository.failure_calls) == 1
    assert_scratch_empty(settings)


def test_cleanup_failure_does_not_replace_primary_ingest_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"primary failure must survive")
    storage.put_error = RuntimeError("primary storage failure")

    def fail_cleanup(_staged: StagedBlob) -> None:
        raise PermissionError("path intentionally omitted from persisted error")

    monkeypatch.setattr(StagedBlob, "cleanup", fail_cleanup)

    with pytest.raises(RuntimeError, match="primary storage failure") as caught:
        service.ingest_file(
            source,
            source_uri="urn:unit:cleanup-failure",
            access_tier=AccessTier.PUBLIC,
            media_type=None,
        )

    assert any("cleanup also failed" in note for note in caught.value.__notes__)
    assert repository.failure_calls[0]["error_message"] == "RuntimeError: acquisition failed"
    for residue in settings.resolved_scratch_root().iterdir():
        residue.unlink()


def test_verify_marks_blob_only_after_full_byte_match(tmp_path: Path) -> None:
    service, repository, storage, _ = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"verify me")
    ingested = service.ingest_file(
        source,
        source_uri="urn:unit:verify",
        access_tier=AccessTier.PUBLIC,
        media_type=None,
    )

    verification = service.verify(ingested.sha256.upper())

    assert verification.matches is True
    assert repository.verified == [ingested.blob_location_id]
    storage.objects[(ingested.bucket, ingested.object_key)] = b"tampered"
    with pytest.raises(BlobIntegrityError, match="verification failed"):
        service.verify(ingested.sha256)
    assert repository.verified == [ingested.blob_location_id]
    assert repository.list_blob_locations(sha256=ingested.sha256)[0].state == "corrupt"


def test_export_writes_identical_bytes_without_overwrite_and_cleans_scratch(
    tmp_path: Path,
) -> None:
    service, repository, _, settings = make_service(tmp_path)
    payload = b"exported immutable bytes"
    source = tmp_path / "fixture.bin"
    source.write_bytes(payload)
    ingested = service.ingest_file(
        source,
        source_uri="urn:unit:export",
        access_tier=AccessTier.PUBLIC,
        media_type=None,
    )
    destination = tmp_path / "exports" / "copy.bin"

    exported = service.export(ingested.sha256, destination)

    assert exported.sha256 == ingested.sha256
    assert exported.size_bytes == len(payload)
    assert exported.destination == destination
    assert destination.read_bytes() == payload
    assert repository.verified == [ingested.blob_location_id]
    assert_scratch_empty(settings)

    destination.write_bytes(b"keep existing")
    with pytest.raises(FileExistsError, match="already exists"):
        service.export(ingested.sha256, destination)
    assert destination.read_bytes() == b"keep existing"
    assert_scratch_empty(settings)


def test_export_rejects_tampered_object_without_partial_destination(tmp_path: Path) -> None:
    service, repository, storage, settings = make_service(tmp_path)
    source = tmp_path / "fixture.bin"
    source.write_bytes(b"original")
    ingested = service.ingest_file(
        source,
        source_uri="urn:unit:tampered-export",
        access_tier=AccessTier.PUBLIC,
        media_type=None,
    )
    storage.objects[(ingested.bucket, ingested.object_key)] = b"tampered"
    destination = tmp_path / "exports" / "must-not-exist.bin"

    with pytest.raises(BlobIntegrityError, match="refusing to export"):
        service.export(ingested.sha256, destination)

    assert not destination.exists()
    assert repository.verified == []
    assert_scratch_empty(settings)


def test_verify_and_export_reject_unknown_blob(tmp_path: Path) -> None:
    service, _, _, settings = make_service(tmp_path)
    digest = "0" * 64

    with pytest.raises(KeyError, match="unknown blob"):
        service.verify(digest)
    with pytest.raises(KeyError, match="unknown blob"):
        service.export(digest, tmp_path / "unknown.bin")
    assert_scratch_empty(settings)
