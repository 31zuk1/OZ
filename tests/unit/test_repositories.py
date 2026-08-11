"""Pure repository invariants that do not require PostgreSQL."""

import pytest

from oz.db.repositories import BlobLocationConflictError, ProvenanceRepository


@pytest.mark.parametrize(
    ("current", "observed", "expected"),
    [
        ("public", "public", "public"),
        ("public", "internal", "internal"),
        ("internal", "restricted", "restricted"),
        ("restricted", "nda", "nda"),
        ("nda", "public", "nda"),
    ],
)
def test_storage_classification_only_escalates(
    current: str,
    observed: str,
    expected: str,
) -> None:
    assert (
        ProvenanceRepository._escalate_storage_classification(
            current=current,
            observed=observed,
        )
        == expected
    )


def test_unknown_legacy_classification_requires_operator_review() -> None:
    with pytest.raises(BlobLocationConflictError, match="operator review"):
        ProvenanceRepository._escalate_storage_classification(
            current="unknown",
            observed="restricted",
        )
