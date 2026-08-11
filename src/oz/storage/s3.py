"""Immutable S3-compatible implementation of the blob storage boundary."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, cast

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError

from oz.config import S3AdminSettings, Settings
from oz.storage.base import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobVerification,
    ObjectHead,
    PutResult,
    content_addressed_key,
    validate_sha256,
)

_STREAM_CHUNK_BYTES = 1024 * 1024


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


class S3BlobStorage:
    """Store raw bytes with create-only semantics through the standard S3 API."""

    def __init__(self, settings: Settings, client: BaseClient | None = None) -> None:
        self._settings = settings
        self._client = client or _build_s3_client(
            settings,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=settings.s3_secret_access_key.get_secret_value(),
        )

    @classmethod
    def for_admin(
        cls,
        settings: Settings,
        admin_settings: S3AdminSettings,
    ) -> S3BlobStorage:
        """Construct the bucket-administration client used only by storage init."""

        return cls(
            settings,
            client=_build_s3_client(
                settings,
                access_key_id=admin_settings.s3_admin_access_key_id,
                secret_access_key=admin_settings.s3_admin_secret_access_key.get_secret_value(),
            ),
        )

    def initialize_buckets(self, buckets: tuple[str, ...]) -> tuple[str, ...]:
        created: list[str] = []
        for bucket in buckets:
            if self.bucket_exists(bucket):
                continue
            request: dict[str, Any] = {"Bucket": bucket}
            if self._settings.s3_region != "us-east-1":
                request["CreateBucketConfiguration"] = {
                    "LocationConstraint": self._settings.s3_region
                }
            try:
                self._client.create_bucket(**request)
                created.append(bucket)
            except ClientError as exc:
                if _error_code(exc) not in {"BucketAlreadyExists", "BucketAlreadyOwnedByYou"}:
                    raise
        return tuple(created)

    def bucket_exists(self, bucket: str) -> bool:
        try:
            self._client.head_bucket(Bucket=bucket)
        except ClientError as exc:
            if _error_code(exc) in {"404", "NoSuchBucket", "NotFound"}:
                return False
            raise
        return True

    def iter_blob_keys(self, bucket: str) -> Iterator[str]:
        """List content-addressed keys for consistency diagnostics."""

        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix="sha256/"):
            for item in page.get("Contents", []):
                key = item.get("Key")
                if isinstance(key, str):
                    yield key

    def head_blob(self, bucket: str, object_key: str) -> ObjectHead | None:
        try:
            response = self._client.head_object(Bucket=bucket, Key=object_key)
        except ClientError as exc:
            if _error_code(exc) in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise
        return ObjectHead(
            bucket=bucket,
            object_key=object_key,
            size_bytes=int(response["ContentLength"]),
            etag=_clean_etag(response.get("ETag")),
            metadata={str(k).lower(): str(v) for k, v in response.get("Metadata", {}).items()},
            media_type=response.get("ContentType"),
        )

    def put_blob(
        self,
        *,
        bucket: str,
        source_path: Path,
        sha256: str,
        size_bytes: int,
        media_type: str,
    ) -> PutResult:
        digest = validate_sha256(sha256)
        object_key = content_addressed_key(digest)
        existing = self.head_blob(bucket, object_key)
        if existing is not None:
            self._validate_existing(existing, digest, size_bytes)
            return PutResult(head=existing, uploaded=False)

        try:
            with source_path.open("rb") as source:
                self._client.put_object(
                    Bucket=bucket,
                    Key=object_key,
                    Body=source,
                    ContentLength=size_bytes,
                    ContentType=media_type,
                    Metadata={"sha256": digest, "size-bytes": str(size_bytes)},
                    IfNoneMatch="*",
                )
            uploaded = True
        except ClientError as exc:
            if _error_code(exc) not in {
                "409",
                "412",
                "ConditionalRequestConflict",
                "PreconditionFailed",
            }:
                raise
            uploaded = False

        head = self.head_blob(bucket, object_key)
        if head is None:
            raise BlobNotFoundError(
                f"object absent after conditional upload: {bucket}/{object_key}"
            )
        self._validate_existing(head, digest, size_bytes)
        return PutResult(head=head, uploaded=uploaded)

    @contextmanager
    def get_blob(self, bucket: str, object_key: str) -> Iterator[BinaryIO]:
        try:
            response = self._client.get_object(Bucket=bucket, Key=object_key)
        except ClientError as exc:
            if _error_code(exc) in {"404", "NoSuchKey", "NotFound"}:
                raise BlobNotFoundError(f"object not found: {bucket}/{object_key}") from exc
            raise
        body = cast(BinaryIO, response["Body"])
        try:
            yield body
        finally:
            body.close()

    def verify_blob(
        self,
        *,
        bucket: str,
        object_key: str,
        expected_sha256: str,
        expected_size: int,
    ) -> BlobVerification:
        expected_digest = validate_sha256(expected_sha256)
        digest = hashlib.sha256()
        size_bytes = 0
        with self.get_blob(bucket, object_key) as body:
            while chunk := body.read(_STREAM_CHUNK_BYTES):
                digest.update(chunk)
                size_bytes += len(chunk)
        actual_digest = digest.hexdigest()
        return BlobVerification(
            sha256=actual_digest,
            size_bytes=size_bytes,
            matches=actual_digest == expected_digest and size_bytes == expected_size,
        )

    def _validate_existing(self, head: ObjectHead, sha256: str, size_bytes: int) -> None:
        if head.size_bytes != size_bytes:
            raise BlobIntegrityError(
                f"existing object size {head.size_bytes} does not match expected {size_bytes}"
            )
        metadata_sha = head.metadata.get("sha256")
        if metadata_sha is not None and metadata_sha != sha256:
            raise BlobIntegrityError("existing object's sha256 metadata conflicts with its key")
        verification = self.verify_blob(
            bucket=head.bucket,
            object_key=head.object_key,
            expected_sha256=sha256,
            expected_size=size_bytes,
        )
        if not verification.matches:
            raise BlobIntegrityError(
                "existing object bytes do not match their content-addressed key"
            )


def _clean_etag(value: object) -> str | None:
    if value is None:
        return None
    return str(value).strip('"')


def _build_s3_client(
    settings: Settings,
    *,
    access_key_id: str,
    secret_access_key: str,
) -> BaseClient:
    return cast(
        BaseClient,
        boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if settings.s3_force_path_style else "auto"},
                retries={"max_attempts": 4, "mode": "standard"},
                connect_timeout=min(settings.oz_http_timeout_seconds, 60),
                read_timeout=settings.oz_http_timeout_seconds,
            ),
        ),
    )
