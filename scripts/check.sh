#!/usr/bin/env bash
set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repository_root"

if ! command -v uv >/dev/null 2>&1; then
  echo "ERROR: uv is required to run the OZ quality gate." >&2
  exit 127
fi

echo "==> GitHub Actions workflow validation (actionlint 1.7.12)"
uv run --frozen actionlint

echo "==> format check"
uv run --frozen ruff format --check .

echo "==> lint"
uv run --frozen ruff check .

echo "==> type check"
uv run --frozen mypy

echo "==> unit tests"
uv run --frozen pytest tests/unit

if [[ "${OZ_RUN_INTEGRATION:-0}" == "1" ]]; then
  echo "==> integration tests (PostgreSQL and S3 required)"
  uv run --frozen pytest -m integration tests/integration
  echo "==> Alembic model/migration drift check"
  uv run --frozen alembic check
else
  echo "==> integration tests: SKIPPED (set OZ_RUN_INTEGRATION=1 with a local stack)"
fi
