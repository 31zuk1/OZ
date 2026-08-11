"""Conservative source-locator handling with no persisted local absolute paths."""

from __future__ import annotations

import re
from pathlib import PureWindowsPath
from typing import overload
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from uuid import UUID

_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_SENSITIVE_QUERY_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "password",
    "secret",
    "sig",
    "signature",
    "token",
    "x-amz-credential",
    "x-amz-security-token",
    "x-amz-signature",
    "x-goog-credential",
    "x-goog-security-token",
    "x-goog-signature",
}
_REDACTED_QUERY_VALUE = "REDACTED"


def normalize_url(uri: str) -> str:
    """Normalize only syntax known not to change URL resource semantics.

    Query bytes and order are deliberately preserved. The original string is stored separately.
    """

    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("URL locator must be an absolute HTTP(S) URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("credential-bearing URL locators are not accepted")

    hostname = parts.hostname.lower()
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL locator has an invalid port") from exc
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = hostname if port is None or default_port else f"{hostname}:{port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


def opaque_file_locator(run_id: UUID) -> str:
    """Create a non-path identifier for a local file observation."""

    return f"urn:oz:local-file-observation:{run_id}"


def validate_nonlocal_source_uri(uri: str) -> str:
    """Accept an operator locator while rejecting local absolute path spellings."""

    value = uri.strip()
    if not value:
        raise ValueError("source URI must not be empty")
    if "\x00" in value:
        raise ValueError("source URI must not contain NUL")
    if (
        value.startswith("/")
        or _WINDOWS_ABSOLUTE.match(value)
        or PureWindowsPath(value).is_absolute()
    ):
        raise ValueError("local absolute paths must not be persisted as source URIs")
    parts = urlsplit(value)
    if not parts.scheme:
        raise ValueError("source URI must have an explicit, environment-independent scheme")
    if parts.username is not None or parts.password is not None:
        raise ValueError("credential-bearing source URIs must not be persisted")
    if url_query_contains_credentials(parts.query):
        raise ValueError("credential-bearing source URI query parameters must not be persisted")
    if parts.scheme.lower() == "file":
        raise ValueError("file URI locators are local and must not be persisted")
    return value


def url_query_contains_credentials(query: str) -> bool:
    """Recognize common credential-bearing query names without changing normal queries."""

    return any(
        unquote_plus(part.partition("=")[0]).lower() in _SENSITIVE_QUERY_KEYS
        for part in query.split("&")
        if part
    )


@overload
def redact_url_evidence(value: str) -> str: ...


@overload
def redact_url_evidence(value: None) -> None: ...


def redact_url_evidence(value: str | None) -> str | None:
    """Redact recognized query credentials and URL userinfo in observed redirects."""

    if value is None:
        return None
    parts = urlsplit(value)
    has_userinfo = parts.username is not None or parts.password is not None
    has_sensitive_query = url_query_contains_credentials(parts.query)
    if not has_userinfo and not has_sensitive_query:
        return value
    netloc = parts.netloc
    if has_userinfo:
        hostname = parts.hostname or ""
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        try:
            port = parts.port
        except ValueError:
            port = None
        authority = hostname if port is None else f"{hostname}:{port}"
        netloc = f"{_REDACTED_QUERY_VALUE}@{authority}"
    redacted_parts: list[str] = []
    for item in parts.query.split("&"):
        key, separator, _parameter_value = item.partition("=")
        if unquote_plus(key).lower() in _SENSITIVE_QUERY_KEYS:
            redacted_parts.append(f"{key}={_REDACTED_QUERY_VALUE}")
        else:
            redacted_parts.append(item if separator else key)
    return urlunsplit((parts.scheme, netloc, parts.path, "&".join(redacted_parts), parts.fragment))
