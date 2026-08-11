"""Transactional persistence operations for acquisition provenance."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, inspect, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from oz.domain import AccessTier, AcquisitionStatus, ArtifactRole, SourceKind

from .models import (
    AcquisitionObservation,
    AcquisitionRun,
    Artifact,
    Blob,
    BlobLocation,
    SourceLocator,
    StorageBackend,
    ensure_utc,
    utc_now,
)
from .session import SessionFactory

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ProvenanceRepositoryError(RuntimeError):
    """Base error for provenance persistence failures."""


class RunNotFoundError(ProvenanceRepositoryError):
    """Raised when an acquisition run identifier does not exist."""


class InvalidRunTransitionError(ProvenanceRepositoryError):
    """Raised when a terminal run is asked to transition again."""


class BlobConflictError(ProvenanceRepositoryError):
    """Raised when one digest is associated with conflicting byte facts."""


class BlobLocationConflictError(ProvenanceRepositoryError):
    """Raised when a physical storage location has conflicting facts."""


class StorageBackendConflictError(ProvenanceRepositoryError):
    """Raised when a stable backend name changes type."""


class AmbiguousBlobLocationError(ProvenanceRepositoryError):
    """Raised when a caller has not selected one of multiple blob copies."""


@dataclass(frozen=True, slots=True)
class SuccessRecord:
    """Identifiers returned after one successful acquisition transaction."""

    run_id: uuid.UUID
    blob_sha256: str
    storage_backend_id: uuid.UUID
    blob_location_id: uuid.UUID
    artifact_id: uuid.UUID
    source_locator_id: uuid.UUID
    observation_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class FailedObservationRecord:
    """Identifiers returned after recording a failed source observation."""

    run_id: uuid.UUID
    source_locator_id: uuid.UUID
    observation_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class ProvenanceCounts:
    """Small aggregate used by diagnostics and integration tests."""

    blobs: int
    storage_backends: int
    blob_locations: int
    artifacts: int
    source_locators: int
    acquisition_runs: int
    acquisition_observations: int


@dataclass(frozen=True, slots=True)
class RunningRunSummary:
    """Unfinished run evidence used by non-destructive diagnostics."""

    count: int
    oldest_started_at: datetime | None


class ProvenanceRepository:
    """Own the short transactions used by the Phase 0 ingest service.

    A run is committed first, allowing a later source, storage, or database
    failure to be retained.  Successful blob/artifact/locator/observation
    recording and the run's transition to ``succeeded`` happen atomically in a
    second transaction.
    """

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def create_run(
        self,
        *,
        tool_name: str,
        tool_version: str,
        config_json: Mapping[str, Any] | None = None,
        started_at: datetime | None = None,
    ) -> uuid.UUID:
        """Create and commit a running acquisition record."""

        if not tool_name.strip():
            raise ValueError("tool_name must not be empty")
        if not tool_version.strip():
            raise ValueError("tool_version must not be empty")
        start = utc_now() if started_at is None else ensure_utc(started_at)
        run = AcquisitionRun(
            started_at=start,
            status=AcquisitionStatus.RUNNING,
            tool_name=tool_name,
            tool_version=tool_version,
            config_json=dict(config_json or {}),
        )
        with self._session_factory.begin() as session:
            session.add(run)
            session.flush()
        return run.id

    def record_success(
        self,
        *,
        run_id: uuid.UUID,
        sha256: str,
        size_bytes: int,
        media_type: str | None,
        bucket: str,
        object_key: str,
        storage_etag: str | None,
        storage_backend_name: str,
        storage_backend_type: str,
        storage_classification: str,
        locator_kind: SourceKind,
        locator_uri: str,
        normalized_uri: str,
        access_tier: AccessTier,
        artifact_role: ArtifactRole = ArtifactRole.RAW_SOURCE,
        storage_metadata_json: Mapping[str, Any] | None = None,
        observed_at: datetime | None = None,
        http_status: int | None = None,
        response_headers_json: Mapping[str, Any] | None = None,
        redirect_chain_json: Sequence[Any] | None = None,
        source_metadata_json: Mapping[str, Any] | None = None,
    ) -> SuccessRecord:
        """Atomically record all provenance facts and finish a run.

        PostgreSQL upserts make concurrent ingestion converge on one blob, one
        role/access artifact, and one exact source locator.  A fresh observation
        is always inserted, preserving every acquisition act.
        """

        self._validate_blob_input(sha256, size_bytes)
        self._validate_location_input(
            bucket=bucket,
            object_key=object_key,
            sha256=sha256,
            storage_backend_name=storage_backend_name,
            storage_backend_type=storage_backend_type,
            storage_classification=storage_classification,
        )
        self._validate_locator(locator_uri, normalized_uri)
        observed = utc_now() if observed_at is None else ensure_utc(observed_at)

        with self._session_factory.begin() as session:
            run = self._lock_running_run(session, run_id)
            blob = self._upsert_blob(
                session,
                sha256=sha256,
                size_bytes=size_bytes,
                media_type=media_type,
            )
            storage_backend = self._upsert_storage_backend(
                session,
                name=storage_backend_name,
                backend_type=storage_backend_type,
            )
            blob_location = self._upsert_blob_location(
                session,
                blob_sha256=blob.sha256,
                storage_backend_id=storage_backend.id,
                bucket=bucket,
                object_key=object_key,
                storage_etag=storage_etag,
                storage_classification=storage_classification,
                storage_metadata_json=storage_metadata_json,
            )
            artifact_id = self._upsert_artifact(
                session,
                blob_sha256=blob.sha256,
                role=artifact_role,
                access_tier=access_tier,
            )
            locator_id = self._upsert_locator(
                session,
                kind=locator_kind,
                uri=locator_uri,
                normalized_uri=normalized_uri,
                observed_at=observed,
            )
            observation = AcquisitionObservation(
                run_id=run.id,
                source_locator_id=locator_id,
                artifact_id=artifact_id,
                blob_location_id=blob_location.id,
                observed_at=observed,
                http_status=http_status,
                response_headers_json=dict(response_headers_json or {}),
                redirect_chain_json=list(redirect_chain_json or []),
                source_metadata_json=dict(source_metadata_json or {}),
                error_message=None,
            )
            session.add(observation)
            run.status = AcquisitionStatus.SUCCEEDED
            run.finished_at = max(utc_now(), run.started_at, observed)
            run.error_message = None
            session.flush()
            result = SuccessRecord(
                run_id=run.id,
                blob_sha256=blob.sha256,
                storage_backend_id=storage_backend.id,
                blob_location_id=blob_location.id,
                artifact_id=artifact_id,
                source_locator_id=locator_id,
                observation_id=observation.id,
            )
        return result

    def fail_run(
        self,
        run_id: uuid.UUID,
        error_message: str,
        *,
        finished_at: datetime | None = None,
    ) -> uuid.UUID:
        """Mark a run failed when no useful source observation is available.

        Repeating the same failure operation is safe.  A succeeded run is never
        rewritten as failed.
        """

        error = self._validate_error(error_message)
        finished = utc_now() if finished_at is None else ensure_utc(finished_at)
        with self._session_factory.begin() as session:
            run = self._lock_run(session, run_id)
            if run.status is AcquisitionStatus.SUCCEEDED:
                raise InvalidRunTransitionError(f"acquisition run {run_id} has already succeeded")
            if run.status is AcquisitionStatus.FAILED:
                return run.id
            run.status = AcquisitionStatus.FAILED
            run.finished_at = max(finished, run.started_at)
            run.error_message = error
            session.flush()
        return run_id

    def record_failed_observation(
        self,
        *,
        run_id: uuid.UUID,
        locator_kind: SourceKind,
        locator_uri: str,
        normalized_uri: str,
        error_message: str,
        observed_at: datetime | None = None,
        http_status: int | None = None,
        response_headers_json: Mapping[str, Any] | None = None,
        redirect_chain_json: Sequence[Any] | None = None,
        source_metadata_json: Mapping[str, Any] | None = None,
    ) -> FailedObservationRecord:
        """Atomically retain failed source evidence and mark the run failed."""

        self._validate_locator(locator_uri, normalized_uri)
        error = self._validate_error(error_message)
        observed = utc_now() if observed_at is None else ensure_utc(observed_at)
        with self._session_factory.begin() as session:
            run = self._lock_running_run(session, run_id)
            locator_id = self._upsert_locator(
                session,
                kind=locator_kind,
                uri=locator_uri,
                normalized_uri=normalized_uri,
                observed_at=observed,
            )
            observation = AcquisitionObservation(
                run_id=run.id,
                source_locator_id=locator_id,
                artifact_id=None,
                observed_at=observed,
                http_status=http_status,
                response_headers_json=dict(response_headers_json or {}),
                redirect_chain_json=list(redirect_chain_json or []),
                source_metadata_json=dict(source_metadata_json or {}),
                error_message=error,
            )
            session.add(observation)
            run.status = AcquisitionStatus.FAILED
            run.finished_at = max(utc_now(), run.started_at, observed)
            run.error_message = error
            session.flush()
            result = FailedObservationRecord(
                run_id=run.id,
                source_locator_id=locator_id,
                observation_id=observation.id,
            )
        return result

    # A concise alias reads naturally in exception handlers.
    record_failure = record_failed_observation

    def get_blob(self, sha256: str) -> Blob | None:
        """Return a detached blob record, if present."""

        with self._session_factory() as session:
            return session.get(Blob, sha256)

    def get_storage_backend(self, name: str) -> StorageBackend | None:
        """Return a backend by its stable environment-configured name."""

        statement = select(StorageBackend).where(StorageBackend.name == name)
        with self._session_factory() as session:
            return session.scalar(statement)

    def get_blob_location(
        self,
        sha256: str,
        *,
        storage_backend_name: str,
        bucket: str | None = None,
    ) -> BlobLocation | None:
        """Select one copy, rejecting an ambiguous backend-only lookup."""

        statement = (
            select(BlobLocation)
            .join(StorageBackend)
            .where(
                BlobLocation.blob_sha256 == sha256,
                StorageBackend.name == storage_backend_name,
            )
            .order_by(BlobLocation.created_at, BlobLocation.id)
        )
        if bucket is not None:
            statement = statement.where(BlobLocation.bucket == bucket)
        with self._session_factory() as session:
            locations = list(session.scalars(statement.limit(2)))
        if len(locations) > 1:
            raise AmbiguousBlobLocationError(
                f"multiple locations for SHA-256 {sha256} in backend "
                f"{storage_backend_name!r}; select a bucket"
            )
        return locations[0] if locations else None

    def list_blob_locations(
        self,
        *,
        sha256: str | None = None,
        storage_backend_name: str | None = None,
    ) -> list[BlobLocation]:
        """List independently verifiable copies in deterministic order."""

        statement = select(BlobLocation).order_by(
            BlobLocation.created_at,
            BlobLocation.id,
        )
        if sha256 is not None:
            statement = statement.where(BlobLocation.blob_sha256 == sha256)
        if storage_backend_name is not None:
            statement = statement.join(StorageBackend).where(
                StorageBackend.name == storage_backend_name
            )
        with self._session_factory() as session:
            return list(session.scalars(statement))

    def get_run(self, run_id: uuid.UUID) -> AcquisitionRun | None:
        """Return a detached acquisition run, if present."""

        with self._session_factory() as session:
            return session.get(AcquisitionRun, run_id)

    def list_blobs(self, *, limit: int | None = None) -> list[Blob]:
        """List blob records deterministically for diagnostics."""

        statement = select(Blob).order_by(Blob.created_at, Blob.sha256)
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be nonnegative")
            statement = statement.limit(limit)
        with self._session_factory() as session:
            return list(session.scalars(statement))

    def list_observations_for_run(self, run_id: uuid.UUID) -> list[AcquisitionObservation]:
        """Return all observations for a run in stable order."""

        statement = (
            select(AcquisitionObservation)
            .where(AcquisitionObservation.run_id == run_id)
            .order_by(
                AcquisitionObservation.observed_at,
                AcquisitionObservation.id,
            )
        )
        with self._session_factory() as session:
            return list(session.scalars(statement))

    def mark_blob_location_verified(
        self,
        location_id: uuid.UUID,
        *,
        verified_at: datetime | None = None,
    ) -> datetime:
        """Record successful byte-and-size verification for one copy only."""

        timestamp = utc_now() if verified_at is None else ensure_utc(verified_at)
        with self._session_factory.begin() as session:
            location = session.execute(
                select(BlobLocation).where(BlobLocation.id == location_id).with_for_update()
            ).scalar_one_or_none()
            if location is None:
                raise KeyError(f"unknown blob location: {location_id}")
            location.last_verified_at = timestamp
            location.state = "available"
            session.flush()
        return timestamp

    def mark_blob_location_state(self, location_id: uuid.UUID, *, state: str) -> None:
        """Record detected absence or corruption for one storage copy."""

        if state not in {"available", "missing", "corrupt"}:
            raise ValueError("state must be available, missing, or corrupt")
        with self._session_factory.begin() as session:
            location = session.execute(
                select(BlobLocation).where(BlobLocation.id == location_id).with_for_update()
            ).scalar_one_or_none()
            if location is None:
                raise KeyError(f"unknown blob location: {location_id}")
            location.state = state
            session.flush()

    def counts(self) -> ProvenanceCounts:
        """Return row counts without loading provenance records."""

        with self._session_factory() as session:
            return ProvenanceCounts(
                blobs=session.scalar(select(func.count()).select_from(Blob)) or 0,
                storage_backends=session.scalar(select(func.count()).select_from(StorageBackend))
                or 0,
                blob_locations=session.scalar(select(func.count()).select_from(BlobLocation)) or 0,
                artifacts=session.scalar(select(func.count()).select_from(Artifact)) or 0,
                source_locators=session.scalar(select(func.count()).select_from(SourceLocator))
                or 0,
                acquisition_runs=session.scalar(select(func.count()).select_from(AcquisitionRun))
                or 0,
                acquisition_observations=session.scalar(
                    select(func.count()).select_from(AcquisitionObservation)
                )
                or 0,
            )

    def running_run_summary(self) -> RunningRunSummary:
        """Count unfinished runs without deciding whether they are active or stale."""

        statement = select(
            func.count(AcquisitionRun.id),
            func.min(AcquisitionRun.started_at),
        ).where(AcquisitionRun.status == AcquisitionStatus.RUNNING)
        with self._session_factory() as session:
            count, oldest = session.execute(statement).one()
        return RunningRunSummary(count=int(count or 0), oldest_started_at=oldest)

    def count_nonpublic_observations_in_public_locations(self, bucket: str) -> int:
        """Count observations that directly link non-public data to a public copy."""

        statement = (
            select(func.count())
            .select_from(AcquisitionObservation)
            .join(Artifact, Artifact.id == AcquisitionObservation.artifact_id)
            .join(
                BlobLocation,
                BlobLocation.id == AcquisitionObservation.blob_location_id,
            )
            .where(
                Artifact.access_tier != AccessTier.PUBLIC,
                BlobLocation.bucket == bucket,
                BlobLocation.storage_classification == AccessTier.PUBLIC.value,
            )
        )
        with self._session_factory() as session:
            return int(session.scalar(statement) or 0)

    def count_nonpublic_artifacts_in_bucket(self, bucket: str) -> int:
        """Backward-compatible alias for the observation-level invariant check."""

        return self.count_nonpublic_observations_in_public_locations(bucket)

    def database_revisions(self) -> tuple[str, ...]:
        """Return applied Alembic revision identifiers (empty before migration)."""

        with self._session_factory() as session:
            connection = session.connection()
            if not inspect(connection).has_table("alembic_version"):
                return ()
            rows = session.execute(
                text("SELECT version_num FROM alembic_version ORDER BY version_num")
            )
            return tuple(str(row.version_num) for row in rows)

    @staticmethod
    def _lock_run(session: Session, run_id: uuid.UUID) -> AcquisitionRun:
        run = session.execute(
            select(AcquisitionRun).where(AcquisitionRun.id == run_id).with_for_update()
        ).scalar_one_or_none()
        if run is None:
            raise RunNotFoundError(f"unknown acquisition run: {run_id}")
        return run

    @classmethod
    def _lock_running_run(cls, session: Session, run_id: uuid.UUID) -> AcquisitionRun:
        run = cls._lock_run(session, run_id)
        if run.status is not AcquisitionStatus.RUNNING:
            raise InvalidRunTransitionError(
                f"acquisition run {run_id} is already {run.status.value}"
            )
        return run

    @staticmethod
    def _upsert_blob(
        session: Session,
        *,
        sha256: str,
        size_bytes: int,
        media_type: str | None,
    ) -> Blob:
        statement = (
            pg_insert(Blob)
            .values(
                sha256=sha256,
                size_bytes=size_bytes,
                detected_media_type=media_type,
            )
            .on_conflict_do_nothing(index_elements=[Blob.sha256])
        )
        session.execute(statement)
        blob = session.execute(
            select(Blob).where(Blob.sha256 == sha256).with_for_update()
        ).scalar_one()

        conflicts: list[str] = []
        if blob.size_bytes != size_bytes:
            conflicts.append(f"size {blob.size_bytes} != {size_bytes}")
        if conflicts:
            raise BlobConflictError(
                f"conflicting facts for SHA-256 {sha256}: " + "; ".join(conflicts)
            )

        # Detection may improve after an initially metadata-poor ingest, but a
        # later source declaration must not rewrite an existing byte fact.
        if blob.detected_media_type is None and media_type is not None:
            blob.detected_media_type = media_type
        return blob

    @staticmethod
    def _upsert_storage_backend(
        session: Session,
        *,
        name: str,
        backend_type: str,
    ) -> StorageBackend:
        statement = (
            pg_insert(StorageBackend)
            .values(name=name, backend_type=backend_type)
            .on_conflict_do_nothing(constraint="uq_storage_backends_name")
        )
        session.execute(statement)
        backend = session.execute(
            select(StorageBackend).where(StorageBackend.name == name).with_for_update()
        ).scalar_one()
        if backend.backend_type != backend_type:
            raise StorageBackendConflictError(
                f"storage backend {name!r} is {backend.backend_type!r}, not {backend_type!r}"
            )
        return backend

    @classmethod
    def _upsert_blob_location(
        cls,
        session: Session,
        *,
        blob_sha256: str,
        storage_backend_id: uuid.UUID,
        bucket: str,
        object_key: str,
        storage_etag: str | None,
        storage_classification: str,
        storage_metadata_json: Mapping[str, Any] | None,
    ) -> BlobLocation:
        statement = (
            pg_insert(BlobLocation)
            .values(
                blob_sha256=blob_sha256,
                storage_backend_id=storage_backend_id,
                bucket=bucket,
                object_key=object_key,
                storage_etag=storage_etag,
                storage_classification=storage_classification,
                state="available",
                storage_metadata_json=dict(storage_metadata_json or {}),
            )
            .on_conflict_do_nothing(constraint="uq_blob_locations_backend_bucket_object_key")
        )
        session.execute(statement)
        location = session.execute(
            select(BlobLocation)
            .where(
                BlobLocation.storage_backend_id == storage_backend_id,
                BlobLocation.bucket == bucket,
                BlobLocation.object_key == object_key,
            )
            .with_for_update()
        ).scalar_one()
        if location.blob_sha256 != blob_sha256:
            raise BlobLocationConflictError(
                f"storage location {bucket!r}/{object_key!r} belongs to "
                f"SHA-256 {location.blob_sha256}, not {blob_sha256}"
            )

        location.storage_classification = cls._escalate_storage_classification(
            current=location.storage_classification,
            observed=storage_classification,
        )
        # ETags are provider- and transfer-specific metadata, not identity. This
        # method is reached only after full verification or conditional create.
        if storage_etag is not None:
            location.storage_etag = storage_etag
        if not location.storage_metadata_json and storage_metadata_json:
            location.storage_metadata_json = dict(storage_metadata_json)
        location.state = "available"
        return location

    @staticmethod
    def _upsert_artifact(
        session: Session,
        *,
        blob_sha256: str,
        role: ArtifactRole,
        access_tier: AccessTier,
    ) -> uuid.UUID:
        statement = (
            pg_insert(Artifact)
            .values(
                blob_sha256=blob_sha256,
                role=role,
                access_tier=access_tier,
            )
            .on_conflict_do_nothing(constraint="uq_artifacts_blob_role_access_tier")
            .returning(Artifact.id)
        )
        artifact_id = session.execute(statement).scalar_one_or_none()
        if artifact_id is not None:
            return artifact_id
        return session.execute(
            select(Artifact.id).where(
                Artifact.blob_sha256 == blob_sha256,
                Artifact.role == role,
                Artifact.access_tier == access_tier,
            )
        ).scalar_one()

    @staticmethod
    def _upsert_locator(
        session: Session,
        *,
        kind: SourceKind,
        uri: str,
        normalized_uri: str,
        observed_at: datetime,
    ) -> uuid.UUID:
        statement = (
            pg_insert(SourceLocator)
            .values(
                kind=kind,
                uri=uri,
                normalized_uri=normalized_uri,
                first_seen_at=observed_at,
                last_seen_at=observed_at,
            )
            .on_conflict_do_update(
                constraint="uq_source_locators_kind_uri",
                set_={
                    "first_seen_at": func.least(SourceLocator.first_seen_at, observed_at),
                    "last_seen_at": func.greatest(SourceLocator.last_seen_at, observed_at),
                },
            )
            .returning(SourceLocator.id)
        )
        return session.execute(statement).scalar_one()

    @staticmethod
    def _validate_blob_input(sha256: str, size_bytes: int) -> None:
        if _SHA256_RE.fullmatch(sha256) is None:
            raise ValueError("sha256 must be exactly 64 lowercase hexadecimal characters")
        if size_bytes < 0:
            raise ValueError("size_bytes must be nonnegative")

    @staticmethod
    def _validate_location_input(
        *,
        sha256: str,
        bucket: str,
        object_key: str,
        storage_backend_name: str,
        storage_backend_type: str,
        storage_classification: str,
    ) -> None:
        if not bucket:
            raise ValueError("bucket must not be empty")
        if not storage_backend_name.strip():
            raise ValueError("storage_backend_name must not be empty")
        if not storage_backend_type.strip():
            raise ValueError("storage_backend_type must not be empty")
        if storage_classification not in {
            AccessTier.PUBLIC.value,
            AccessTier.INTERNAL.value,
            AccessTier.RESTRICTED.value,
            AccessTier.NDA.value,
        }:
            raise ValueError("new storage locations require a known access classification")
        expected_key = f"sha256/{sha256[:2]}/{sha256[2:4]}/{sha256}"
        if object_key != expected_key:
            raise ValueError(f"object_key must be content-addressed: {expected_key}")

    @staticmethod
    def _escalate_storage_classification(*, current: str, observed: str) -> str:
        """Apply a monotonic sensitivity lattice; never weaken a location."""

        if current == "unknown":
            raise BlobLocationConflictError(
                "legacy storage classification is unknown; operator review is required"
            )
        rank = {
            AccessTier.PUBLIC.value: 0,
            AccessTier.INTERNAL.value: 1,
            AccessTier.RESTRICTED.value: 2,
            AccessTier.NDA.value: 3,
        }
        if current not in rank or observed not in rank:
            raise BlobLocationConflictError("unsupported storage classification")
        return current if rank[current] >= rank[observed] else observed

    @staticmethod
    def _validate_locator(uri: str, normalized_uri: str) -> None:
        if not uri:
            raise ValueError("locator_uri must not be empty")
        if not normalized_uri:
            raise ValueError("normalized_uri must not be empty")

    @staticmethod
    def _validate_error(error_message: str) -> str:
        error = error_message.strip()
        if not error:
            raise ValueError("error_message must not be empty")
        return error


__all__ = [
    "AmbiguousBlobLocationError",
    "BlobConflictError",
    "BlobLocationConflictError",
    "FailedObservationRecord",
    "InvalidRunTransitionError",
    "ProvenanceCounts",
    "ProvenanceRepository",
    "ProvenanceRepositoryError",
    "RunNotFoundError",
    "RunningRunSummary",
    "StorageBackendConflictError",
    "SuccessRecord",
]
