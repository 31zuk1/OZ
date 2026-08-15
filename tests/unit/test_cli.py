"""CLI parsing tests for security-sensitive required choices."""

from pathlib import Path

from rich.text import Text
from typer.testing import CliRunner

from oz.cli import _safe_cli_error, app


def test_file_ingest_requires_explicit_access_tier(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"not acquired because parsing fails")

    result = CliRunner().invoke(app, ["ingest", "file", str(source)])

    assert result.exit_code == 2
    assert "--access-tier" in Text.from_ansi(result.output).plain


def test_url_ingest_requires_explicit_access_tier() -> None:
    result = CliRunner().invoke(app, ["ingest", "url", "https://example.invalid/source"])

    assert result.exit_code == 2
    assert "--access-tier" in Text.from_ansi(result.output).plain


def test_cli_error_renderer_does_not_echo_exception_payload() -> None:
    rendered = _safe_cli_error(
        RuntimeError("https://user:secret@example.test/file?token=secret /private/source")
    )

    assert rendered.startswith("RuntimeError:")
    assert "secret" not in rendered
    assert "/private/source" not in rendered
