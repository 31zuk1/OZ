"""Unit tests for content-addressed blob identity."""

import pytest

from oz.storage.base import content_addressed_key, validate_sha256


def test_validate_sha256_returns_canonical_lowercase_digest() -> None:
    digest = "A1" * 32

    assert validate_sha256(digest) == digest.lower()


@pytest.mark.parametrize(
    "digest",
    [
        "",
        "0" * 63,
        "0" * 65,
        "g" * 64,
        "0" * 63 + "-",
        " " + "0" * 64,
        "0" * 64 + "\n",
    ],
)
def test_validate_sha256_rejects_noncanonical_input(digest: str) -> None:
    with pytest.raises(ValueError, match="exactly 64 hexadecimal"):
        validate_sha256(digest)


def test_content_addressed_key_uses_digest_fanout() -> None:
    digest = "4A91" + "Bc" * 30

    assert content_addressed_key(digest) == f"sha256/4a/91/{digest.lower()}"
