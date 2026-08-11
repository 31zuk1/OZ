"""Unit tests for environment-independent source locator handling."""

from uuid import UUID

import pytest

from oz.ingest.locators import normalize_url, opaque_file_locator, validate_nonlocal_source_uri


def test_normalize_url_only_changes_safe_components() -> None:
    original = "HTTP://Example.COM:80/A%2fb//c?z=2&a=1&a=&token=A%2FB#section"

    assert normalize_url(original) == "http://example.com/A%2fb//c?z=2&a=1&a=&token=A%2FB"


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("https://EXAMPLE.test:443/path", "https://example.test/path"),
        ("http://EXAMPLE.test:8080/path", "http://example.test:8080/path"),
        ("https://[2001:DB8::1]:443/a", "https://[2001:db8::1]/a"),
        ("https://[2001:DB8::1]:8443/a", "https://[2001:db8::1]:8443/a"),
        ("https://example.test", "https://example.test"),
    ],
)
def test_normalize_url_handles_hosts_and_default_ports(original: str, expected: str) -> None:
    assert normalize_url(original) == expected


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "example.test/path",
        "ftp://example.test/file",
        "https:///missing-host",
        "https://user@example.test/private",
        "https://user:password@example.test/private",
        "https://example.test:not-a-port/path",
        "https://example.test:70000/path",
    ],
)
def test_normalize_url_rejects_invalid_or_credential_bearing_urls(uri: str) -> None:
    with pytest.raises(ValueError, match=r"URL|credential"):
        normalize_url(uri)


def test_opaque_file_locator_contains_only_run_identity() -> None:
    run_id = UUID("7dc701ba-f771-4d37-8c31-4486bd72e39d")

    locator = opaque_file_locator(run_id)

    assert locator == "urn:oz:local-file-observation:7dc701ba-f771-4d37-8c31-4486bd72e39d"
    assert "/" not in locator
    assert "\\" not in locator


@pytest.mark.parametrize(
    "uri",
    [
        "/mnt/archive/source.pdf",
        "C:/archive/source.pdf",
        "C:\\archive\\source.pdf",
        "\\\\server\\share\\source.pdf",
        "file:///mnt/archive/source.pdf",
        "file://localhost/mnt/archive/source.pdf",
        "file:C:/archive/source.pdf",
        "file:C:\\archive\\source.pdf",
        "file:relative/source.pdf",
    ],
)
def test_validate_nonlocal_source_uri_rejects_absolute_local_paths(uri: str) -> None:
    with pytest.raises(ValueError, match=r"absolute|persisted"):
        validate_nonlocal_source_uri(uri)


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        (" urn:example:delivery:42 ", "urn:example:delivery:42"),
        ("s3://source-bucket/delivery/42", "s3://source-bucket/delivery/42"),
        ("https://example.test/source", "https://example.test/source"),
    ],
)
def test_validate_nonlocal_source_uri_accepts_and_trims_portable_locators(
    uri: str, expected: str
) -> None:
    assert validate_nonlocal_source_uri(uri) == expected


@pytest.mark.parametrize("uri", ["relative/operator-label", "../archive/source.pdf"])
def test_validate_nonlocal_source_uri_rejects_relative_paths(uri: str) -> None:
    with pytest.raises(ValueError, match="scheme"):
        validate_nonlocal_source_uri(uri)


@pytest.mark.parametrize("uri", ["", "   ", "urn:example:bad\x00value"])
def test_validate_nonlocal_source_uri_rejects_empty_or_nul(uri: str) -> None:
    with pytest.raises(ValueError, match=r"empty|NUL"):
        validate_nonlocal_source_uri(uri)


def test_validate_nonlocal_source_uri_rejects_embedded_credentials() -> None:
    with pytest.raises(ValueError, match="credential"):
        validate_nonlocal_source_uri("s3://access-key:secret@bucket.example/source")


def test_validate_nonlocal_source_uri_rejects_credential_query() -> None:
    with pytest.raises(ValueError, match="credential"):
        validate_nonlocal_source_uri("https://example.test/source?token=must-not-persist")
