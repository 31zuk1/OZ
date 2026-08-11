# OZ Kernel v0.1 — Phase 0 implementation plan

## Outcome

Build the smallest auditable vertical slice that accepts one local file or one URL, hashes bytes while streaming through scratch space, stores immutable content-addressed copies through an S3-compatible API, records provenance in PostgreSQL, and can export or re-verify the bytes.

## Scope boundary

Phase 0 models byte identity and acquisition provenance only. It deliberately does not model documents, document versions, people, organizations, meetings, entity resolution, crawling, OCR, summarization, embeddings, APIs, MCP, graph projections, user-facing web applications, or legacy imports.

## Components

1. A Python 3.12 `src/` package managed by uv.
2. SQLAlchemy 2.x domain persistence backed only by PostgreSQL, with Alembic migrations.
3. A narrow storage interface implemented with a portable S3 client.
4. A scratch-first ingestion service for file and single-URL inputs.
5. Typer commands for diagnostics, bucket initialization, ingestion, verification, and non-overwriting export.
6. Docker Compose services for PostgreSQL and a pinned single-node SeaweedFS deployment.
7. Unit and local-service integration tests, plus an offline-from-public-Web CI workflow.

## Data flow

```text
source (file or one HTTP URL)
  -> bounded streaming copy into configured scratch directory
  -> SHA-256 + byte count + conservative media inspection
  -> choose the backend/bucket for the requested access tier
  -> HEAD content-addressed S3 key
  -> upload only when absent; validate when present
  -> one PostgreSQL transaction records blob/location/artifact/locator/run/observation
  -> scratch cleanup in all success and failure paths
```

The object key is `sha256/<2>/<2>/<full digest>`. Public raw artifacts use the public raw bucket. Internal, restricted, and NDA raw artifacts use the restricted raw bucket. One blob row represents byte identity only and can have multiple public/restricted or local/cloud `blob_locations`.

## Consistency strategy

Object storage and PostgreSQL cannot participate in one distributed transaction. Phase 0 therefore uses an append-only, repairable ordering:

1. Create an acquisition run in PostgreSQL so failures can be recorded.
2. Fully stage and hash source bytes in scratch.
3. Check/upload/validate the deterministic object key.
4. In one database transaction upsert the blob, storage backend, location, and locator, create an artifact, and create an observation linked to the exact copy.
5. Mark the run successful; on any error mark it failed and remove scratch material.

An upload followed by a database failure can leave an unreferenced object, which is safe because the key is content-addressed and later ingestion can adopt it. A database row followed by external object loss is detected by `oz doctor` reference existence/size checks and `oz blob verify` full-byte hashing. No normal command deletes or overwrites raw objects.

Concurrent ingestion relies on deterministic object keys, conditional/non-overwriting upload behavior where supported, post-upload HEAD validation, and PostgreSQL unique constraints/upserts. Duplicate acquisition acts remain separate observations.

## Delivery sequence

1. Bootstrap configuration, packaging, Compose, and pinned dependency/runtime choices.
2. Add the provenance schema and initial Alembic migration.
3. Add immutable S3 storage and bucket initialization.
4. Add bounded staging, file/URL sources, ingestion, and CLI commands.
5. Add unit/integration tests, CI, and one-command quality gate.
6. Exercise migrations, idempotent storage initialization, repeated ingestion, export, verify, URL ingestion, failure detection, and persistence across Compose down/up and forced container recreation.
7. Complete architecture/ADR/operations documentation and logical commits.

## Acceptance evidence

Completion requires recorded command output for dependency sync, lint, formatting, type checking, tests, migration from an empty database, idempotent bucket creation, duplicate-byte ingestion across access tiers, multiple observations and locations, byte-identical export, verification, corruption/missing detection, persistence across Compose down/up and `--force-recreate`, application DeleteObject rejection, secret scanning, and checks that no absolute source path or raw-delete command is present.
