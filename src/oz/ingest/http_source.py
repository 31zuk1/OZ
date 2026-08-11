"""Bounded single-URL HTTP acquisition; intentionally not a crawler."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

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
    if url_query_contains_credentials(parts.query):
        raise ValueError("credential-bearing URL query parameters are not accepted")
    return url


def acquire_url(
    *,
    url: str,
    scratch_root: Any,
    max_bytes: int,
    timeout_seconds: float,
    user_agent: str,
    media_type_override: str | None = None,
    client: httpx.Client | None = None,
) -> HttpAcquisition:
    """Fetch exactly one URL (plus HTTP redirects) into scratch via streaming."""

    target = validate_http_url(url)
    owns_client = client is None
    active_client = client or httpx.Client(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=True,
        max_redirects=10,
        headers={"User-Agent": user_agent, "Accept": "*/*"},
    )
    try:
        with active_client.stream(
            "GET", target, headers={"User-Agent": user_agent, "Accept": "*/*"}
        ) as response:
            metadata = _metadata_from_response(response)
            if not 200 <= response.status_code < 300:
                raise HttpAcquisitionError(
                    f"HTTP response status {response.status_code} is not successful", metadata
                )
            declared_length = response.headers.get("content-length")
            if declared_length is not None:
                try:
                    content_length = int(declared_length)
                except ValueError:
                    content_length = -1
                if content_length > max_bytes:
                    raise HttpAcquisitionError(
                        f"Content-Length {content_length} exceeds configured maximum {max_bytes}",
                        metadata,
                    )
            try:
                staged = stage_chunks(
                    chunks=response.iter_bytes(chunk_size=1024 * 1024),
                    scratch_root=scratch_root,
                    max_bytes=max_bytes,
                    declared_media_type=media_type_override or response.headers.get("content-type"),
                    filename=_filename_from_url(str(response.url)),
                )
            except SourceTooLargeError as exc:
                raise HttpAcquisitionError(str(exc), metadata) from exc
            return HttpAcquisition(staged=staged, metadata=metadata)
    finally:
        if owns_client:
            active_client.close()


def _metadata_from_response(response: httpx.Response) -> HttpMetadata:
    return HttpMetadata(
        http_status=response.status_code,
        response_headers=_safe_response_headers(response),
        redirect_chain=[
            {
                "url": redact_url_evidence(str(item.url)),
                "status": item.status_code,
                "location": redact_url_evidence(item.headers.get("location")),
            }
            for item in response.history
        ],
        final_url=redact_url_evidence(str(response.url)),
    )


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
