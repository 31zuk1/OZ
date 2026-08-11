"""Guarded Docker Compose restart persistence integration test."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text

from oz.config import Settings
from oz.storage.s3 import S3BlobStorage

pytestmark = [pytest.mark.integration, pytest.mark.persistence]

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_SERVICES = {
    "postgres",
    "seaweed-master",
    "seaweed-volume",
    "seaweed-filer",
    "seaweed-s3",
}

CliRunner = Callable[..., subprocess.CompletedProcess[str]]


def _json_result(completed: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    return dict(json.loads(completed.stdout))


def _resolved_compose_root(path: Path) -> Path:
    expanded = path.expanduser()
    if not expanded.is_absolute():
        expanded = REPOSITORY_ROOT / expanded
    return expanded.resolve()


def _is_within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _assert_safe_compose_restart(settings: Settings) -> None:
    if os.environ.get("OZ_INTEGRATION_COMPOSE_SAFE") != "1":
        pytest.fail(
            "Compose restart requires OZ_INTEGRATION_COMPOSE_SAFE=1 after confirming "
            "this is a disposable local/CI stack"
        )

    allowed_roots = [(REPOSITORY_ROOT / ".local").resolve()]
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        allowed_roots.append(Path(runner_temp).expanduser().resolve())

    configured_roots = (
        _resolved_compose_root(settings.oz_object_data_root),
        _resolved_compose_root(settings.oz_postgres_data_root),
    )
    if not all(any(_is_within(path, root) for root in allowed_roots) for path in configured_roots):
        pytest.fail(
            "refusing Compose restart: data roots must be below repository .local/ or RUNNER_TEMP"
        )


def _run_compose(*arguments: str, timeout: float = 180) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        ["docker", "compose", *arguments],
        cwd=REPOSITORY_ROOT,
        env=os.environ.copy(),
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        pytest.fail(
            f"docker compose {' '.join(arguments)} failed with {completed.returncode}: "
            f"{completed.stderr.strip()}"
        )
    return completed


def test_compose_restart_preserves_postgresql_and_object_bytes(
    tmp_path: Path,
    migrated_stack: Settings,
    db_engine: Engine,
    s3_storage: S3BlobStorage,
    run_oz: CliRunner,
) -> None:
    if os.environ.get("OZ_RUN_COMPOSE_PERSISTENCE") != "1":
        pytest.skip("Compose persistence test requires OZ_RUN_COMPOSE_PERSISTENCE=1")
    if shutil.which("docker") is None:
        pytest.skip("Docker CLI is unavailable")
    _assert_safe_compose_restart(migrated_stack)

    services = set(_run_compose("config", "--services").stdout.splitlines())
    if services != EXPECTED_SERVICES:
        pytest.fail(f"refusing restart of unexpected Compose services: {sorted(services)}")

    payload = b"compose-persistence-" + uuid.uuid4().bytes
    source = tmp_path / "persistence-source.bin"
    source.write_bytes(payload)
    source_uri = f"urn:oz:integration:persistence:{uuid.uuid4()}"
    result = _json_result(
        run_oz(
            "ingest",
            "file",
            str(source),
            "--access-tier",
            "public",
            "--source-uri",
            source_uri,
            "--media-type",
            "application/octet-stream",
        )
    )
    digest = hashlib.sha256(payload).hexdigest()
    assert result["sha256"] == digest

    _run_compose(
        "restart",
        "postgres",
        "seaweed-master",
        "seaweed-volume",
        "seaweed-filer",
        "seaweed-s3",
    )
    _run_compose("up", "-d", "--wait")

    verified = _json_result(run_oz("blob", "verify", digest, timeout=120))
    assert verified["verified"] is True
    assert verified["sha256"] == digest

    with db_engine.connect() as connection:
        database_count = connection.scalar(
            text("SELECT count(*) FROM blobs WHERE sha256 = :sha256"),
            {"sha256": digest},
        )
    assert database_count == 1

    head = s3_storage.head_blob(str(result["bucket"]), str(result["object_key"]))
    assert head is not None
    assert head.size_bytes == len(payload)

    destination = tmp_path / "persistence-export.bin"
    run_oz("blob", "export", digest, str(destination), timeout=120)
    assert destination.read_bytes() == payload
