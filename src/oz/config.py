"""Validated environment configuration for OZ Kernel."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BeforeValidator, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from oz.domain import AccessTier

_BUCKET_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")


def _strip_secret(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


NonBlank = Annotated[str, BeforeValidator(_strip_secret), Field(min_length=1)]


class Settings(BaseSettings):
    """All deployment-specific state; application code contains no storage locations."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    database_url: NonBlank = Field(repr=False)
    s3_endpoint_url: NonBlank = "http://127.0.0.1:8333"
    s3_region: NonBlank = "us-east-1"
    s3_access_key_id: NonBlank = Field(repr=False)
    s3_secret_access_key: SecretStr
    s3_force_path_style: bool = True
    s3_iam_provisioning_mode: Literal["external", "seaweedfs"] = "external"
    s3_application_user: NonBlank = "oz-kernel-application"
    s3_bucket_public_raw: NonBlank = "oz-public-raw"
    s3_bucket_restricted_raw: NonBlank = "oz-restricted-raw"
    s3_bucket_derived: NonBlank = "oz-derived"
    s3_bucket_exports: NonBlank = "oz-exports"
    oz_storage_backend_name: NonBlank = "local-seaweedfs"
    oz_storage_backend_type: NonBlank = "s3-compatible"
    oz_object_data_root: Path = Path(".local/object-data")
    oz_postgres_data_root: Path = Path(".local/postgres-data")
    oz_scratch_root: Path = Path(".local/scratch")
    oz_max_download_bytes: int = Field(default=2_147_483_648, ge=1, le=5_000_000_000)
    oz_http_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    oz_user_agent: NonBlank = "OZ-Kernel/0.1"
    oz_http_allow_private_networks_for_tests: bool = False
    oz_postgres_bind_host: str = "127.0.0.1"
    oz_s3_bind_host: str = "127.0.0.1"

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        if not value.startswith(("postgresql+psycopg://", "postgresql://")):
            raise ValueError("DATABASE_URL must use PostgreSQL with psycopg; SQLite is unsupported")
        return value

    @field_validator("s3_endpoint_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("S3_ENDPOINT_URL must be an absolute HTTP(S) URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("S3_ENDPOINT_URL must not contain credentials, query, or fragment")
        return value.rstrip("/")

    @field_validator("s3_secret_access_key")
    @classmethod
    def validate_s3_secret(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value().strip()
        if not secret:
            raise ValueError("S3_SECRET_ACCESS_KEY must not be empty")
        return SecretStr(secret)

    @field_validator(
        "oz_object_data_root", "oz_postgres_data_root", "oz_scratch_root", mode="before"
    )
    @classmethod
    def validate_data_root_text(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("data roots must not be empty")
        return value

    @field_validator(
        "s3_bucket_public_raw",
        "s3_bucket_restricted_raw",
        "s3_bucket_derived",
        "s3_bucket_exports",
    )
    @classmethod
    def validate_bucket_name(cls, value: str) -> str:
        if not _BUCKET_PATTERN.fullmatch(value):
            raise ValueError(f"invalid portable S3 bucket name: {value!r}")
        return value

    @model_validator(mode="after")
    def validate_bucket_separation(self) -> Settings:
        if len(set(self.required_buckets)) != len(self.required_buckets):
            raise ValueError("all configured S3 buckets must have distinct names")
        roots = {
            self.oz_object_data_root.expanduser().resolve(),
            self.oz_postgres_data_root.expanduser().resolve(),
            self.oz_scratch_root.expanduser().resolve(),
        }
        if len(roots) != 3:
            raise ValueError("object, PostgreSQL, and scratch roots must be distinct directories")
        return self

    @property
    def required_buckets(self) -> tuple[str, str, str, str]:
        return (
            self.s3_bucket_public_raw,
            self.s3_bucket_restricted_raw,
            self.s3_bucket_derived,
            self.s3_bucket_exports,
        )

    def raw_bucket_for(self, access_tier: AccessTier) -> str:
        """Map public data to public raw and all non-public data to restricted raw."""

        if access_tier is AccessTier.PUBLIC:
            return self.s3_bucket_public_raw
        return self.s3_bucket_restricted_raw

    def resolved_scratch_root(self) -> Path:
        return self.oz_scratch_root.expanduser().resolve()


class S3AdminSettings(BaseSettings):
    """Privileged S3 credentials loaded only by ``oz storage init``.

    Normal ingest, retrieval, verification, and diagnostics construct only
    :class:`Settings`, so they never require or select these credentials.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    s3_admin_access_key_id: NonBlank = Field(repr=False)
    s3_admin_secret_access_key: SecretStr

    @field_validator("s3_admin_secret_access_key")
    @classmethod
    def validate_s3_admin_secret(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value().strip()
        if not secret:
            raise ValueError("S3_ADMIN_SECRET_ACCESS_KEY must not be empty")
        return SecretStr(secret)
