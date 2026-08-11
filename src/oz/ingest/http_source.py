"""Bounded single-URL HTTP acquisition; intentionally not a crawler."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from oz.ingest.file_source import SourceTooLargeError, StagedBlob, stage_chunks
from oz.ingest.locators import redact_url_evidence, url_query_contains_credentials

_SENSITIVE_RESPONSE_HEADERS = {
    "authentication-info",
    "authorization",
    "proxy-authenticate",
    "proxy-authentication-info",
    "proxy-authorization",
    "set-cookie",
    "set-cookie2",
}
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 10

type HostResolver = Callable[[str, int], Sequence[str]]


@dataclass(frozen=True, slots=True)
class HttpMetadata:
    http_status: int
    response_headers: dict[str, str]
    redirect_chain: list[dict[str, Any]]
    final_url: str


class HttpAcquisitionError(RuntimeError):
    """An HTTP acquisition failed after a response was available."""

    def __init__(self, message: str, metadata: HttpMetadata) -> None:
        super().__init__(message)
        self.metadata = metadata


class UnsafeHttpTargetError(ValueError):
    """A URL target cannot be fetched without risking access to a non-public network."""


@dataclass(frozen=True, slots=True)
class HttpAcquisition:
    staged: StagedBlob
    metadata: HttpMetadata


def validate_http_url(url: str) -> str:
    """Reject non-HTTP and credential-bearing URLs before network access."""

    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError("URL must be an absolute http:// or https:// URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("credential-bearing URLs are not accepted")
    try:
        _ = parts.port
    except ValueError as exc:
        raise ValueError("URL contains an invalid port") from exc
    if url_query_contains_credentials(parts.query):
        raise ValueError("credential-bearing URL query parameters are not accepted")
    return url


def resolve_host_addresses(hostname: str, port: int) -> tuple[str, ...]:
    """Resolve every A/AAAA address exposed by the operating-system resolver."""

    try:
        answers = socket.getaddrinfo(
            hostname,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror as exc:
        raise UnsafeHttpTargetError(f"hostname resolution failed for {hostname!r}") from exc
    addresses = tuple(
        dict.fromkeys(
            str(sockaddr[0])
            for family, _type, _proto, _canonical_name, sockaddr in answers
            if family in {socket.AF_INET, socket.AF_INET6}
        )
    )
    if not addresses:
        raise UnsafeHttpTargetError(f"hostname {hostname!r} has no A or AAAA address")
    return addresses


def validate_network_target(
    url: str,
    *,
    resolver: HostResolver | None = None,
    allow_private_networks_for_tests: bool = False,
) -> frozenset[str]:
    """Resolve and reject a target if any answer is not globally routable.

    All answers are checked rather than accepting a hostname with a mixture of
    public and private results. The returned canonical set is also used to
    compare the connected peer address when the HTTP transport exposes it.

    ``allow_private_networks_for_tests`` is intentionally an explicit unsafe
    escape hatch for generated fixtures on a loopback HTTP server. It must stay
    false for normal ingestion.
    """

    hostname, port = _request_authority(url)
    active_resolver = resolver or resolve_host_addresses
    try:
        answers = active_resolver(hostname, port)
    except UnsafeHttpTargetError:
        raise
    except (OSError, ValueError) as exc:
        raise UnsafeHttpTargetError(f"hostname resolution failed for {hostname!r}") from exc
    if not answers:
        raise UnsafeHttpTargetError(f"hostname {hostname!r} has no A or AAAA address")

    canonical: set[str] = set()
    for answer in answers:
        address = _canonical_ip_address(answer)
        if not allow_private_networks_for_tests and _is_prohibited_address(address):
            raise UnsafeHttpTargetError(
                f"hostname {hostname!r} resolves to prohibited address {address}"
            )
        canonical.add(str(address))
    return frozenset(canonical)


def acquire_url(
    *,
    url: str,
    scratch_root: Any,
    max_bytes: int,
    timeout_seconds: float,
    user_agent: str,
    media_type_override: str | None = None,
    client: httpx.Client | None = None,
    resolver: HostResolver | None = None,
    allow_private_networks_for_tests: bool = False,
) -> HttpAcquisition:
    """Fetch one URL with bounded streaming and SSRF checks on every hop.

    Redirects are deliberately followed here rather than by httpx so each next
    hostname is resolved and validated before its request. For the owned
    transport, environment proxy settings are disabled and the connected peer
    address is required to match the preflight DNS set. This narrows DNS
    rebinding, although httpx still performs its own DNS lookup between the
    preflight and connection; the peer check therefore detects rather than
    cryptographically prevents a request-side race. Replacing the URL hostname
    with an IP would break TLS SNI/certificate verification and is not done.

    An injected client is a trusted test seam (for ``MockTransport``); its mock
    responses may omit the network-stream peer extension, but DNS policy still
    runs unless the explicit test-only private-network flag is enabled.
    """

    target = validate_http_url(url)
    resolved_addresses = validate_network_target(
        target,
        resolver=resolver,
        allow_private_networks_for_tests=allow_private_networks_for_tests,
    )
    owns_client = client is None
    active_client = client or httpx.Client(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
        headers={"User-Agent": user_agent, "Accept": "*/*"},
        trust_env=False,
    )
    redirect_chain: list[dict[str, Any]] = []
    try:
        while True:
            with active_client.stream(
                "GET",
                target,
                headers={"User-Agent": user_agent, "Accept": "*/*"},
                follow_redirects=False,
            ) as response:
                metadata = _metadata_from_response(response, redirect_chain)
                try:
                    _validate_connected_peer(
                        response,
                        resolved_addresses=resolved_addresses,
                        allow_private_networks_for_tests=allow_private_networks_for_tests,
                        peer_required=owns_client,
                    )
                except UnsafeHttpTargetError as exc:
                    raise HttpAcquisitionError(
                        "connected peer failed HTTP target safety validation", metadata
                    ) from exc

                location = response.headers.get("location")
                if response.status_code in _REDIRECT_STATUS_CODES and location:
                    redirect_chain.append(
                        {
                            "url": redact_url_evidence(str(response.url)),
                            "status": response.status_code,
                            "location": redact_url_evidence(location),
                        }
                    )
                    metadata = _metadata_from_response(response, redirect_chain)
                    if len(redirect_chain) > _MAX_REDIRECTS:
                        raise HttpAcquisitionError(
                            f"HTTP redirect limit {_MAX_REDIRECTS} exceeded", metadata
                        )
                    next_target = urljoin(str(response.url), location)
                    try:
                        _validate_redirect_url(next_target)
                        next_addresses = validate_network_target(
                            next_target,
                            resolver=resolver,
                            allow_private_networks_for_tests=(allow_private_networks_for_tests),
                        )
                    except (UnsafeHttpTargetError, ValueError) as exc:
                        raise HttpAcquisitionError(
                            "redirect target failed HTTP target safety validation", metadata
                        ) from exc
                    target = next_target
                    resolved_addresses = next_addresses
                    continue

                if not 200 <= response.status_code < 300:
                    raise HttpAcquisitionError(
                        f"HTTP response status {response.status_code} is not successful",
                        metadata,
                    )
                declared_length = response.headers.get("content-length")
                if declared_length is not None:
                    try:
                        content_length = int(declared_length)
                    except ValueError:
                        content_length = -1
                    if content_length > max_bytes:
                        raise HttpAcquisitionError(
                            f"Content-Length {content_length} exceeds configured maximum "
                            f"{max_bytes}",
                            metadata,
                        )
                try:
                    staged = stage_chunks(
                        chunks=response.iter_bytes(chunk_size=1024 * 1024),
                        scratch_root=scratch_root,
                        max_bytes=max_bytes,
                        declared_media_type=(
                            media_type_override or response.headers.get("content-type")
                        ),
                        filename=_filename_from_url(str(response.url)),
                    )
                except SourceTooLargeError as exc:
                    raise HttpAcquisitionError(str(exc), metadata) from exc
                return HttpAcquisition(staged=staged, metadata=metadata)
    finally:
        if owns_client:
            active_client.close()


def _metadata_from_response(
    response: httpx.Response, redirect_chain: list[dict[str, Any]] | None = None
) -> HttpMetadata:
    return HttpMetadata(
        http_status=response.status_code,
        response_headers=_safe_response_headers(response),
        redirect_chain=list(redirect_chain or []),
        final_url=redact_url_evidence(str(response.url)),
    )


def _request_authority(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise UnsafeHttpTargetError("target must be an absolute HTTP(S) URL")
    if parts.username is not None or parts.password is not None:
        raise UnsafeHttpTargetError("credential-bearing HTTP targets are prohibited")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeHttpTargetError("HTTP target contains an invalid port") from exc
    default_port = 443 if parts.scheme.lower() == "https" else 80
    return parts.hostname, default_port if port is None else port


def _validate_redirect_url(url: str) -> None:
    """Validate redirect syntax while allowing safely redacted signed download URLs."""

    _request_authority(url)


def _canonical_ip_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    # ``getaddrinfo`` may append an IPv6 scope identifier. Scoped addresses are
    # non-global and rejected, while stripping the scope lets ipaddress classify them.
    address_text = value.partition("%")[0]
    try:
        address = ipaddress.ip_address(address_text)
    except ValueError as exc:
        raise UnsafeHttpTargetError("hostname resolver returned a non-IP address") from exc
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_prohibited_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    # ``is_global`` alone is insufficient: Python classifies multicast as
    # global, while HTTP acquisition must never target multicast destinations.
    return (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or not address.is_global
    )


def _validate_connected_peer(
    response: httpx.Response,
    *,
    resolved_addresses: frozenset[str],
    allow_private_networks_for_tests: bool,
    peer_required: bool,
) -> None:
    stream = response.extensions.get("network_stream")
    get_extra_info = getattr(stream, "get_extra_info", None)
    server_address = get_extra_info("server_addr") if callable(get_extra_info) else None
    if server_address is None:
        if peer_required:
            raise UnsafeHttpTargetError("HTTP transport did not expose its connected peer")
        return
    try:
        peer_text = str(server_address[0])
    except (IndexError, TypeError) as exc:
        raise UnsafeHttpTargetError("HTTP transport returned an invalid connected peer") from exc
    peer = _canonical_ip_address(peer_text)
    if not allow_private_networks_for_tests and _is_prohibited_address(peer):
        raise UnsafeHttpTargetError("HTTP transport connected to a prohibited address")
    if str(peer) not in resolved_addresses:
        raise UnsafeHttpTargetError("connected peer was not present in the validated DNS answers")


def _filename_from_url(url: str) -> str | None:
    name = PurePosixPath(unquote(urlsplit(url).path)).name
    return name or None


def _safe_response_headers(response: httpx.Response) -> dict[str, str]:
    safe: dict[str, str] = {}
    for key, value in response.headers.multi_items():
        normalized = key.lower()
        if normalized in _SENSITIVE_RESPONSE_HEADERS:
            continue
        safe[normalized] = redact_url_evidence(value) if normalized == "location" else value
    return safe
