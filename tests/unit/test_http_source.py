"""Unit tests for bounded single-URL acquisition with no external network."""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from oz.ingest.http_source import (
    HttpAcquisitionError,
    acquire_url,
    validate_http_url,
)
from oz.ingest.locators import redact_url_evidence


class ChunkStream(httpx.SyncByteStream):
    """Response body stream that deliberately has no Content-Length header."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks


def test_acquire_url_records_redirect_and_redacts_sensitive_headers(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/start":
            return httpx.Response(
                302,
                headers={
                    "Location": "/final?b=2&X-Amz-Signature=redirect-secret&a=1",
                    "Set-Cookie": "redirect-secret=1",
                },
            )
        if request.url.path == "/final":
            return httpx.Response(
                200,
                headers=[
                    ("Content-Type", "text/plain; charset=utf-8"),
                    ("X-Trace", "safe-value"),
                    ("Set-Cookie", "session=secret"),
                    ("Proxy-Authenticate", "Basic secret"),
                    ("Authorization", "Bearer response-secret"),
                    ("Authentication-Info", "nextnonce=response-secret"),
                    ("Location", "https://download.test/file?token=response-secret&kept=1"),
                ],
                content=b"downloaded bytes",
            )
        raise AssertionError(f"unexpected request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = acquire_url(
            url="https://unit.test/start",
            scratch_root=tmp_path / "scratch",
            max_bytes=1_000,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
        )
        try:
            assert result.staged.path.read_bytes() == b"downloaded bytes"
            assert result.staged.media_type == "text/plain"
            assert result.metadata.http_status == 200
            assert result.metadata.final_url == (
                "https://unit.test/final?b=2&X-Amz-Signature=REDACTED&a=1"
            )
            assert result.metadata.redirect_chain == [
                {
                    "url": "https://unit.test/start",
                    "status": 302,
                    "location": "/final?b=2&X-Amz-Signature=REDACTED&a=1",
                }
            ]
            assert result.metadata.response_headers["x-trace"] == "safe-value"
            assert "set-cookie" not in result.metadata.response_headers
            assert "proxy-authenticate" not in result.metadata.response_headers
            assert "authorization" not in result.metadata.response_headers
            assert "authentication-info" not in result.metadata.response_headers
            assert result.metadata.response_headers["location"] == (
                "https://download.test/file?token=REDACTED&kept=1"
            )
        finally:
            result.staged.cleanup()

    assert [request.url.host for request in requests] == ["unit.test", "unit.test"]
    assert all(request.headers["user-agent"] == "OZ-Unit-Test/1" for request in requests)


def test_acquire_url_records_failed_http_status_without_staging(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "unit.test"
        return httpx.Response(
            503,
            headers={"Retry-After": "60", "Set-Cookie": "do-not-record=1"},
            content=b"error body",
        )

    scratch = tmp_path / "scratch"
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(HttpAcquisitionError, match="503") as caught,
    ):
        acquire_url(
            url="https://unit.test/unavailable",
            scratch_root=scratch,
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
        )

    assert caught.value.metadata.http_status == 503
    assert caught.value.metadata.response_headers["retry-after"] == "60"
    assert "set-cookie" not in caught.value.metadata.response_headers
    assert not scratch.exists()


def test_acquire_url_rejects_declared_oversize_without_staging(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "unit.test"
        return httpx.Response(200, headers={"Content-Length": "101"}, content=b"")

    scratch = tmp_path / "scratch"
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(HttpAcquisitionError, match="Content-Length 101"),
    ):
        acquire_url(
            url="https://unit.test/oversize",
            scratch_root=scratch,
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
        )

    assert not scratch.exists()


def test_acquire_url_enforces_streamed_size_and_cleans_partial_file(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "unit.test"
        return httpx.Response(200, stream=ChunkStream([b"1234", b"5"]))

    scratch = tmp_path / "scratch"
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(HttpAcquisitionError, match="configured maximum 4"),
    ):
        acquire_url(
            url="https://unit.test/streamed-oversize",
            scratch_root=scratch,
            max_bytes=4,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
        )

    assert list(scratch.iterdir()) == []


def test_acquire_url_magic_bytes_override_response_content_type(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "unit.test"
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            content=b"%PDF-1.7\nlocal fixture",
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = acquire_url(
            url="https://unit.test/document.html",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
        )
    try:
        assert result.staged.media_type == "application/pdf"
    finally:
        result.staged.cleanup()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "unit.test/path",
        "ftp://unit.test/path",
        "https:///missing-host",
        "https://user@unit.test/path",
        "https://user:password@unit.test/path",
        "https://unit.test/path?X-Amz-Signature=must-not-persist",
        "https://unit.test/path?access_token=must-not-persist",
    ],
)
def test_validate_http_url_rejects_invalid_or_credential_bearing_urls(url: str) -> None:
    with pytest.raises(ValueError, match=r"URL|credential"):
        validate_http_url(url)


def test_redirect_evidence_redacts_userinfo_and_signed_query_without_reordering() -> None:
    assert (
        redact_url_evidence(
            "https://user:password@[2001:db8::1]:8443/file?kept=1&sig=secret&after=2"
        )
        == "https://REDACTED@[2001:db8::1]:8443/file?kept=1&sig=REDACTED&after=2"
    )
