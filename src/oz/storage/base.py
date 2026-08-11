"""Portable interface and invariants for immutable blob storage."""

from __future__ import annotations

import re
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class StorageError(RuntimeError):
    """Base class for storage boundary failures."""


class BlobNotFoundError(StorageError):
    """The database-referenced object is absent from object storage."""


class BlobIntegrityError(StorageError):
    """Stored bytes or metadata disagree with their content address."""


def validate_sha256(sha256: str) -> str:
    """Validate and return a canonical lowercase SHA-256 hex digest."""

    value = sha256.lower()
    if not _SHA256_PATTERN.fullmatch(value):
        raise ValueError("SHA-256 must be exactly 64 hexadecimal characters")
    return value


def content_addressed_key(sha256: str) -> str:
    """Derive the only permitted raw-object key from its byte digest."""

    digest = validate_sha256(sha256)
    return f"sha256/{digest[:2]}/{digest[2:4]}/{digest}"


@dataclass(frozen=True, slots=True)
class ObjectHead:
    bucket: str
    object_key: str
    size_bytes: int
    etag: str | None
    metadata: dict[str, str]
    media_type: str | None


@dataclass(frozen=True, slots=True)
class PutResult:
    head: ObjectHead
    uploaded: bool


@dataclass(frozen=True, slots=True)
class BlobVerification:
    sha256: str
    size_bytes: int
    matches: bool


class BlobStorage(Protocol):
    """The complete Phase 0 storage surface; intentionally has no delete method."""

    def initialize_buckets(self, buckets: tuple[str, ...]) -> tuple[str, ...]: ...

    def bucket_exists(self, bucket: str) -> bool: ...

    def head_blob(self, bucket: str, object_key: str) -> ObjectHead | None: ...

    def put_blob(
        self,
        *,
        bucket: str,
        source_path: Path,
        sha256: str,
        size_bytes: int,
        media_type: str,
    ) -> PutResult: ...

    def get_blob(self, bucket: str, object_key: str) -> AbstractContextManager[BinaryIO]: ...

    def verify_blob(
        self,
        *,
        bucket: str,
        object_key: str,
        expected_sha256: str,
        expected_size: int,
    ) -> BlobVerification: ...
