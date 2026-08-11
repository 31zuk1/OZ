"""Application service coordinating scratch, immutable S3, and provenance DB."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from oz import __version__
from oz.config import Settings
from oz.db.repositories import ProvenanceRepository
from oz.domain import AccessTier, ArtifactRole, SourceKind
from oz.ingest.file_source import SourceTooLargeError, StagedBlob, stage_local_file
from oz.ingest.http_source import (
    HttpAcquisitionError,
    HttpMetadata,
    acquire_url,
    validate_http_url,
)
from oz.ingest.locators import (
    normalize_url,
    opaque_file_locator,
    validate_nonlocal_source_uri,
)
from oz.storage.base import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobStorage,
    BlobVerification,
    content_addressed_key,
    validate_sha256,
)

_COPY_CHUNK_BYTES = 1024 * 1024


class AccessTierStorageConflict(RuntimeError):
    """A non-public artifact would expose bytes through the public bucket."""


class DuplicateRawObjectError(RuntimeError):
    """The same content address already exists in both raw buckets."""


class ScratchCleanupError(RuntimeError):
    """A completed operation could not remove one of its private temporary files."""


@dataclass(frozen=True, slots=True)
class IngestResult:
    run_id: uuid.UUID
    artifact_id: uuid.UUID
    source_locator_id: uuid.UUID
    observation_id: uuid.UUID
    sha256: str
    size_bytes: int
    media_type: str
    bucket: str
    object_key: str
    storage_etag: str | None
    uploaded: bool


@dataclass(frozen=True, slots=True)
class ExportResult:
    sha256: str
    size_bytes: int
    destination: Path


class IngestService:
    """Implement the complete Phase 0 acquisition and retrieval workflow."""

    def __init__(
        self,
        *,
        settings: Settings,
        storage: BlobStorage,
        repository: ProvenanceRepository,
    ) -> None:
        self._settings = settings
        self._storage = storage
        self._repository = repository

    def ingest_file(
        self,
        source_path: Path,
        *,
        source_uri: str | None,
        access_tier: AccessTier,
        media_type: str | None,
    ) -> IngestResult:
        """Ingest one local file without persisting its absolute path."""

        supplied_locator = (
            validate_nonlocal_source_uri(source_uri) if source_uri is not None else None
        )
        run_id = self._repository.create_run(
            tool_name="oz ingest file",
            tool_version=__version__,
            config_json={
                "source_kind": SourceKind.FILE.value,
                "access_tier": access_tier.value,
                "source_uri_supplied": supplied_locator is not None,
                "media_type_override_supplied": media_type is not None,
            },
        )
        locator_uri = supplied_locator or opaque_file_locator(run_id)
        staged: StagedBlob | None = None
        active_error: BaseException | None = None
        try:
            staged = stage_local_file(
                source_path=source_path,
                scratch_root=self._settings.resolved_scratch_root(),
                max_bytes=self._settings.oz_max_download_bytes,
                declared_media_type=media_type,
            )
            return self._persist_staged(
                run_id=run_id,
                staged=staged,
                locator_kind=SourceKind.FILE,
                locator_uri=locator_uri,
                normalized_uri=locator_uri,
                access_tier=access_tier,
                source_metadata={"original_filename": source_path.name},
            )
        except Exception as exc:
            active_error = exc
            self._record_failure(
                run_id=run_id,
                locator_kind=SourceKind.FILE,
                locator_uri=locator_uri,
                normalized_uri=locator_uri,
                error=_safe_error(exc),
                source_metadata={"original_filename": source_path.name},
            )
            raise
        except BaseException as exc:
            active_error = exc
            raise
        finally:
            if staged is not None:
                _cleanup_staged(staged, active_error)

    def ingest_url(
        self,
        url: str,
        *,
        access_tier: AccessTier,
        media_type: str | None,
        client: httpx.Client | None = None,
    ) -> IngestResult:
        """Acquire exactly one HTTP URL and its redirects; never crawl links."""

        validated_url = validate_http_url(url)
        normalized_uri = normalize_url(validated_url)
        run_id = self._repository.create_run(
            tool_name="oz ingest url",
            tool_version=__version__,
            config_json={
                "source_kind": SourceKind.URL.value,
                "access_tier": access_tier.value,
                "media_type_override_supplied": media_type is not None,
            },
        )
        staged: StagedBlob | None = None
        metadata: HttpMetadata | None = None
        active_error: BaseException | None = None
        try:
            acquisition = acquire_url(
                url=validated_url,
                scratch_root=self._settings.resolved_scratch_root(),
                max_bytes=self._settings.oz_max_download_bytes,
                timeout_seconds=self._settings.oz_http_timeout_seconds,
                user_agent=self._settings.oz_user_agent,
                media_type_override=media_type,
                client=client,
            )
            staged = acquisition.staged
            metadata = acquisition.metadata
            return self._persist_staged(
                run_id=run_id,
                staged=staged,
                locator_kind=SourceKind.URL,
                locator_uri=validated_url,
                normalized_uri=normalized_uri,
                access_tier=access_tier,
                http_status=metadata.http_status,
                response_headers=metadata.response_headers,
                redirect_chain=metadata.redirect_chain,
                source_metadata={"final_url": metadata.final_url},
            )
        except Exception as exc:
            active_error = exc
            if isinstance(exc, HttpAcquisitionError):
                metadata = exc.metadata
            self._record_failure(
                run_id=run_id,
                locator_kind=SourceKind.URL,
                locator_uri=validated_url,
                normalized_uri=normalized_uri,
                error=_safe_error(exc),
                http_status=metadata.http_status if metadata else None,
                response_headers=metadata.response_headers if metadata else None,
                redirect_chain=metadata.redirect_chain if metadata else None,
                source_metadata={"final_url": metadata.final_url} if metadata else None,
            )
            raise
        except BaseException as exc:
            active_error = exc
            raise
        finally:
            if staged is not None:
                _cleanup_staged(staged, active_error)

    def verify(self, sha256: str) -> BlobVerification:
        """Stream a database-referenced object and update verification time on success."""

        digest = validate_sha256(sha256)
        blob = self._repository.get_blob(digest)
        if blob is None:
            raise KeyError(f"unknown blob: {digest}")
        verification = self._storage.verify_blob(
            bucket=blob.bucket,
            object_key=blob.object_key,
            expected_sha256=blob.sha256,
            expected_size=blob.size_bytes,
        )
        if not verification.matches:
            raise BlobIntegrityError(
                f"stored object verification failed: expected {blob.sha256}/{blob.size_bytes}, "
                f"got {verification.sha256}/{verification.size_bytes}"
            )
        self._repository.mark_blob_verified(digest)
        return verification

    def export(self, sha256: str, destination: Path) -> ExportResult:
        """Verify into scratch, then publish a byte-identical destination safely."""

        digest = validate_sha256(sha256)
        blob = self._repository.get_blob(digest)
        if blob is None:
            raise KeyError(f"unknown blob: {digest}")
        if destination.exists():
            raise FileExistsError(f"destination already exists: {destination}")
        if destination.exists() and destination.is_dir():
            raise IsADirectoryError(f"destination is a directory: {destination}")

        scratch_root = self._settings.resolved_scratch_root()
        scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        scratch_path: Path | None = None
        destination_created = False
        active_error: BaseException | None = None
        try:
            digest_state = hashlib.sha256()
            size_bytes = 0
            with tempfile.NamedTemporaryFile(
                mode="w+b",
                prefix="oz-export-",
                suffix=".partial",
                dir=scratch_root,
                delete=False,
            ) as temporary:
                scratch_path = Path(temporary.name)
                os.chmod(scratch_path, 0o600)
                with self._storage.get_blob(blob.bucket, blob.object_key) as body:
                    while chunk := body.read(_COPY_CHUNK_BYTES):
                        temporary.write(chunk)
                        digest_state.update(chunk)
                        size_bytes += len(chunk)
                temporary.flush()
                os.fsync(temporary.fileno())
            if digest_state.hexdigest() != blob.sha256 or size_bytes != blob.size_bytes:
                raise BlobIntegrityError("refusing to export bytes that fail database verification")

            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as publish:
                destination_created = True
                os.chmod(destination, 0o600)
                with scratch_path.open("rb") as source:
                    shutil.copyfileobj(source, publish, length=_COPY_CHUNK_BYTES)
                publish.flush()
                os.fsync(publish.fileno())

            self._repository.mark_blob_verified(digest)
            return ExportResult(sha256=digest, size_bytes=size_bytes, destination=destination)
        except BaseException as exc:
            active_error = exc
            if destination_created:
                _cleanup_paths((destination,), active_error)
            raise
        finally:
            _cleanup_paths((scratch_path,), active_error)

    def _persist_staged(
        self,
        *,
        run_id: uuid.UUID,
        staged: StagedBlob,
        locator_kind: SourceKind,
        locator_uri: str,
        normalized_uri: str,
        access_tier: AccessTier,
        http_status: int | None = None,
        response_headers: dict[str, str] | None = None,
        redirect_chain: list[dict[str, Any]] | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> IngestResult:
        bucket = self._choose_raw_bucket(staged, access_tier)
        put = self._storage.put_blob(
            bucket=bucket,
            source_path=staged.path,
            sha256=staged.sha256,
            size_bytes=staged.size_bytes,
            media_type=staged.media_type,
        )
        recorded = self._repository.record_success(
            run_id=run_id,
            sha256=staged.sha256,
            size_bytes=staged.size_bytes,
            media_type=staged.media_type,
            bucket=bucket,
            object_key=put.head.object_key,
            storage_etag=put.head.etag,
            storage_metadata_json=put.head.metadata,
            locator_kind=locator_kind,
            locator_uri=locator_uri,
            normalized_uri=normalized_uri,
            access_tier=access_tier,
            artifact_role=ArtifactRole.RAW_SOURCE,
            http_status=http_status,
            response_headers_json=response_headers,
            redirect_chain_json=redirect_chain,
            source_metadata_json=source_metadata,
        )
        return IngestResult(
            run_id=recorded.run_id,
            artifact_id=recorded.artifact_id,
            source_locator_id=recorded.source_locator_id,
            observation_id=recorded.observation_id,
            sha256=staged.sha256,
            size_bytes=staged.size_bytes,
            media_type=staged.media_type,
            bucket=bucket,
            object_key=put.head.object_key,
            storage_etag=put.head.etag,
            uploaded=put.uploaded,
        )

    def _choose_raw_bucket(self, staged: StagedBlob, access_tier: AccessTier) -> str:
        public = self._settings.s3_bucket_public_raw
        restricted = self._settings.s3_bucket_restricted_raw
        existing_blob = self._repository.get_blob(staged.sha256)
        if existing_blob is not None:
            if existing_blob.bucket not in {public, restricted}:
                raise BlobIntegrityError(
                    "database blob bucket is not one of the configured raw buckets"
                )
            if existing_blob.size_bytes != staged.size_bytes:
                raise BlobIntegrityError("database size conflicts with freshly hashed source")
            if existing_blob.object_key != content_addressed_key(staged.sha256):
                raise BlobIntegrityError("database object key is not content-addressed")
            if access_tier is not AccessTier.PUBLIC and existing_blob.bucket == public:
                raise AccessTierStorageConflict(
                    "non-public artifact cannot reference a blob in the public raw bucket"
                )
            return existing_blob.bucket

        public_head = self._storage.head_blob(public, content_addressed_key(staged.sha256))
        restricted_head = self._storage.head_blob(restricted, content_addressed_key(staged.sha256))
        if public_head is not None and restricted_head is not None:
            raise DuplicateRawObjectError(
                "content address already exists in both raw buckets; operator repair is required"
            )
        if restricted_head is not None:
            return restricted
        if public_head is not None:
            if access_tier is not AccessTier.PUBLIC:
                raise AccessTierStorageConflict(
                    "non-public artifact cannot adopt an orphan in the public raw bucket"
                )
            return public
        return self._settings.raw_bucket_for(access_tier)

    def _record_failure(
        self,
        *,
        run_id: uuid.UUID,
        locator_kind: SourceKind,
        locator_uri: str,
        normalized_uri: str,
        error: str,
        http_status: int | None = None,
        response_headers: dict[str, str] | None = None,
        redirect_chain: list[dict[str, Any]] | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> None:
        try:
            self._repository.record_failed_observation(
                run_id=run_id,
                locator_kind=locator_kind,
                locator_uri=locator_uri,
                normalized_uri=normalized_uri,
                error_message=error,
                http_status=http_status,
                response_headers_json=response_headers,
                redirect_chain_json=redirect_chain,
                source_metadata_json=source_metadata,
            )
        except Exception:
            with suppress(Exception):
                self._repository.fail_run(run_id, error)


def _safe_error(exc: BaseException) -> str:
    """Return useful evidence without leaking a local absolute path or secret."""

    if isinstance(
        exc,
        (
            AccessTierStorageConflict,
            BlobIntegrityError,
            BlobNotFoundError,
            DuplicateRawObjectError,
            HttpAcquisitionError,
            SourceTooLargeError,
        ),
    ):
        return str(exc)[:2000]
    if isinstance(exc, httpx.HTTPError):
        return f"{type(exc).__name__}: HTTP acquisition failed"[:2000]
    return f"{type(exc).__name__}: acquisition failed"


def _cleanup_staged(staged: StagedBlob, active_error: BaseException | None) -> None:
    try:
        staged.cleanup()
    except OSError as cleanup_error:
        if active_error is not None:
            active_error.add_note(
                f"scratch cleanup also failed ({type(cleanup_error).__name__}); "
                "inspect OZ_SCRATCH_ROOT"
            )
            return
        raise ScratchCleanupError(
            "scratch cleanup failed; inspect OZ_SCRATCH_ROOT and run `oz doctor`"
        ) from cleanup_error


def _cleanup_paths(paths: tuple[Path | None, ...], active_error: BaseException | None) -> None:
    cleanup_errors: list[OSError] = []
    for path in paths:
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            cleanup_errors.append(cleanup_error)
    if not cleanup_errors:
        return
    if active_error is not None:
        for recorded_error in cleanup_errors:
            active_error.add_note(
                f"temporary-file cleanup also failed ({type(recorded_error).__name__}); "
                "inspect OZ_SCRATCH_ROOT and the destination directory"
            )
        return
    raise ScratchCleanupError(
        "temporary-file cleanup failed; inspect OZ_SCRATCH_ROOT and the destination directory"
    ) from cleanup_errors[0]
