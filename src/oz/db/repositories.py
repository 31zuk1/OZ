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
    SourceLocator,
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
    """Raised when one digest is associated with conflicting storage facts."""


@dataclass(frozen=True, slots=True)
class SuccessRecord:
    """Identifiers returned after one successful acquisition transaction."""

    run_id: uuid.UUID
    blob_sha256: str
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

        self._validate_blob_input(sha256, size_bytes, bucket, object_key)
        self._validate_locator(locator_uri, normalized_uri)
        observed = utc_now() if observed_at is None else ensure_utc(observed_at)

        with self._session_factory.begin() as session:
            run = self._lock_running_run(session, run_id)
            blob = self._upsert_blob(
                session,
                sha256=sha256,
                size_bytes=size_bytes,
                media_type=media_type,
                bucket=bucket,
                object_key=object_key,
                storage_etag=storage_etag,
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

    def mark_blob_verified(self, sha256: str, *, verified_at: datetime | None = None) -> datetime:
        """Record a successful full byte-and-size verification."""

        timestamp = utc_now() if verified_at is None else ensure_utc(verified_at)
        with self._session_factory.begin() as session:
            blob = session.execute(
                select(Blob).where(Blob.sha256 == sha256).with_for_update()
            ).scalar_one_or_none()
            if blob is None:
                raise KeyError(f"unknown blob: {sha256}")
            blob.last_verified_at = timestamp
            session.flush()
        return timestamp

    def counts(self) -> ProvenanceCounts:
        """Return row counts without loading provenance records."""

        with self._session_factory() as session:
            return ProvenanceCounts(
                blobs=session.scalar(select(func.count()).select_from(Blob)) or 0,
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

    def count_nonpublic_artifacts_in_bucket(self, bucket: str) -> int:
        """Count access-tier violations in one raw bucket."""

        statement = (
            select(func.count())
            .select_from(Artifact)
            .join(Blob, Blob.sha256 == Artifact.blob_sha256)
            .where(
                Blob.bucket == bucket,
                Artifact.access_tier != AccessTier.PUBLIC,
            )
        )
        with self._session_factory() as session:
            return int(session.scalar(statement) or 0)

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
        bucket: str,
        object_key: str,
        storage_etag: str | None,
        storage_metadata_json: Mapping[str, Any] | None,
    ) -> Blob:
        statement = (
            pg_insert(Blob)
            .values(
                sha256=sha256,
                size_bytes=size_bytes,
                media_type=media_type,
                bucket=bucket,
                object_key=object_key,
                storage_etag=storage_etag,
                storage_metadata_json=dict(storage_metadata_json or {}),
            )
            # Concurrent identical inserts can race on either the SHA primary
            # key or the redundant (bucket, object_key) unique constraint.
            # An untargeted DO NOTHING converges safely on both arbiters.
            .on_conflict_do_nothing()
        )
        session.execute(statement)
        blob = session.execute(
            select(Blob).where(Blob.sha256 == sha256).with_for_update()
        ).scalar_one()

        conflicts: list[str] = []
        if blob.size_bytes != size_bytes:
            conflicts.append(f"size {blob.size_bytes} != {size_bytes}")
        if blob.bucket != bucket:
            conflicts.append(f"bucket {blob.bucket!r} != {bucket!r}")
        if blob.object_key != object_key:
            conflicts.append(f"object key {blob.object_key!r} != {object_key!r}")
        if conflicts:
            raise BlobConflictError(
                f"conflicting facts for SHA-256 {sha256}: " + "; ".join(conflicts)
            )

        # Media type and object metadata may be learned after an initially
        # metadata-poor ingest; never replace a non-null/non-empty value.
        if blob.media_type is None and media_type is not None:
            blob.media_type = media_type
        # ETags are provider- and transfer-specific storage metadata, not byte
        # identity. ``record_success`` is reached only after the S3 boundary has
        # rehashed an existing object or completed a conditional upload, so the
        # currently observed value may safely replace a stale provider value.
        if storage_etag is not None:
            blob.storage_etag = storage_etag
        if not blob.storage_metadata_json and storage_metadata_json:
            blob.storage_metadata_json = dict(storage_metadata_json)
        return blob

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
    def _validate_blob_input(sha256: str, size_bytes: int, bucket: str, object_key: str) -> None:
        if _SHA256_RE.fullmatch(sha256) is None:
            raise ValueError("sha256 must be exactly 64 lowercase hexadecimal characters")
        if size_bytes < 0:
            raise ValueError("size_bytes must be nonnegative")
        if not bucket:
            raise ValueError("bucket must not be empty")
        expected_key = f"sha256/{sha256[:2]}/{sha256[2:4]}/{sha256}"
        if object_key != expected_key:
            raise ValueError(f"object_key must be content-addressed: {expected_key}")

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
    "BlobConflictError",
    "FailedObservationRecord",
    "InvalidRunTransitionError",
    "ProvenanceCounts",
    "ProvenanceRepository",
    "ProvenanceRepositoryError",
    "RunNotFoundError",
    "RunningRunSummary",
    "SuccessRecord",
]
