"""Create the Phase 0 byte identity and acquisition provenance schema.

Revision ID: 0001_initial_provenance
Revises:
Create Date: 2026-08-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_provenance"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


access_tier_enum = postgresql.ENUM(
    "public",
    "internal",
    "restricted",
    "nda",
    name="access_tier",
    create_type=False,
)
artifact_role_enum = postgresql.ENUM(
    "raw_source",
    name="artifact_role",
    create_type=False,
)
source_locator_kind_enum = postgresql.ENUM(
    "url",
    "file",
    "manual",
    "ndl_delivery",
    name="source_locator_kind",
    create_type=False,
)
acquisition_status_enum = postgresql.ENUM(
    "running",
    "succeeded",
    "failed",
    name="acquisition_status",
    create_type=False,
)


def upgrade() -> None:
    """Create append-oriented provenance tables and PostgreSQL enum types."""

    bind = op.get_bind()
    access_tier_enum.create(bind, checkfirst=True)
    artifact_role_enum.create(bind, checkfirst=True)
    source_locator_kind_enum.create(bind, checkfirst=True)
    acquisition_status_enum.create(bind, checkfirst=True)

    op.create_table(
        "blobs",
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("media_type", sa.String(length=255), nullable=True),
        sa.Column("bucket", sa.String(length=255), nullable=False),
        sa.Column("object_key", sa.String(length=1024), nullable=False),
        sa.Column("storage_etag", sa.String(length=255), nullable=True),
        sa.Column(
            "storage_metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_blobs_sha256_lower_hex")),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_blobs_size_bytes_nonnegative")),
        sa.CheckConstraint("length(bucket) > 0", name=op.f("ck_blobs_bucket_nonempty")),
        sa.CheckConstraint("length(object_key) > 0", name=op.f("ck_blobs_object_key_nonempty")),
        sa.CheckConstraint(
            "object_key = 'sha256/' || substring(sha256 from 1 for 2) || '/' || "
            "substring(sha256 from 3 for 2) || '/' || sha256",
            name=op.f("ck_blobs_content_addressed_object_key"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(storage_metadata_json) = 'object'",
            name=op.f("ck_blobs_storage_metadata_object"),
        ),
        sa.PrimaryKeyConstraint("sha256", name="pk_blobs"),
        sa.UniqueConstraint("bucket", "object_key", name="uq_blobs_bucket_object_key"),
    )

    op.create_table(
        "source_locators",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("kind", source_locator_kind_enum, nullable=False),
        sa.Column("uri", sa.Text(), nullable=False),
        sa.Column("normalized_uri", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("length(uri) > 0", name=op.f("ck_source_locators_uri_nonempty")),
        sa.CheckConstraint(
            "length(normalized_uri) > 0",
            name=op.f("ck_source_locators_normalized_uri_nonempty"),
        ),
        sa.CheckConstraint(
            "last_seen_at >= first_seen_at",
            name=op.f("ck_source_locators_seen_order"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_source_locators"),
        sa.UniqueConstraint("kind", "uri", name="uq_source_locators_kind_uri"),
    )
    op.create_index(
        "ix_source_locators_kind_normalized_uri",
        "source_locators",
        ["kind", "normalized_uri"],
        unique=False,
    )

    op.create_table(
        "acquisition_runs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            acquisition_status_enum,
            server_default=sa.text("'running'::acquisition_status"),
            nullable=False,
        ),
        sa.Column("tool_name", sa.String(length=128), nullable=False),
        sa.Column("tool_version", sa.String(length=64), nullable=False),
        sa.Column(
            "config_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "length(tool_name) > 0",
            name=op.f("ck_acquisition_runs_tool_name_nonempty"),
        ),
        sa.CheckConstraint(
            "length(tool_version) > 0",
            name=op.f("ck_acquisition_runs_tool_version_nonempty"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(config_json) = 'object'",
            name=op.f("ck_acquisition_runs_config_object"),
        ),
        sa.CheckConstraint(
            "(status = 'running' AND finished_at IS NULL) OR "
            "(status IN ('succeeded', 'failed') AND finished_at IS NOT NULL)",
            name=op.f("ck_acquisition_runs_status_finished_at_consistent"),
        ),
        sa.CheckConstraint(
            "status <> 'failed' OR error_message IS NOT NULL",
            name=op.f("ck_acquisition_runs_failed_has_error"),
        ),
        sa.CheckConstraint(
            "finished_at IS NULL OR finished_at >= started_at",
            name=op.f("ck_acquisition_runs_run_time_order"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_acquisition_runs"),
    )
    op.create_index(
        "ix_acquisition_runs_status_started_at",
        "acquisition_runs",
        ["status", "started_at"],
        unique=False,
    )

    op.create_table(
        "artifacts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("blob_sha256", sa.String(length=64), nullable=False),
        sa.Column("role", artifact_role_enum, nullable=False),
        sa.Column("access_tier", access_tier_enum, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["blob_sha256"],
            ["blobs.sha256"],
            name="fk_artifacts_blob_sha256_blobs",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_artifacts"),
        sa.UniqueConstraint(
            "blob_sha256",
            "role",
            "access_tier",
            name="uq_artifacts_blob_role_access_tier",
        ),
    )

    op.create_table(
        "acquisition_observations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_locator_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("artifact_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column(
            "response_headers_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "redirect_chain_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "source_metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "http_status IS NULL OR http_status BETWEEN 100 AND 599",
            name=op.f("ck_acquisition_observations_http_status_range"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(response_headers_json) = 'object'",
            name=op.f("ck_acquisition_observations_response_headers_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(redirect_chain_json) = 'array'",
            name=op.f("ck_acquisition_observations_redirect_chain_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(source_metadata_json) = 'object'",
            name=op.f("ck_acquisition_observations_source_metadata_object"),
        ),
        sa.CheckConstraint(
            "artifact_id IS NOT NULL OR error_message IS NOT NULL",
            name=op.f("ck_acquisition_observations_artifact_or_error_present"),
        ),
        sa.ForeignKeyConstraint(
            ["artifact_id"],
            ["artifacts.id"],
            name="fk_acquisition_observations_artifact_id_artifacts",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["acquisition_runs.id"],
            name="fk_acquisition_observations_run_id_acquisition_runs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_locator_id"],
            ["source_locators.id"],
            name="fk_acquisition_observations_source_locator_id_source_locators",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_acquisition_observations"),
    )
    op.create_index(
        "ix_acquisition_observations_artifact_id",
        "acquisition_observations",
        ["artifact_id"],
        unique=False,
    )
    op.create_index(
        "ix_acquisition_observations_run_id",
        "acquisition_observations",
        ["run_id"],
        unique=False,
    )
    op.create_index(
        "ix_acquisition_observations_source_locator_id",
        "acquisition_observations",
        ["source_locator_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the Phase 0 schema in dependency order."""

    op.drop_index(
        "ix_acquisition_observations_source_locator_id",
        table_name="acquisition_observations",
    )
    op.drop_index(
        "ix_acquisition_observations_run_id",
        table_name="acquisition_observations",
    )
    op.drop_index(
        "ix_acquisition_observations_artifact_id",
        table_name="acquisition_observations",
    )
    op.drop_table("acquisition_observations")
    op.drop_table("artifacts")
    op.drop_index("ix_acquisition_runs_status_started_at", table_name="acquisition_runs")
    op.drop_table("acquisition_runs")
    op.drop_index("ix_source_locators_kind_normalized_uri", table_name="source_locators")
    op.drop_table("source_locators")
    op.drop_table("blobs")

    bind = op.get_bind()
    acquisition_status_enum.drop(bind, checkfirst=True)
    source_locator_kind_enum.drop(bind, checkfirst=True)
    artifact_role_enum.drop(bind, checkfirst=True)
    access_tier_enum.drop(bind, checkfirst=True)
