"""Operational checks for configuration, services, capacity, and split-brain state."""

from __future__ import annotations

import ipaddress
import os
import shutil
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url

from oz.config import Settings
from oz.db.repositories import ProvenanceRepository
from oz.storage.base import content_addressed_key
from oz.storage.s3 import S3BlobStorage


class CheckStatus(StrEnum):
    OK = "ok"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class DiagnosticItem:
    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True, slots=True)
class DoctorReport:
    items: tuple[DiagnosticItem, ...]

    @property
    def healthy(self) -> bool:
        return all(item.status is not CheckStatus.ERROR for item in self.items)


def run_doctor(
    *,
    settings: Settings,
    engine: Engine,
    repository: ProvenanceRepository,
    storage: S3BlobStorage,
    alembic_ini: Path = Path("alembic.ini"),
) -> DoctorReport:
    """Run non-destructive readiness and consistency checks."""

    items: list[DiagnosticItem] = [
        DiagnosticItem("configuration", CheckStatus.OK, "validated environment settings loaded")
    ]
    database_ready = _check_database(engine, items)
    migration_ready = database_ready and _check_migrations(repository, alembic_ini, items)
    if migration_ready:
        _check_running_runs(repository, items)
    buckets_ready = _check_s3(settings, storage, items)
    _check_scratch(settings, items)
    _check_capacity("object data root", settings.oz_object_data_root, items)
    _check_capacity("PostgreSQL data root", settings.oz_postgres_data_root, items)
    _check_exposure(settings, items)
    if migration_ready and buckets_ready:
        _check_blob_references(settings, repository, storage, items)
    items.append(
        DiagnosticItem(
            "backup topology",
            CheckStatus.WARNING,
            "one 14 TB HDD is a single point of failure, not a backup; "
            "maintain tested off-host copies",
        )
    )
    return DoctorReport(tuple(items))


def _check_database(engine: Engine, items: list[DiagnosticItem]) -> bool:
    try:
        with engine.connect() as connection:
            timezone = connection.execute(text("SHOW TIMEZONE")).scalar_one()
            connection.execute(text("SELECT 1")).scalar_one()
    except Exception as exc:
        items.append(
            DiagnosticItem(
                "PostgreSQL connection", CheckStatus.ERROR, f"{type(exc).__name__}: unavailable"
            )
        )
        return False
    status = CheckStatus.OK if str(timezone).upper() == "UTC" else CheckStatus.ERROR
    items.append(DiagnosticItem("PostgreSQL connection", status, f"connected; timezone={timezone}"))
    return status is CheckStatus.OK


def _check_migrations(
    repository: ProvenanceRepository, alembic_ini: Path, items: list[DiagnosticItem]
) -> bool:
    try:
        config = AlembicConfig(str(alembic_ini))
        expected = tuple(ScriptDirectory.from_config(config).get_heads())
        current = repository.database_revisions()
    except Exception as exc:
        items.append(
            DiagnosticItem(
                "Alembic migration", CheckStatus.ERROR, f"{type(exc).__name__}: state unreadable"
            )
        )
        return False
    if set(current) != set(expected):
        items.append(
            DiagnosticItem(
                "Alembic migration",
                CheckStatus.ERROR,
                f"database heads={current or ('<none>',)}; expected={expected}",
            )
        )
        return False
    items.append(DiagnosticItem("Alembic migration", CheckStatus.OK, f"at head {expected}"))
    return True


def _check_s3(settings: Settings, storage: S3BlobStorage, items: list[DiagnosticItem]) -> bool:
    try:
        bucket_states = {
            bucket: storage.bucket_exists(bucket) for bucket in settings.required_buckets
        }
    except Exception as exc:
        items.append(
            DiagnosticItem(
                "S3 endpoint", CheckStatus.ERROR, f"{type(exc).__name__}: unavailable or denied"
            )
        )
        return False
    items.append(DiagnosticItem("S3 endpoint", CheckStatus.OK, "authenticated request succeeded"))
    missing = [bucket for bucket, exists in bucket_states.items() if not exists]
    if missing:
        items.append(
            DiagnosticItem(
                "required S3 buckets",
                CheckStatus.ERROR,
                "missing: " + ", ".join(missing) + "; run `oz storage init`",
            )
        )
        return False
    items.append(
        DiagnosticItem(
            "required S3 buckets", CheckStatus.OK, f"all {len(settings.required_buckets)} exist"
        )
    )
    return True


