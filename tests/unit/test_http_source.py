"""Unit tests for bounded single-URL acquisition with no external network."""

import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from oz.ingest.http_source import (
    HttpAcquisitionError,
    UnsafeHttpTargetError,
    acquire_url,
    resolve_host_addresses,
    validate_http_url,
    validate_network_target,
)
from oz.ingest.locators import redact_url_evidence

_PUBLIC_V4 = "93.184.216.34"
_PUBLIC_V6 = "2606:4700:4700::1111"


class RecordingResolver:
    def __init__(self, answers: dict[str, tuple[str, ...]]) -> None:
        self._answers = answers
        self.calls: list[tuple[str, int]] = []

    def __call__(self, hostname: str, port: int) -> tuple[str, ...]:
        self.calls.append((hostname, port))
        return self._answers[hostname]


class PeerStream:
    def __init__(self, peer_address: str) -> None:
        self._peer_address = peer_address

    def get_extra_info(self, name: str) -> tuple[str, int] | None:
        return (self._peer_address, 443) if name == "server_addr" else None


class ChunkStream(httpx.SyncByteStream):
    """Response body stream that deliberately has no Content-Length header."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks


def test_acquire_url_records_redirect_and_redacts_sensitive_headers(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    resolver = RecordingResolver({"unit.test": (_PUBLIC_V4, _PUBLIC_V6)})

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
            resolver=resolver,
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
    assert resolver.calls == [("unit.test", 443), ("unit.test", 443)]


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
            resolver=lambda _hostname, _port: (_PUBLIC_V4,),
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
            resolver=lambda _hostname, _port: (_PUBLIC_V4,),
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
            resolver=lambda _hostname, _port: (_PUBLIC_V4,),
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
            resolver=lambda _hostname, _port: (_PUBLIC_V4,),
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


def test_resolve_host_addresses_collects_all_unique_a_and_aaaa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int, int, int, int]] = []

    def fake_getaddrinfo(
        hostname: str,
        port: int,
        *,
        family: int,
        type: int,
        proto: int,
    ) -> list[tuple[int, int, int, str, tuple[Any, ...]]]:
        calls.append((hostname, port, family, type, proto))
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (_PUBLIC_V4, port)),
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (_PUBLIC_V6, port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (_PUBLIC_V4, port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    assert resolve_host_addresses("unit.test", 8443) == (_PUBLIC_V4, _PUBLIC_V6)
    assert calls == [("unit.test", 8443, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "224.0.0.1",
        "0.0.0.0",
        "240.0.0.1",
        "100.64.0.1",
        "::1",
        "fc00::1",
        "fe80::1%lo0",
        "ff02::1",
        "::",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_validate_network_target_rejects_every_non_global_address(address: str) -> None:
    with pytest.raises(UnsafeHttpTargetError, match="prohibited address"):
        validate_network_target(
            "https://blocked.test/source",
            resolver=lambda _hostname, _port: (address,),
        )


def test_validate_network_target_rejects_mixed_public_and_private_dns_answers() -> None:
    with pytest.raises(UnsafeHttpTargetError, match="prohibited address"):
        validate_network_target(
            "https://mixed.test/source",
            resolver=lambda _hostname, _port: (_PUBLIC_V4, "127.0.0.1", _PUBLIC_V6),
        )


def test_validate_network_target_canonicalizes_global_ipv4_mapped_ipv6() -> None:
    assert validate_network_target(
        "https://mapped.test/source",
        resolver=lambda _hostname, _port: ("::ffff:93.184.216.34",),
    ) == frozenset({_PUBLIC_V4})


@pytest.mark.parametrize(
    "answers",
    [(), ("not-an-ip-address",)],
)
def test_validate_network_target_rejects_empty_or_invalid_dns_answers(
    answers: tuple[str, ...],
) -> None:
    with pytest.raises(UnsafeHttpTargetError):
        validate_network_target(
            "https://bad-dns.test/source",
            resolver=lambda _hostname, _port: answers,
        )


def test_initial_private_target_is_rejected_before_mock_transport_request(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"must not be fetched")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(UnsafeHttpTargetError, match="prohibited address"),
    ):
        acquire_url(
            url="http://metadata.test/latest",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
            resolver=lambda _hostname, _port: ("169.254.169.254",),
        )

    assert requests == []


def test_redirect_to_private_target_is_rejected_before_second_request(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    resolver = RecordingResolver(
        {
            "public.test": (_PUBLIC_V4,),
            "169.254.169.254": ("169.254.169.254",),
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host != "public.test":
            raise AssertionError("private redirect target must not be requested")
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(HttpAcquisitionError, match="redirect target") as caught,
    ):
        acquire_url(
            url="https://public.test/start",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
            resolver=resolver,
        )

    assert len(requests) == 1
    assert resolver.calls == [("public.test", 443), ("169.254.169.254", 80)]
    assert caught.value.metadata.http_status == 302
    assert caught.value.metadata.redirect_chain[0]["location"] == ("http://169.254.169.254/latest")


@pytest.mark.parametrize(
    "location",
    [
        "file:///etc/passwd",
        "ftp://public.test/file",
        "https://user:password@public.test/file",
    ],
)
def test_redirect_with_unsafe_url_syntax_is_rejected_before_second_request(
    tmp_path: Path, location: str
) -> None:
    requests: list[httpx.Request] = []
    resolver = RecordingResolver({"public.test": (_PUBLIC_V4,)})

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": location})

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(HttpAcquisitionError, match="redirect target"),
    ):
        acquire_url(
            url="https://public.test/start",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
            resolver=resolver,
        )

    assert len(requests) == 1
    assert resolver.calls == [("public.test", 443)]


@pytest.mark.parametrize("peer", ["127.0.0.1", "93.184.216.35"])
def test_connected_peer_must_be_public_and_in_preflight_dns_set(tmp_path: Path, peer: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=b"must not be staged",
            extensions={"network_stream": PeerStream(peer)},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(HttpAcquisitionError, match="connected peer"),
    ):
        acquire_url(
            url="https://public.test/source",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
            resolver=lambda _hostname, _port: (_PUBLIC_V4,),
        )

    assert len(requests) == 1
    assert not (tmp_path / "scratch").exists()


def test_private_network_escape_hatch_is_explicit_and_supports_local_fixture(
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=b"local fixture",
            extensions={"network_stream": PeerStream("127.0.0.1")},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = acquire_url(
            url="http://127.0.0.1:8765/source",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
            resolver=lambda _hostname, _port: ("127.0.0.1",),
            allow_private_networks_for_tests=True,
        )
    try:
        assert result.staged.path.read_bytes() == b"local fixture"
    finally:
        result.staged.cleanup()
    assert len(requests) == 1


def test_manual_redirect_limit_applies_even_when_injected_client_follows_redirects(
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        hop = int(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(302, headers={"Location": f"/hop/{hop + 1}"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client,
        pytest.raises(HttpAcquisitionError, match="redirect limit") as caught,
    ):
        acquire_url(
            url="https://public.test/hop/0",
            scratch_root=tmp_path / "scratch",
            max_bytes=100,
            timeout_seconds=5,
            user_agent="OZ-Unit-Test/1",
            client=client,
            resolver=lambda _hostname, _port: (_PUBLIC_V4,),
        )

    assert len(requests) == 11
    assert len(caught.value.metadata.redirect_chain) == 11
