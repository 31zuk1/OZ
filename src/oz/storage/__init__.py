"""S3-compatible immutable object storage boundary."""

from oz.storage.base import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobVerification,
    ObjectHead,
    PutResult,
    content_addressed_key,
)
from oz.storage.s3 import S3BlobStorage

__all__ = [
    "BlobIntegrityError",
    "BlobNotFoundError",
    "BlobVerification",
    "ObjectHead",
    "PutResult",
    "S3BlobStorage",
    "content_addressed_key",
]
