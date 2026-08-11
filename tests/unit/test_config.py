"""Unit tests for deployment configuration validation."""

from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import ValidationError

from oz.config import Settings
from oz.domain import AccessTier


def make_settings(overrides: Mapping[str, Any] | None = None) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql+psycopg://oz:password@127.0.0.1:5432/oz",
        "s3_endpoint_url": "http://127.0.0.1:8333",
        "s3_region": "us-east-1",
        "s3_access_key_id": "test-access-key",
        "s3_secret_access_key": "test-secret-key",
        "s3_bucket_public_raw": "oz-public-raw",
        "s3_bucket_restricted_raw": "oz-restricted-raw",
        "s3_bucket_derived": "oz-derived",
        "s3_bucket_exports": "oz-exports",
    }
    values.update(overrides or {})
    return Settings(_env_file=None, **values)


@pytest.mark.parametrize("tier", [AccessTier.INTERNAL, AccessTier.RESTRICTED, AccessTier.NDA])
def test_nonpublic_access_tiers_map_to_restricted_bucket(tier: AccessTier) -> None:
    settings = make_settings()

    assert settings.raw_bucket_for(tier) == "oz-restricted-raw"


def test_public_access_tier_maps_to_public_bucket() -> None:
    settings = make_settings()

    assert settings.raw_bucket_for(AccessTier.PUBLIC) == "oz-public-raw"


@pytest.mark.parametrize(
    "database_url",
    ["sqlite:///oz.db", "duckdb:///oz.duckdb", "mysql://localhost/oz", ""],
)
def test_settings_reject_non_postgresql_systems_of_record(database_url: str) -> None:
    with pytest.raises(ValidationError):
        make_settings({"database_url": database_url})


@pytest.mark.parametrize(
    "endpoint",
    [
        "127.0.0.1:8333",
        "ftp://127.0.0.1:8333",
        "http://user:password@127.0.0.1:8333",
        "http://127.0.0.1:8333/?token=secret",
        "http://127.0.0.1:8333/#fragment",
    ],
)
def test_settings_reject_invalid_or_secret_bearing_s3_endpoints(endpoint: str) -> None:
    with pytest.raises(ValidationError):
        make_settings({"s3_endpoint_url": endpoint})


def test_settings_strip_trailing_slash_from_s3_endpoint() -> None:
    settings = make_settings({"s3_endpoint_url": "https://storage.example.test/"})

    assert settings.s3_endpoint_url == "https://storage.example.test"


@pytest.mark.parametrize("bucket", ["UPPERCASE", "ab", "-starts-with-dash", "has_space"])
def test_settings_reject_nonportable_bucket_names(bucket: str) -> None:
    with pytest.raises(ValidationError):
        make_settings({"s3_bucket_exports": bucket})


def test_settings_require_distinct_bucket_names() -> None:
    with pytest.raises(ValidationError, match="distinct"):
        make_settings({"s3_bucket_exports": "oz-derived"})


@pytest.mark.parametrize("maximum", [0, -1, 5_000_000_001])
def test_settings_validate_download_size_limit(maximum: int) -> None:
    with pytest.raises(ValidationError):
        make_settings({"oz_max_download_bytes": maximum})


@pytest.mark.parametrize("timeout", [0, -0.1, 600.1])
def test_settings_validate_http_timeout(timeout: float) -> None:
    with pytest.raises(ValidationError):
        make_settings({"oz_http_timeout_seconds": timeout})


def test_private_http_network_escape_hatch_defaults_off_and_requires_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OZ_HTTP_ALLOW_PRIVATE_NETWORKS_FOR_TESTS", raising=False)
    monkeypatch.delenv("oz_http_allow_private_networks_for_tests", raising=False)
    assert make_settings().oz_http_allow_private_networks_for_tests is False
    assert (
        make_settings(
            {"oz_http_allow_private_networks_for_tests": True}
        ).oz_http_allow_private_networks_for_tests
        is True
    )


def test_settings_require_nonblank_user_agent_and_credentials() -> None:
    with pytest.raises(ValidationError):
        make_settings({"oz_user_agent": "   "})
    with pytest.raises(ValidationError):
        make_settings({"s3_access_key_id": "   "})


def test_credentials_are_not_exposed_by_settings_representation() -> None:
    settings = make_settings(
        {
            "database_url": "postgresql+psycopg://oz:db-password-not-for-repr@localhost/oz",
            "s3_access_key_id": "access-key-not-for-repr",
            "s3_secret_access_key": "secret-key-not-for-repr",
        }
    )

    rendered = repr(settings)
    assert "db-password-not-for-repr" not in rendered
    assert "access-key-not-for-repr" not in rendered
    assert "secret-key-not-for-repr" not in rendered


def test_database_and_s3_credentials_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DATABASE_URL",
        "database_url",
        "S3_ACCESS_KEY_ID",
        "s3_access_key_id",
        "S3_SECRET_ACCESS_KEY",
        "s3_secret_access_key",
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)

    missing = {error["loc"] for error in caught.value.errors() if error["type"] == "missing"}
    assert missing == {
        ("database_url",),
        ("s3_access_key_id",),
        ("s3_secret_access_key",),
    }