def _check_scratch(settings: Settings, items: list[DiagnosticItem]) -> None:
    root = settings.resolved_scratch_root()
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(prefix="oz-doctor-", dir=root)
        try:
            os.write(handle, b"oz-doctor")
            os.fsync(handle)
        finally:
            os.close(handle)
            Path(temporary_name).unlink(missing_ok=True)
        free = shutil.disk_usage(root).free
        partial_count = sum(
            1
            for entry in root.iterdir()
            if entry.is_file()
            and entry.name.endswith(".partial")
            and entry.name.startswith(("oz-ingest-", "oz-export-"))
        )
    except Exception as exc:
        items.append(
            DiagnosticItem(
                "scratch directory", CheckStatus.ERROR, f"{type(exc).__name__}: not writable"
            )
        )
        return
    status = (
        CheckStatus.OK
        if free >= settings.oz_max_download_bytes and partial_count == 0
        else CheckStatus.WARNING
    )
    residue = (
        ""
        if partial_count == 0
        else f"; {partial_count} OZ partial file(s) present (may be active or crash residue)"
    )
    items.append(
        DiagnosticItem(
            "scratch directory",
            status,
            f"writable; {_gib(free)} GiB free; max source "
            f"{settings.oz_max_download_bytes} bytes{residue}",
        )
    )


def _check_capacity(name: str, configured: Path, items: list[DiagnosticItem]) -> None:
    path = configured.expanduser().resolve()
    if not path.exists():
        items.append(DiagnosticItem(name, CheckStatus.ERROR, "configured directory does not exist"))
        return
    try:
        usage = shutil.disk_usage(path)
    except OSError as exc:
        items.append(DiagnosticItem(name, CheckStatus.ERROR, f"{type(exc).__name__}: unreadable"))
        return
    status = CheckStatus.WARNING if usage.free < 5 * 1024**3 else CheckStatus.OK
    items.append(
        DiagnosticItem(
            name,
            status,
            f"{_gib(usage.free)} GiB free of {_gib(usage.total)} GiB at configured root",
        )
    )


def _check_exposure(settings: Settings, items: list[DiagnosticItem]) -> None:
    warnings: list[str] = []
    if settings.oz_http_allow_private_networks_for_tests:
        warnings.append(
            "test-only private HTTP network access is enabled; disable it outside integration tests"
        )
    if not _is_loopback(settings.oz_s3_bind_host):
        warnings.append(f"S3 bind host is {settings.oz_s3_bind_host!r}")
    if not _is_loopback(settings.oz_postgres_bind_host):
        warnings.append(f"PostgreSQL bind host is {settings.oz_postgres_bind_host!r}")
    endpoint = urlsplit(settings.s3_endpoint_url)
    if endpoint.scheme == "http" and endpoint.hostname and not _is_loopback(endpoint.hostname):
        warnings.append("S3 endpoint uses plaintext HTTP beyond loopback")
    try:
        database_host = make_url(settings.database_url).host
    except Exception:
        database_host = None
    if database_host and not _is_loopback(database_host) and database_host.lower() != "postgres":
        warnings.append(f"PostgreSQL endpoint host is {database_host!r}; verify network controls")
    if warnings:
        items.append(DiagnosticItem("endpoint exposure", CheckStatus.WARNING, "; ".join(warnings)))
    else:
        items.append(
            DiagnosticItem(
                "endpoint exposure", CheckStatus.OK, "service bindings are loopback-only"
            )
        )


