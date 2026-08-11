"""Shared fixtures for opt-in PostgreSQL and S3 integration tests."""

from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import boto3
import pytest
from alembic import command
from alembic.config import Config
from botocore import UNSIGNED
from botocore.client import BaseClient
from botocore.config import Config as BotoConfig
from sqlalchemy import Engine

from oz.config import Settings
from oz.db.session import engine_from_settings, normalize_database_url
from oz.storage.s3 import S3BlobStorage

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

CliRunner = Callable[..., subprocess.CompletedProcess[str]]


def _is_loopback(host: str | None) -> bool:
    if host is None:
        return False
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _alembic_config(database_url: object) -> Config:
    config = Config(str(REPOSITORY_ROOT / "alembic.ini"))
    config.attributes["database_url"] = database_url
    return config


@pytest.fixture(scope="session")
def integration_settings() -> Settings:
    """Load only an explicitly enabled, loopback-bound integration stack."""

    if os.environ.get("OZ_RUN_INTEGRATION") != "1":
        pytest.skip("integration tests require OZ_RUN_INTEGRATION=1")

    settings = Settings()
    database_host = normalize_database_url(settings.database_url).host
    s3_host = urlsplit(settings.s3_endpoint_url).hostname
    if not _is_loopback(database_host) or not _is_loopback(s3_host):
        pytest.fail(
            "integration tests refuse non-loopback PostgreSQL or S3 endpoints; "
            "use a local disposable stack"
        )
    return settings


@pytest.fixture(scope="session")
def migrated_stack(integration_settings: Settings) -> Settings:
    """Apply migrations and idempotently initialize buckets for workflow tests."""

    try:
        command.upgrade(_alembic_config(integration_settings.database_url), "head")
    except Exception as exc:
        pytest.fail(f"PostgreSQL migration failed: {type(exc).__name__}")

    storage = S3BlobStorage(integration_settings)
    try:
        storage.initialize_buckets(integration_settings.required_buckets)
    except Exception as exc:
        pytest.fail(f"S3 bucket initialization failed: {type(exc).__name__}")
    return integration_settings


@pytest.fixture(scope="session")
def db_engine(migrated_stack: Settings) -> Iterator[Engine]:
    engine = engine_from_settings(migrated_stack)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def s3_storage(migrated_stack: Settings) -> S3BlobStorage:
    return S3BlobStorage(migrated_stack)


@pytest.fixture(scope="session")
def s3_test_admin_client(migrated_stack: Settings) -> BaseClient:
    """Raw client used only to simulate out-of-band corruption in tests."""

    return cast(
        BaseClient,
        boto3.client(
            "s3",
            endpoint_url=migrated_stack.s3_endpoint_url,
            region_name=migrated_stack.s3_region,
            aws_access_key_id=migrated_stack.s3_access_key_id,
            aws_secret_access_key=migrated_stack.s3_secret_access_key.get_secret_value(),
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": ("path" if migrated_stack.s3_force_path_style else "auto")},
            ),
        ),
    )


@pytest.fixture(scope="session")
def s3_unsigned_client(migrated_stack: Settings) -> BaseClient:
    """Unsigned client proving anonymous writes remain disabled."""

    return cast(
        BaseClient,
        boto3.client(
            "s3",
            endpoint_url=migrated_stack.s3_endpoint_url,
            region_name=migrated_stack.s3_region,
            config=BotoConfig(
                signature_version=UNSIGNED,
                s3={"addressing_style": ("path" if migrated_stack.s3_force_path_style else "auto")},
            ),
        ),
    )


@pytest.fixture(scope="session")
def run_oz() -> CliRunner:
    """Run the installed CLI in a subprocess with the integration environment."""

    def run(
        *arguments: str,
        check: bool = True,
        timeout: float = 90,
    ) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            [sys.executable, "-m", "oz.cli", *arguments],
            cwd=REPOSITORY_ROOT,
            env=os.environ.copy(),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if check and completed.returncode != 0:
            pytest.fail(
                f"oz {' '.join(arguments)} failed with {completed.returncode}: "
                f"{completed.stderr.strip()}"
            )
        return completed

    return run
