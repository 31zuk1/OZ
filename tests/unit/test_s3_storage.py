"""Unit tests for immutable S3-compatible object writes using an in-memory fake."""

import hashlib
import io
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from oz.config import Settings
from oz.storage.base import BlobIntegrityError, BlobNotFoundError, content_addressed_key
from oz.storage.s3 import S3BlobStorage


def client_error(code: str, operation: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": f"test {code}"}},
        operation,
    )


class FakeS3Client:
    """Small fake implementing only the S3 calls exercised by this unit."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []

    def add_object(
        self,
        *,
        bucket: str,
        key: str,
        body: bytes,
        metadata: dict[str, str] | None = None,
        content_type: str = "application/octet-stream",
    ) -> None:
        self.objects[(bucket, key)] = {
            "body": body,
            "metadata": metadata or {},
            "content_type": content_type,
        }

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        try:
            stored = self.objects[(Bucket, Key)]
        except KeyError as exc:
            raise client_error("404", "HeadObject") from exc
        return {
            "ContentLength": len(stored["body"]),
            "ETag": '"unit-etag"',
            "Metadata": stored["metadata"],
            "ContentType": stored["content_type"],
        }

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        try:
            stored = self.objects[(Bucket, Key)]
        except KeyError as exc:
            raise client_error("NoSuchKey", "GetObject") from exc
        return {"Body": io.BytesIO(stored["body"])}

    def put_object(self, **request: Any) -> None:
        self.put_calls.append(request)
        body = request["Body"].read()
        self.add_object(
            bucket=request["Bucket"],
            key=request["Key"],
            body=body,
            metadata=request["Metadata"],
            content_type=request["ContentType"],
        )


class PutForbiddenClient(FakeS3Client):
    def put_object(self, **request: Any) -> None:
        raise AssertionError("put_object must not be called for an existing object")


class ConditionalRaceClient(FakeS3Client):
    """Simulate another writer winning between HEAD and conditional PUT."""

    def __init__(self, *, bucket: str, key: str, body: bytes, digest: str) -> None:
        super().__init__()
        self._winner = (bucket, key, body, digest)
        self._head_calls = 0

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._head_calls += 1
        if self._head_calls == 1:
            raise client_error("404", "HeadObject")
        return super().head_object(Bucket=Bucket, Key=Key)

    def put_object(self, **request: Any) -> None:
        bucket, key, body, digest = self._winner
        self.add_object(
            bucket=bucket,
            key=key,
            body=body,
            metadata={"sha256": digest, "size-bytes": str(len(body))},
        )
        raise client_error("PreconditionFailed", "PutObject")


def make_settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://oz:password@127.0.0.1:5432/oz",
        s3_endpoint_url="http://127.0.0.1:8333",
        s3_access_key_id="test-access-key",
        s3_secret_access_key="test-secret-key",
    )


def stage_source(tmp_path: Path, payload: bytes) -> tuple[Path, str]:
    source = tmp_path / "staged.bin"
    source.write_bytes(payload)
    return source, hashlib.sha256(payload).hexdigest()


def test_put_blob_skips_upload_when_matching_object_exists(tmp_path: Path) -> None:
    payload = b"already stored"
    source, digest = stage_source(tmp_path, payload)
    key = content_addressed_key(digest)
    client = PutForbiddenClient()
    client.add_object(
        bucket="oz-public-raw",
        key=key,
        body=payload,
        metadata={"sha256": digest, "size-bytes": str(len(payload))},
        content_type="text/plain",
    )
    storage = S3BlobStorage(make_settings(), client=client)  # type: ignore[arg-type]

    result = storage.put_blob(
        bucket="oz-public-raw",
        source_path=source,
        sha256=digest,
        size_bytes=len(payload),
        media_type="text/plain",
    )

    assert result.uploaded is False
    assert result.head.object_key == key
    assert result.head.etag == "unit-etag"


@pytest.mark.parametrize("inconsistency", ["size", "metadata", "bytes"])
def test_put_blob_detects_existing_object_inconsistency(tmp_path: Path, inconsistency: str) -> None:
    payload = b"expected bytes"
    source, digest = stage_source(tmp_path, payload)
    stored_body = payload
    stored_digest = digest
    if inconsistency == "size":
        stored_body = payload + b"!"
    elif inconsistency == "metadata":
        stored_digest = "0" * 64
    else:
        stored_body = b"wrong---bytes!"
        assert len(stored_body) == len(payload)

    key = content_addressed_key(digest)
    client = PutForbiddenClient()
    client.add_object(
        bucket="oz-public-raw",
        key=key,
        body=stored_body,
        metadata={"sha256": stored_digest},
    )
    storage = S3BlobStorage(make_settings(), client=client)  # type: ignore[arg-type]

    with pytest.raises(BlobIntegrityError):
        storage.put_blob(
            bucket="oz-public-raw",
            source_path=source,
            sha256=digest,
            size_bytes=len(payload),
            media_type="application/octet-stream",
        )


def test_put_blob_uploads_create_only_with_integrity_metadata(tmp_path: Path) -> None:
    payload = b"new object"
    source, digest = stage_source(tmp_path, payload)
    client = FakeS3Client()
    storage = S3BlobStorage(make_settings(), client=client)  # type: ignore[arg-type]

    result = storage.put_blob(
        bucket="oz-public-raw",
        source_path=source,
        sha256=digest,
        size_bytes=len(payload),
        media_type="application/octet-stream",
    )

    assert result.uploaded is True
    assert len(client.put_calls) == 1
    request = client.put_calls[0]
    assert request["IfNoneMatch"] == "*"
    assert request["Key"] == content_addressed_key(digest)
    assert request["ContentLength"] == len(payload)
    assert request["Metadata"] == {
        "sha256": digest,
        "size-bytes": str(len(payload)),
    }


def test_put_blob_accepts_matching_concurrent_conditional_winner(tmp_path: Path) -> None:
    payload = b"concurrent object"
    source, digest = stage_source(tmp_path, payload)
    key = content_addressed_key(digest)
    client = ConditionalRaceClient(bucket="oz-public-raw", key=key, body=payload, digest=digest)
    storage = S3BlobStorage(make_settings(), client=client)  # type: ignore[arg-type]

    result = storage.put_blob(
        bucket="oz-public-raw",
        source_path=source,
        sha256=digest,
        size_bytes=len(payload),
        media_type="application/octet-stream",
    )

    assert result.uploaded is False
    assert result.head.object_key == key


def test_verify_blob_detects_changed_bytes(tmp_path: Path) -> None:
    payload = b"expected"
    _, digest = stage_source(tmp_path, payload)
    client = FakeS3Client()
    client.add_object(
        bucket="oz-public-raw",
        key=content_addressed_key(digest),
        body=b"modified",
    )
    storage = S3BlobStorage(make_settings(), client=client)  # type: ignore[arg-type]

    result = storage.verify_blob(
        bucket="oz-public-raw",
        object_key=content_addressed_key(digest),
        expected_sha256=digest,
        expected_size=len(payload),
    )

    assert result.matches is False
    assert result.sha256 == hashlib.sha256(b"modified").hexdigest()
    assert result.size_bytes == len(b"modified")


def test_get_blob_translates_missing_s3_object() -> None:
    storage = S3BlobStorage(make_settings(), client=FakeS3Client())  # type: ignore[arg-type]

    with (
        pytest.raises(BlobNotFoundError, match="object not found"),
        storage.get_blob("oz-public-raw", "sha256/00/00/" + "0" * 64),
    ):
        pass
