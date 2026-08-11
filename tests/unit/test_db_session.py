"""Regression tests for PostgreSQL URL normalization."""

from sqlalchemy.engine import make_url

from oz.db.session import normalize_database_url


def test_normalize_database_url_preserves_password_in_url_object() -> None:
    original = make_url("postgresql+psycopg://oz:not-a-real-secret@127.0.0.1/oz")

    normalized = normalize_database_url(original)

    assert normalized.password == "not-a-real-secret"
    assert normalized.drivername == "postgresql+psycopg"
