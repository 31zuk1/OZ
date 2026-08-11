"""Separate byte identity from independently verifiable storage locations.

Revision ID: 0002_separate_blob_locations
Revises: 0001_initial_provenance
Create Date: 2026-08-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_separate_blob_locations"
down_revision: str | Sequence[str] | None = "0001_initial_provenance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Move each legacy blob location into a named S3-compatible backend."""

    op.create_table(
        "storage_backends",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("backend_type", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(backend_type) > 0",
            name=op.f("ck_storage_backends_backend_type_nonempty"),
        ),
        sa.CheckConstraint(
            "length(name) > 0",
            name=op.f("ck_storage_backends_name_nonempty"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_storage_backends")),
        sa.UniqueConstraint("name", name="uq_storage_backends_name"),
    )
    op.create_table(
        "blob_locations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("blob_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "storage_backend_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("bucket", sa.String(length=255), nullable=False),
        sa.Column("object_key", sa.String(length=1024), nullable=False),
        sa.Column("storage_etag", sa.String(length=255), nullable=True),
        sa.Column("storage_classification", sa.String(length=32), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'available'"),
            nullable=False,
        ),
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
        sa.CheckConstraint(
            "object_key = 'sha256/' || substring(blob_sha256 from 1 for 2) || '/' || "
            "substring(blob_sha256 from 3 for 2) || '/' || blob_sha256",
            name=op.f("ck_blob_locations_content_addressed_object_key"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(storage_metadata_json) = 'object'",
            name=op.f("ck_blob_locations_storage_metadata_object"),
        ),
        sa.CheckConstraint(
            "length(bucket) > 0",
            name=op.f("ck_blob_locations_bucket_nonempty"),
        ),
        sa.CheckConstraint(
            "length(object_key) > 0",
            name=op.f("ck_blob_locations_object_key_nonempty"),
        ),
        sa.CheckConstraint(
            "state IN ('available', 'missing', 'corrupt')",
            name=op.f("ck_blob_locations_state_known"),
        ),
        sa.CheckConstraint(
            "storage_classification IN ('public', 'internal', 'restricted', 'nda', 'unknown')",
            name=op.f("ck_blob_locations_storage_classification_known"),
        ),
        sa.ForeignKeyConstraint(
            ["blob_sha256"],
            ["blobs.sha256"],
            name=op.f("fk_blob_locations_blob_sha256_blobs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["storage_backend_id"],
            ["storage_backends.id"],
            name=op.f("fk_blob_locations_storage_backend_id_storage_backends"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_blob_locations")),
        sa.UniqueConstraint(
            "storage_backend_id",
            "bucket",
            "object_key",
            name="uq_blob_locations_backend_bucket_object_key",
        ),
    )
    op.create_index(
        op.f("ix_blob_locations_blob_sha256"),
        "blob_locations",
        ["blob_sha256"],
        unique=False,
    )

    # A migration must not inspect runtime endpoint configuration or persist it.
    # This stable logical name describes the sole backend represented by 0001.
    op.execute(
        sa.text(
            """
            INSERT INTO storage_backends (name, backend_type)
            SELECT 'local-seaweedfs', 's3-compatible'
            WHERE EXISTS (SELECT 1 FROM blobs)
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO blob_locations (
                blob_sha256,
                storage_backend_id,
                bucket,
                object_key,
                storage_etag,
                storage_classification,
                state,
                storage_metadata_json,
                created_at,
                last_verified_at
            )
            SELECT
                b.sha256,
                sb.id,
                b.bucket,
                b.object_key,
                b.storage_etag,
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM artifacts AS a
                        WHERE a.blob_sha256 = b.sha256 AND a.access_tier = 'nda'
                    ) THEN 'nda'
                    WHEN EXISTS (
                        SELECT 1 FROM artifacts AS a
                        WHERE a.blob_sha256 = b.sha256 AND a.access_tier = 'restricted'
                    ) THEN 'restricted'
                    WHEN EXISTS (
                        SELECT 1 FROM artifacts AS a
                        WHERE a.blob_sha256 = b.sha256 AND a.access_tier = 'internal'
                    ) THEN 'internal'
                    WHEN EXISTS (
                        SELECT 1 FROM artifacts AS a
                        WHERE a.blob_sha256 = b.sha256 AND a.access_tier = 'public'
                    ) THEN 'public'
                    ELSE 'unknown'
                END,
                'available',
                b.storage_metadata_json,
                b.created_at,
                b.last_verified_at
            FROM blobs AS b
            CROSS JOIN storage_backends AS sb
            WHERE sb.name = 'local-seaweedfs'
            """
        )
    )

    op.add_column(
        "acquisition_observations",
        sa.Column(
            "blob_location_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        op.f("fk_acquisition_observations_blob_location_id_blob_locations"),
        "acquisition_observations",
        "blob_locations",
        ["blob_location_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        op.f("ix_acquisition_observations_blob_location_id"),
        "acquisition_observations",
        ["blob_location_id"],
        unique=False,
    )
    op.execute(
        sa.text(
            """
            UPDATE acquisition_observations AS ao
            SET blob_location_id = bl.id
            FROM artifacts AS a
            JOIN blob_locations AS bl ON bl.blob_sha256 = a.blob_sha256
            WHERE ao.artifact_id = a.id
            """
        )
    )
    op.drop_constraint(
        op.f("ck_acquisition_observations_artifact_or_error_present"),
        "acquisition_observations",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_acquisition_observations_result_consistent"),
        "acquisition_observations",
        "(artifact_id IS NOT NULL AND blob_location_id IS NOT NULL "
        "AND error_message IS NULL) OR "
        "(artifact_id IS NULL AND blob_location_id IS NULL "
        "AND error_message IS NOT NULL)",
    )

    op.drop_constraint(op.f("uq_blobs_bucket_object_key"), "blobs", type_="unique")
    op.drop_constraint(op.f("ck_blobs_storage_metadata_object"), "blobs", type_="check")
    op.drop_constraint(op.f("ck_blobs_content_addressed_object_key"), "blobs", type_="check")
    op.drop_constraint(op.f("ck_blobs_object_key_nonempty"), "blobs", type_="check")
    op.drop_constraint(op.f("ck_blobs_bucket_nonempty"), "blobs", type_="check")
    op.drop_column("blobs", "last_verified_at")
    op.drop_column("blobs", "storage_metadata_json")
    op.drop_column("blobs", "storage_etag")
    op.drop_column("blobs", "object_key")
    op.drop_column("blobs", "bucket")
    op.alter_column(
        "blobs",
        "media_type",
        new_column_name="detected_media_type",
        existing_type=sa.String(length=255),
        existing_nullable=True,
    )
    op.create_check_constraint(
        op.f("ck_blobs_detected_media_type_nonempty"),
        "blobs",
        "detected_media_type IS NULL OR length(detected_media_type) > 0",
    )


def downgrade() -> None:
    """Restore 0001 only when every blob still has exactly one location."""

    # A multi-location database cannot be represented by 0001 without silently
    # discarding provenance, so fail before making any destructive schema change.
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1
                    FROM blobs AS b
                    LEFT JOIN blob_locations AS bl ON bl.blob_sha256 = b.sha256
                    GROUP BY b.sha256
                    HAVING count(bl.id) <> 1
                ) THEN
                    RAISE EXCEPTION
                        'cannot downgrade: every blob must have exactly one location';
                END IF;
            END
            $$
            """
        )
    )

    op.drop_constraint(
        op.f("ck_acquisition_observations_result_consistent"),
        "acquisition_observations",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_acquisition_observations_artifact_or_error_present"),
        "acquisition_observations",
        "artifact_id IS NOT NULL OR error_message IS NOT NULL",
    )
    op.drop_index(
        op.f("ix_acquisition_observations_blob_location_id"),
        table_name="acquisition_observations",
    )
    op.drop_constraint(
        op.f("fk_acquisition_observations_blob_location_id_blob_locations"),
        "acquisition_observations",
        type_="foreignkey",
    )
    op.drop_column("acquisition_observations", "blob_location_id")

    op.drop_constraint(
        op.f("ck_blobs_detected_media_type_nonempty"),
        "blobs",
        type_="check",
    )
    op.alter_column(
        "blobs",
        "detected_media_type",
        new_column_name="media_type",
        existing_type=sa.String(length=255),
        existing_nullable=True,
    )
    op.add_column("blobs", sa.Column("bucket", sa.String(length=255), nullable=True))
    op.add_column("blobs", sa.Column("object_key", sa.String(length=1024), nullable=True))
    op.add_column("blobs", sa.Column("storage_etag", sa.String(length=255), nullable=True))
    op.add_column(
        "blobs",
        sa.Column(
            "storage_metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=True,
        ),
    )
    op.add_column(
        "blobs",
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        sa.text(
            """
            UPDATE blobs AS b
            SET
                bucket = bl.bucket,
                object_key = bl.object_key,
                storage_etag = bl.storage_etag,
                storage_metadata_json = bl.storage_metadata_json,
                last_verified_at = bl.last_verified_at
            FROM blob_locations AS bl
            WHERE bl.blob_sha256 = b.sha256
            """
        )
    )
    op.alter_column("blobs", "bucket", nullable=False)
    op.alter_column("blobs", "object_key", nullable=False)
    op.alter_column("blobs", "storage_metadata_json", nullable=False)
    op.create_check_constraint(op.f("ck_blobs_bucket_nonempty"), "blobs", "length(bucket) > 0")
    op.create_check_constraint(
        op.f("ck_blobs_object_key_nonempty"), "blobs", "length(object_key) > 0"
    )
    op.create_check_constraint(
        op.f("ck_blobs_content_addressed_object_key"),
        "blobs",
        "object_key = 'sha256/' || substring(sha256 from 1 for 2) || '/' || "
        "substring(sha256 from 3 for 2) || '/' || sha256",
    )
    op.create_check_constraint(
        op.f("ck_blobs_storage_metadata_object"),
        "blobs",
        "jsonb_typeof(storage_metadata_json) = 'object'",
    )
    op.create_unique_constraint(
        op.f("uq_blobs_bucket_object_key"), "blobs", ["bucket", "object_key"]
    )

    op.drop_index(op.f("ix_blob_locations_blob_sha256"), table_name="blob_locations")
    op.drop_table("blob_locations")
    op.drop_table("storage_backends")
