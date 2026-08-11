"""Small, shared domain vocabulary for Phase 0."""

from enum import StrEnum


class AccessTier(StrEnum):
    """Sensitivity tier attached to an artifact."""

    PUBLIC = "public"
    INTERNAL = "internal"
    RESTRICTED = "restricted"
    NDA = "nda"


class ArtifactRole(StrEnum):
    """The role a stored blob plays inside OZ."""

    RAW_SOURCE = "raw_source"


class SourceKind(StrEnum):
    """Kinds of source locator accepted by the provenance schema."""

    URL = "url"
    FILE = "file"
    MANUAL = "manual"
    NDL_DELIVERY = "ndl_delivery"


class AcquisitionStatus(StrEnum):
    """Lifecycle state of one acquisition attempt."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