def _check_blob_references(
    settings: Settings,
    repository: ProvenanceRepository,
    storage: S3BlobStorage,
    items: list[DiagnosticItem],
) -> None:
    blobs = repository.list_blobs()
    blobs_by_sha256 = {blob.sha256: blob for blob in blobs}
    locations = repository.list_blob_locations(
        storage_backend_name=settings.oz_storage_backend_name
    )
    referenced = {(location.bucket, location.object_key) for location in locations}
    problems: list[str] = []
    configured_raw_buckets = {
        settings.s3_bucket_public_raw,
        settings.s3_bucket_restricted_raw,
    }
    backend = repository.get_storage_backend(settings.oz_storage_backend_name)
    if backend is not None and backend.backend_type != settings.oz_storage_backend_type:
        problems.append(f"configured backend type mismatch for {settings.oz_storage_backend_name}")
    if blobs and not locations:
        problems.append("no blob locations exist in the configured storage backend")

    for location in locations:
        blob = blobs_by_sha256.get(location.blob_sha256)
        if blob is None:
            problems.append(f"location references unknown blob {location.blob_sha256}")
            continue
        if location.bucket not in configured_raw_buckets:
            problems.append(f"unconfigured raw bucket for {location.blob_sha256}")
            continue
        if location.object_key != content_addressed_key(location.blob_sha256):
            problems.append(f"non-content-addressed DB key for {location.blob_sha256}")
            continue
        if location.storage_classification == "unknown":
            problems.append(f"unknown storage classification for {location.blob_sha256}")
        if (
            location.bucket == settings.s3_bucket_public_raw
            and location.storage_classification != "public"
        ):
            problems.append(
                f"non-public classified location in public bucket for {location.blob_sha256}"
            )
        if location.state != "available":
            problems.append(f"location state {location.state!r} for {location.blob_sha256}")
        head = storage.head_blob(location.bucket, location.object_key)
        if head is None:
            problems.append(f"missing object for {location.blob_sha256}")
        elif head.size_bytes != blob.size_bytes:
            problems.append(f"size mismatch for {location.blob_sha256}")

    orphan_count = 0
    try:
        for bucket in (
            settings.s3_bucket_public_raw,
            settings.s3_bucket_restricted_raw,
        ):
            for key in storage.iter_blob_keys(bucket):
                if (bucket, key) not in referenced:
                    orphan_count += 1
    except Exception as exc:
        problems.append(f"object listing failed ({type(exc).__name__})")
    unsafe_public_observations = repository.count_nonpublic_observations_in_public_locations(
        settings.s3_bucket_public_raw
    )
    if orphan_count:
        problems.append(f"{orphan_count} unreferenced raw object(s)")
    if unsafe_public_observations:
        problems.append(
            f"{unsafe_public_observations} non-public observation(s) reference public raw locations"
        )

    if problems:
        items.append(
            DiagnosticItem("blob/object consistency", CheckStatus.ERROR, "; ".join(problems[:20]))
        )
    else:
        items.append(
            DiagnosticItem(
                "blob/object consistency",
                CheckStatus.OK,
                f"{len(blobs)} blob(s), {len(locations)} configured-backend location(s); "
                "no raw orphans",
            )
        )


def _check_running_runs(repository: ProvenanceRepository, items: list[DiagnosticItem]) -> None:
    try:
        summary = repository.running_run_summary()
    except Exception as exc:
        items.append(
            DiagnosticItem(
                "unfinished acquisition runs",
                CheckStatus.ERROR,
                f"{type(exc).__name__}: status unavailable",
            )
        )
        return
    if summary.count == 0:
        items.append(
            DiagnosticItem(
                "unfinished acquisition runs",
                CheckStatus.OK,
                "none",
            )
        )
        return
    oldest = (
        summary.oldest_started_at.isoformat()
        if summary.oldest_started_at is not None
        else "unknown"
    )
    items.append(
        DiagnosticItem(
            "unfinished acquisition runs",
            CheckStatus.WARNING,
            f"{summary.count} running run(s), oldest started {oldest}; "
            "may be active or crash residue",
        )
    )


def _is_loopback(host: str) -> bool:
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _gib(byte_count: int) -> str:
    return f"{byte_count / 1024**3:.1f}"
