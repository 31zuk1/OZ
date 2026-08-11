"""SQLAlchemy models for the OZ Kernel provenance database.

PostgreSQL is the sole authoritative database for Phase 0.  The schema models
byte identity and acquisition provenance only; document identity deliberately
does not appear here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates

from oz.domain import AccessTier, AcquisitionStatus, ArtifactRole, SourceKind

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with deterministic constraint names for Alembic."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _enum_values[EnumT: StrEnum](enum_class: type[EnumT]) -> list[str]:
    """Persist string-enum values (``public``), not Python member names."""

    return [member.value for member in enum_class]


ACCESS_TIER_ENUM = Enum(
    AccessTier,
    name="access_tier",
    values_callable=_enum_values,
    validate_strings=True,
)
ARTIFACT_ROLE_ENUM = Enum(
    ArtifactRole,
    name="artifact_role",
    values_callable=_enum_values,
    validate_strings=True,
)
SOURCE_KIND_ENUM = Enum(
    SourceKind,
    name="source_locator_kind",
    values_callable=_enum_values,
    validate_strings=True,
)
ACQUISITION_STATUS_ENUM = Enum(
    AcquisitionStatus,
    name="acquisition_status",
    values_callable=_enum_values,
    validate_strings=True,
)


def utc_now() -> datetime:
    """Return an aware UTC timestamp suitable for ORM defaults."""

    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Reject naive datetimes and normalize aware values to UTC."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetimes are not allowed; provide timezone-aware UTC")
    return value.astimezone(UTC)


class Blob(Base):
    """One unique byte sequence and its immutable object-storage location."""

    __tablename__ = "blobs"
    __table_args__ = (
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_lower_hex"),
        CheckConstraint("size_bytes >= 0", name="size_bytes_nonnegative"),
        CheckConstraint("length(bucket) > 0", name="bucket_nonempty"),
        CheckConstraint("length(object_key) > 0", name="object_key_nonempty"),
        CheckConstraint(
            "object_key = 'sha256/' || substring(sha256 from 1 for 2) || '/' || "
            "substring(sha256 from 3 for 2) || '/' || sha256",
            name="content_addressed_object_key",
        ),
        CheckConstraint(
            "jsonb_typeof(storage_metadata_json) = 'object'",
            name="storage_metadata_object",
        ),
        UniqueConstraint("bucket", "object_key", name="uq_blobs_bucket_object_key"),
    )

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    media_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    storage_etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    storage_metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    artifacts: Mapped[list[Artifact]] = relationship(back_populates="blob")

    @validates("created_at", "last_verified_at")
    def _validate_timestamps(self, _key: str, value: datetime | None) -> datetime | None:
        return None if value is None else ensure_utc(value)


class Artifact(Base):
    """The role and access policy under which OZ treats a blob."""

    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint(
            "blob_sha256",
            "role",
            "access_tier",
            name="uq_artifacts_blob_role_access_tier",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    blob_sha256: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("blobs.sha256", ondelete="RESTRICT"),
        nullable=False,
    )
    role: Mapped[ArtifactRole] = mapped_column(ARTIFACT_ROLE_ENUM, nullable=False)
    access_tier: Mapped[AccessTier] = mapped_column(ACCESS_TIER_ENUM, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )

    blob: Mapped[Blob] = relationship(back_populates="artifacts")
    observations: Mapped[list[AcquisitionObservation]] = relationship(back_populates="artifact")

    @validates("created_at")
    def _validate_created_at(self, _key: str, value: datetime) -> datetime:
        return ensure_utc(value)


class SourceLocator(Base):
    """An exact source locator, retaining both original and normalized forms."""

    __tablename__ = "source_locators"
    __table_args__ = (
        CheckConstraint("length(uri) > 0", name="uri_nonempty"),
        CheckConstraint("length(normalized_uri) > 0", name="normalized_uri_nonempty"),
        CheckConstraint("last_seen_at >= first_seen_at", name="seen_order"),
        # Identity uses the original URI so normalization never discards a source
        # spelling.  normalized_uri remains indexed for conservative grouping.
        UniqueConstraint("kind", "uri", name="uq_source_locators_kind_uri"),
        Index("ix_source_locators_kind_normalized_uri", "kind", "normalized_uri"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    kind: Mapped[SourceKind] = mapped_column(SOURCE_KIND_ENUM, nullable=False)
    uri: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_uri: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )

    observations: Mapped[list[AcquisitionObservation]] = relationship(
        back_populates="source_locator"
    )

    @validates("created_at", "first_seen_at", "last_seen_at")
    def _validate_timestamps(self, _key: str, value: datetime) -> datetime:
        return ensure_utc(value)


class AcquisitionRun(Base):
    """One invocation of an acquisition tool, including failed invocations."""

    __tablename__ = "acquisition_runs"
    __table_args__ = (
        CheckConstraint("length(tool_name) > 0", name="tool_name_nonempty"),
        CheckConstraint("length(tool_version) > 0", name="tool_version_nonempty"),
        CheckConstraint("jsonb_typeof(config_json) = 'object'", name="config_object"),
        CheckConstraint(
            "(status = 'running' AND finished_at IS NULL) OR "
            "(status IN ('succeeded', 'failed') AND finished_at IS NOT NULL)",
            name="status_finished_at_consistent",
        ),
        CheckConstraint(
            "status <> 'failed' OR error_message IS NOT NULL",
            name="failed_has_error",
        ),
        CheckConstraint(
            "finished_at IS NULL OR finished_at >= started_at",
            name="run_time_order",
        ),
        Index("ix_acquisition_runs_status_started_at", "status", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[AcquisitionStatus] = mapped_column(
        ACQUISITION_STATUS_ENUM,
        nullable=False,
        default=AcquisitionStatus.RUNNING,
        server_default=text("'running'::acquisition_status"),
    )
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_version: Mapped[str] = mapped_column(String(64), nullable=False)
    config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    observations: Mapped[list[AcquisitionObservation]] = relationship(back_populates="run")

    @validates("started_at", "finished_at")
    def _validate_timestamps(self, _key: str, value: datetime | None) -> datetime | None:
        return None if value is None else ensure_utc(value)


class AcquisitionObservation(Base):
    """A source observation made during one acquisition run.

    ``artifact_id`` is nullable so failed HTTP responses and interrupted
    downloads can retain status, headers, redirects, and an error without
    claiming that any blob was acquired.
    """

    __tablename__ = "acquisition_observations"
    __table_args__ = (
        CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 100 AND 599",
            name="http_status_range",
        ),
        CheckConstraint(
            "jsonb_typeof(response_headers_json) = 'object'",
            name="response_headers_object",
        ),
        CheckConstraint(
            "jsonb_typeof(redirect_chain_json) = 'array'",
            name="redirect_chain_array",
        ),
        CheckConstraint(
            "jsonb_typeof(source_metadata_json) = 'object'",
            name="source_metadata_object",
        ),
        CheckConstraint(
            "artifact_id IS NOT NULL OR error_message IS NOT NULL",
            name="artifact_or_error_present",
        ),
        Index("ix_acquisition_observations_run_id", "run_id"),
        Index("ix_acquisition_observations_source_locator_id", "source_locator_id"),
        Index("ix_acquisition_observations_artifact_id", "artifact_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("acquisition_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_locator_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("source_locators.id", ondelete="RESTRICT"),
        nullable=False,
    )
    artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("artifacts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )
    http_status: Mapped[int | None] = mapped_column(nullable=True)
    response_headers_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    redirect_chain_json: Mapped[list[Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    source_metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    run: Mapped[AcquisitionRun] = relationship(back_populates="observations")
    source_locator: Mapped[SourceLocator] = relationship(back_populates="observations")
    artifact: Mapped[Artifact | None] = relationship(back_populates="observations")

    @validates("observed_at")
    def _validate_observed_at(self, _key: str, value: datetime) -> datetime:
        return ensure_utc(value)


__all__ = [
    "ACCESS_TIER_ENUM",
    "ACQUISITION_STATUS_ENUM",
    "ARTIFACT_ROLE_ENUM",
    "SOURCE_KIND_ENUM",
    "AcquisitionObservation",
    "AcquisitionRun",
    "Artifact",
    "Base",
    "Blob",
    "SourceLocator",
    "ensure_utc",
    "utc_now",
]
