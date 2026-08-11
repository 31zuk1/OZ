"""Operator CLI for the intentionally small OZ Kernel Phase 0 surface."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from pydantic import ValidationError

from oz import __version__
from oz.config import S3AdminSettings, Settings
from oz.db.repositories import ProvenanceRepository
from oz.db.session import create_session_factory, engine_from_settings
from oz.diagnostics import CheckStatus, run_doctor
from oz.domain import AccessTier
from oz.ingest.service import IngestResult, IngestService
from oz.storage.s3 import S3BlobStorage
from oz.storage.seaweed_iam import SeaweedIAMProvisioner

app = typer.Typer(
    name="oz",
    help="Preserve immutable source bytes and acquisition provenance.",
    no_args_is_help=True,
    invoke_without_command=True,
)
storage_app = typer.Typer(help="Initialize S3-compatible storage.", no_args_is_help=True)
ingest_app = typer.Typer(help="Acquire one file or URL.", no_args_is_help=True)
blob_app = typer.Typer(help="Verify or export a stored blob.", no_args_is_help=True)
app.add_typer(storage_app, name="storage")
app.add_typer(ingest_app, name="ingest")
app.add_typer(blob_app, name="blob")


@app.callback()
def main(
    version: Annotated[
        bool | None,
        typer.Option("--version", help="Show the OZ Kernel version and exit.", is_eager=True),
    ] = None,
) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit()


@app.command("doctor")
def doctor_command() -> None:
    """Check configuration, dependencies, capacity, exposure, and consistency."""

    settings = _load_settings()
    engine = engine_from_settings(settings)
    try:
        repository = ProvenanceRepository(create_session_factory(engine))
        storage = S3BlobStorage(settings)
        report = run_doctor(
            settings=settings,
            engine=engine,
            repository=repository,
            storage=storage,
        )
    finally:
        engine.dispose()
    icons = {
        CheckStatus.OK: "OK",
        CheckStatus.WARNING: "WARN",
        CheckStatus.ERROR: "ERROR",
    }
    for item in report.items:
        typer.echo(f"[{icons[item.status]}] {item.name}: {item.detail}")
    if not report.healthy:
        raise typer.Exit(code=1)


@storage_app.command("init")
def storage_init_command() -> None:
    """Create all required buckets without changing existing buckets."""

    settings = _load_settings()
    admin_settings = _load_admin_settings()
    if settings.s3_access_key_id == admin_settings.s3_admin_access_key_id:
        _fail("S3 application and administrator access keys must be distinct")
    storage = S3BlobStorage.for_admin(settings, admin_settings)
    created = _call_or_exit(lambda: storage.initialize_buckets(settings.required_buckets))
    if settings.s3_iam_provisioning_mode == "seaweedfs":
        _call_or_exit(lambda: SeaweedIAMProvisioner(settings, admin_settings).provision())
    application_storage = S3BlobStorage(settings)
    _call_or_exit(lambda: _require_application_buckets(application_storage, settings))
    created_set = set(created)
    for bucket in settings.required_buckets:
        state = "created" if bucket in created_set else "already exists"
        typer.echo(f"{bucket}: {state}")


@ingest_app.command("file")
def ingest_file_command(
    path: Annotated[
        Path,
        typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True),
    ],
    access_tier: Annotated[
        AccessTier,
        typer.Option("--access-tier", case_sensitive=False),
    ],
    source_uri: Annotated[
        str | None,
        typer.Option(
            "--source-uri",
            help="Environment-independent URI with a scheme; no local path or credentials.",
        ),
    ] = None,
    media_type: Annotated[
        str | None,
        typer.Option("--media-type", help="Declaration; recognizable magic bytes take precedence."),
    ] = None,
) -> None:
    """Stage, hash, and ingest one regular local file."""

    service, dispose = _build_service()
    try:
        result = _call_or_exit(
            lambda: service.ingest_file(
                path,
                source_uri=source_uri,
                access_tier=access_tier,
                media_type=media_type,
            )
        )
    finally:
        dispose()
    _print_ingest_result(result)


@ingest_app.command("url")
def ingest_url_command(
    url: Annotated[str, typer.Argument(help="One absolute HTTP(S) URL; links are not crawled.")],
    access_tier: Annotated[
        AccessTier,
        typer.Option("--access-tier", case_sensitive=False),
    ],
    media_type: Annotated[
        str | None,
        typer.Option("--media-type", help="Declaration; recognizable magic bytes take precedence."),
    ] = None,
) -> None:
    """Download and ingest exactly one URL with bounded streaming."""

    service, dispose = _build_service()
    try:
        result = _call_or_exit(
            lambda: service.ingest_url(url, access_tier=access_tier, media_type=media_type)
        )
    finally:
        dispose()
    _print_ingest_result(result)


@blob_app.command("verify")
def blob_verify_command(
    sha256: Annotated[str, typer.Argument(help="64-character SHA-256 digest")],
) -> None:
    """Re-read one object from S3 and compare both digest and measured size."""

    service, dispose = _build_service()
    try:
        verification = _call_or_exit(lambda: service.verify(sha256))
    finally:
        dispose()
    typer.echo(
        json.dumps(
            {
                "sha256": verification.sha256,
                "size_bytes": verification.size_bytes,
                "verified": verification.matches,
            },
            sort_keys=True,
        )
    )


@blob_app.command("export")
def blob_export_command(
    sha256: Annotated[str, typer.Argument(help="64-character SHA-256 digest")],
    destination: Annotated[Path, typer.Argument(help="Output file path")],
) -> None:
    """Export verified bytes; refuse existing files by default."""

    service, dispose = _build_service()
    try:
        result = _call_or_exit(lambda: service.export(sha256, destination))
    finally:
        dispose()
    typer.echo(
        json.dumps(
            {
                "sha256": result.sha256,
                "size_bytes": result.size_bytes,
                "destination": str(result.destination),
            },
            sort_keys=True,
        )
    )


def _load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        typer.echo("Invalid configuration:", err=True)
        for error in exc.errors(include_input=False, include_url=False):
            field = ".".join(str(item) for item in error["loc"])
            typer.echo(f"- {field}: {error['msg']}", err=True)
        raise typer.Exit(code=2) from None


def _load_admin_settings() -> S3AdminSettings:
    try:
        return S3AdminSettings()
    except ValidationError as exc:
        typer.echo("Invalid storage administrator configuration:", err=True)
        for error in exc.errors(include_input=False, include_url=False):
            field = ".".join(str(item) for item in error["loc"])
            typer.echo(f"- {field}: {error['msg']}", err=True)
        raise typer.Exit(code=2) from None


def _build_service() -> tuple[IngestService, Callable[[], None]]:
    settings = _load_settings()
    engine = engine_from_settings(settings)
    repository = ProvenanceRepository(create_session_factory(engine))
    storage = S3BlobStorage(settings)
    return (
        IngestService(settings=settings, storage=storage, repository=repository),
        engine.dispose,
    )


def _call_or_exit[T](call: Callable[[], T]) -> T:
    try:
        return call()
    except (KeyboardInterrupt, typer.Abort):
        raise
    except Exception as exc:
        _fail(_safe_cli_error(exc))


def _require_application_buckets(storage: S3BlobStorage, settings: Settings) -> None:
    for bucket in settings.required_buckets:
        if not storage.bucket_exists(bucket):
            raise RuntimeError("application credential cannot access a required bucket")


def _safe_cli_error(exc: BaseException) -> str:
    """Describe failure without echoing paths, URLs, credentials, or provider payloads."""

    return f"{type(exc).__name__}: operation failed; details withheld; run `oz doctor`"


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _print_ingest_result(result: IngestResult) -> None:
    typer.echo(
        json.dumps(
            {
                "run_id": str(result.run_id),
                "artifact_id": str(result.artifact_id),
                "source_locator_id": str(result.source_locator_id),
                "observation_id": str(result.observation_id),
                "storage_backend_id": str(result.storage_backend_id),
                "blob_location_id": str(result.blob_location_id),
                "sha256": result.sha256,
                "size_bytes": result.size_bytes,
                "media_type": result.media_type,
                "bucket": result.bucket,
                "object_key": result.object_key,
                "storage_etag": result.storage_etag,
                "object_uploaded": result.uploaded,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    app()
