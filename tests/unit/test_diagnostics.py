"""Focused tests for non-destructive doctor warnings."""

from pathlib import Path

from oz.config import Settings
from oz.diagnostics import CheckStatus, _check_exposure, _check_scratch


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": "postgresql+psycopg://oz:password@127.0.0.1:5432/oz",
        "s3_endpoint_url": "http://127.0.0.1:8333",
        "s3_access_key_id": "test-access-key",
        "s3_secret_access_key": "test-secret-key",
        "oz_object_data_root": tmp_path / "objects",
        "oz_postgres_data_root": tmp_path / "postgres",
        "oz_scratch_root": tmp_path / "scratch",
        "oz_max_download_bytes": 1,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_doctor_warns_for_external_hostname_containing_postgres(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        database_url="postgresql+psycopg://oz:password@evil-postgres.example.test/oz",
    )
    items = []

    _check_exposure(settings, items)

    assert items[0].status is CheckStatus.WARNING
    assert "evil-postgres.example.test" in items[0].detail


def test_doctor_warns_when_test_only_private_http_access_is_enabled(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, oz_http_allow_private_networks_for_tests=True)
    items = []

    _check_exposure(settings, items)

    assert items[0].status is CheckStatus.WARNING
    assert "test-only private HTTP network access is enabled" in items[0].detail


def test_doctor_warns_without_deleting_oz_partial_files(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    scratch = settings.resolved_scratch_root()
    scratch.mkdir(parents=True)
    residue = scratch / "oz-ingest-crash.partial"
    residue.write_bytes(b"partial original")
    items = []

    _check_scratch(settings, items)

    assert items[0].status is CheckStatus.WARNING
    assert "1 OZ partial file" in items[0].detail
    assert residue.read_bytes() == b"partial original"
