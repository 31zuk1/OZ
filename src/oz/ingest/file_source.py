"""Stream local or supplied byte chunks into an automatically cleaned scratch file."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

_COPY_CHUNK_BYTES = 1024 * 1024


class SourceTooLargeError(ValueError):
    """A source exceeds the deployment's configured byte ceiling."""


@dataclass(frozen=True, slots=True)
class StagedBlob:
    """A complete source staged on local scratch with measured identity."""

    path: Path
    sha256: str
    size_bytes: int
    media_type: str

    def cleanup(self) -> None:
        """Best-effort removal of scratch bytes; safe to call repeatedly."""

        self.path.unlink(missing_ok=True)


def iter_file(path: Path, chunk_size: int = _COPY_CHUNK_BYTES) -> Iterable[bytes]:
    """Yield a regular file in bounded chunks."""

    with path.open("rb") as source:
        while chunk := source.read(chunk_size):
            yield chunk


def stage_local_file(
    *,
    source_path: Path,
    scratch_root: Path,
    max_bytes: int,
    declared_media_type: str | None = None,
) -> StagedBlob:
    """Hash and copy one regular local file without retaining it in memory."""

    if not source_path.is_file():
        raise ValueError("source must be an existing regular file")
    measured_size = source_path.stat().st_size
    if measured_size > max_bytes:
        raise SourceTooLargeError(
            f"source size {measured_size} exceeds configured maximum {max_bytes} bytes"
        )
    return stage_chunks(
        chunks=iter_file(source_path),
        scratch_root=scratch_root,
        max_bytes=max_bytes,
        declared_media_type=declared_media_type,
        filename=source_path.name,
    )


def stage_chunks(
    *,
    chunks: Iterable[bytes],
    scratch_root: Path,
    max_bytes: int,
    declared_media_type: str | None,
    filename: str | None,
) -> StagedBlob:
    """Stage chunks while computing SHA-256 and enforcing a hard byte limit."""

    scratch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary_path: Path | None = None
    digest = hashlib.sha256()
    size_bytes = 0
    first_bytes = bytearray()
    try:
        with tempfile.NamedTemporaryFile(
            mode="w+b",
            prefix="oz-ingest-",
            suffix=".partial",
            dir=scratch_root,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            os.chmod(temporary_path, 0o600)
            for chunk in chunks:
                if not isinstance(chunk, bytes):
                    raise TypeError("source stream yielded a non-bytes chunk")
                if not chunk:
                    continue
                next_size = size_bytes + len(chunk)
                if next_size > max_bytes:
                    raise SourceTooLargeError(
                        f"source exceeds configured maximum {max_bytes} bytes"
                    )
                if len(first_bytes) < 4096:
                    first_bytes.extend(chunk[: 4096 - len(first_bytes)])
                temporary.write(chunk)
                digest.update(chunk)
                size_bytes = next_size
            temporary.flush()
            os.fsync(temporary.fileno())
        return StagedBlob(
            path=temporary_path,
            sha256=digest.hexdigest(),
            size_bytes=size_bytes,
            media_type=inspect_media_type(
                sample=bytes(first_bytes),
                declared_media_type=declared_media_type,
                filename=filename,
            ),
        )
    except BaseException as exc:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                exc.add_note(
                    f"scratch cleanup also failed ({type(cleanup_error).__name__}); "
                    "inspect OZ_SCRATCH_ROOT"
                )
        raise


def inspect_media_type(
    *, sample: bytes, declared_media_type: str | None, filename: str | None
) -> str:
    """Apply minimal magic-byte checks before considering declarations or suffixes."""

    sniffed = _sniff_media_type(sample)
    declared = _clean_declared_media_type(declared_media_type)
    if sniffed is not None:
        return sniffed
    if declared is not None:
        return declared
    if filename:
        guessed, _ = mimetypes.guess_type(filename, strict=False)
        if guessed:
            return guessed
    return "application/octet-stream"


def _clean_declared_media_type(value: str | None) -> str | None:
    if value is None:
        return None
    media_type = value.partition(";")[0].strip().lower()
    if "/" not in media_type or any(char.isspace() for char in media_type):
        return None
    return media_type


def _sniff_media_type(sample: bytes) -> str | None:
    if sample.startswith(b"%PDF-"):
        return "application/pdf"
    if sample.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if sample.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if sample.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if sample.startswith(b"PK\x03\x04"):
        return "application/zip"
    return None
