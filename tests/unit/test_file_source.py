"""Unit tests for bounded streaming into scratch storage."""

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from oz.ingest.file_source import (
    SourceTooLargeError,
    inspect_media_type,
    iter_file,
    stage_chunks,
    stage_local_file,
)


def test_iter_file_reads_in_bounded_chunks(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"abcdefghij")

    assert list(iter_file(source, chunk_size=4)) == [b"abcd", b"efgh", b"ij"]


def test_stage_local_file_streams_hash_size_and_media_type(tmp_path: Path) -> None:
    payload = b"%PDF-1.7\n" + b"content" * 300_000
    source = tmp_path / "misleading.txt"
    source.write_bytes(payload)
    scratch = tmp_path / "scratch"

    staged = stage_local_file(
        source_path=source,
        scratch_root=scratch,
        max_bytes=len(payload),
        declared_media_type="text/plain; charset=utf-8",
    )
    try:
        assert staged.path.parent == scratch
        assert staged.path.read_bytes() == payload
        assert staged.sha256 == hashlib.sha256(payload).hexdigest()
        assert staged.size_bytes == len(payload)
        assert staged.media_type == "application/pdf"
    finally:
        staged.cleanup()

    assert list(scratch.iterdir()) == []


def test_stage_chunks_accepts_exact_size_limit_and_ignores_empty_chunks(tmp_path: Path) -> None:
    staged = stage_chunks(
        chunks=[b"ab", b"", b"cd"],
        scratch_root=tmp_path / "scratch",
        max_bytes=4,
        declared_media_type=None,
        filename="source.bin",
    )
    try:
        assert staged.size_bytes == 4
        assert staged.sha256 == hashlib.sha256(b"abcd").hexdigest()
        assert staged.media_type == "application/octet-stream"
    finally:
        staged.cleanup()


def test_stage_local_file_rejects_oversize_before_creating_partial_file(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"12345")
    scratch = tmp_path / "scratch"

    with pytest.raises(SourceTooLargeError, match="exceeds configured maximum"):
        stage_local_file(
            source_path=source,
            scratch_root=scratch,
            max_bytes=4,
        )

    assert not scratch.exists()


def test_stage_chunks_cleans_partial_file_when_stream_exceeds_limit(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"

    with pytest.raises(SourceTooLargeError, match="exceeds configured maximum"):
        stage_chunks(
            chunks=[b"1234", b"5"],
            scratch_root=scratch,
            max_bytes=4,
            declared_media_type=None,
            filename=None,
        )

    assert list(scratch.iterdir()) == []


def test_stage_chunks_cleans_partial_file_when_source_stream_fails(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"

    def failing_chunks() -> Iterator[bytes]:
        yield b"partial"
        raise OSError("source read failed")

    with pytest.raises(OSError, match="source read failed"):
        stage_chunks(
            chunks=failing_chunks(),
            scratch_root=scratch,
            max_bytes=100,
            declared_media_type=None,
            filename=None,
        )

    assert list(scratch.iterdir()) == []


def test_stage_chunks_rejects_nonbytes_and_cleans_partial_file(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"

    with pytest.raises(TypeError, match="non-bytes"):
        stage_chunks(
            chunks=[b"valid", bytearray(b"invalid")],  # type: ignore[list-item]
            scratch_root=scratch,
            max_bytes=100,
            declared_media_type=None,
            filename=None,
        )

    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(
    ("sample", "declared", "filename", "expected"),
    [
        (b"\x89PNG\r\n\x1a\nbytes", "text/plain", "source.txt", "image/png"),
        (b"\xff\xd8\xffbytes", None, "source.bin", "image/jpeg"),
        (b"GIF89abytes", None, None, "image/gif"),
        (b"PK\x03\x04bytes", None, None, "application/zip"),
        (b"plain", " Text/Plain; Charset=UTF-8 ", None, "text/plain"),
        (b"plain", "not-a-media-type", "source.json", "application/json"),
        (b"plain", None, None, "application/octet-stream"),
    ],
)
def test_inspect_media_type_uses_magic_then_declaration_then_suffix(
    sample: bytes, declared: str | None, filename: str | None, expected: str
) -> None:
    assert (
        inspect_media_type(sample=sample, declared_media_type=declared, filename=filename)
        == expected
    )
