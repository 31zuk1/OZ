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

from oz.config import S3AdminSettings, Settings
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
def s3_admin_settings(integration_settings: Settings) -> S3AdminSettings:
    admin_settings = S3AdminSettings()
    if admin_settings.s3_admin_access_key_id == integration_settings.s3_access_key_id:
        pytest.fail("integration S3 administrator and application keys must be distinct")
    return admin_settings


@pytest.fixture(scope="session")
def migrated_stack(
    integration_settings: Settings,
    s3_admin_settings: S3AdminSettings,
    run_oz: CliRunner,
) -> Settings:
    """Apply migrations and idempotently initialize buckets for workflow tests."""

    try:
        command.upgrade(_alembic_config(integration_settings.database_url), "head")
    except Exception as exc:
        pytest.fail(f"PostgreSQL migration failed: {type(exc).__name__}")

    # The CLI loads the admin settings itself. Keeping this as a dependency makes
    # missing or accidentally shared credentials fail before any S3 mutation.
    assert s3_admin_settings.s3_admin_access_key_id
    run_oz("storage", "init")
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
def s3_test_admin_client(
    migrated_stack: Settings,
    s3_admin_settings: S3AdminSettings,
) -> BaseClient:
    """Raw client used only to simulate out-of-band corruption in tests."""

    return cast(
        BaseClient,
        boto3.client(
            "s3",
            endpoint_url=migrated_stack.s3_endpoint_url,
            region_name=migrated_stack.s3_region,
            aws_access_key_id=s3_admin_settings.s3_admin_access_key_id,
            aws_secret_access_key=(s3_admin_settings.s3_admin_secret_access_key.get_secret_value()),
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": ("path" if migrated_stack.s3_force_path_style else "auto")},
            ),
        ),
    )


@pytest.fixture(scope="session")
def s3_application_client(migrated_stack: Settings) -> BaseClient:
    """Raw S3 client signed with the normal data-plane credential."""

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
def s3_application_iam_client(migrated_stack: Settings) -> BaseClient:
    """IAM client signed with the data-plane key for negative authorization tests."""

    return cast(
        BaseClient,
        boto3.client(
            "iam",
            endpoint_url=migrated_stack.s3_endpoint_url,
            region_name=migrated_stack.s3_region,
            aws_access_key_id=migrated_stack.s3_access_key_id,
            aws_secret_access_key=migrated_stack.s3_secret_access_key.get_secret_value(),
            config=BotoConfig(signature_version="v4"),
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
        disable_admin_credentials: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        if disable_admin_credentials:
            # Explicit empty values override a developer's optional .env file.
            # Normal commands ignore these fields; storage init must reject them.
            environment["S3_ADMIN_ACCESS_KEY_ID"] = ""
            environment["S3_ADMIN_SECRET_ACCESS_KEY"] = ""
        completed = subprocess.run(
            [sys.executable, "-m", "oz.cli", *arguments],
            cwd=REPOSITORY_ROOT,
            env=environment,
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
