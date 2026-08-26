# OZ Kernel v0.1

OZ is intended to become a traceable public-decision information foundation. Phase 0 implements only its kernel: preserve exact source bytes, address them by SHA-256, and record where and when each byte sequence was acquired. PostgreSQL is the provenance system of record; raw bytes are reachable only through an S3-compatible boundary.

## Phase 0 boundary

Included:

- one local file or one HTTP(S) URL per acquisition
- bounded scratch-first streaming, SHA-256, measured size, and basic media sniffing
- create-only `sha256/aa/bb/<digest>` objects
- public versus non-public raw-bucket separation
- byte-only blobs with multiple storage backends/locations, artifacts, locators, runs, and observations
- verify and non-overwriting export

Not included: crawling, document identity/version models, OCR, conversions, LLMs, embeddings, graph/entity resolution, API/MCP servers, web UI, legacy import, NDL data, authentication, or bulk backfill. A SHA-256 equality means byte equality only.

## Prerequisites

- Docker Engine with Docker Compose v2
- [uv](https://docs.astral.sh/uv/)
- enough free space in the three configured data/scratch roots

The Compose ports are loopback-only by default. Do not change them to `0.0.0.0` without a reviewed firewall, TLS, and authentication design.

## Local start

Create a private deployment file and replace the development-only credentials before any non-local deployment:

```bash
cp .env.example .env
chmod 600 .env
mkdir -p .local/postgres-data .local/object-data/seaweed/{master,volume,filer} .local/scratch
chmod 700 .local/scratch
uv sync --frozen --all-groups
docker compose config --quiet
docker compose up -d --wait --wait-timeout 180
docker compose ps
```

Apply the explicit migration, initialize all four buckets, and run diagnostics:

```bash
uv run alembic upgrade head
uv run oz storage init
uv run oz storage init
uv run oz doctor
```

`oz storage init` alone loads the administrator credential: it creates buckets and provisions the local SeaweedFS application identity/policy. All other commands use only the separate application credential, which cannot delete raw objects or change bucket/IAM policy. The second initialization is intentional and should report that the buckets already exist without changing them. Tables are never auto-created by application startup.

SeaweedFS 4.41 requires a caller-supplied application access-key ID to contain only 4–128 ASCII alphanumeric characters; the secret must contain 8–128 characters. Cloud providers may impose additional credential rules. Never reuse the admin key as the application key.

## Ingest, verify, and export

Local files do not have their absolute paths persisted. Without `--source-uri`, OZ creates an opaque per-run locator and records only the basename as observation metadata. An explicit source URI must have an environment-independent scheme such as `urn:` or `https:`; local/relative paths and credential-bearing URIs are rejected.

```bash
printf 'OZ sample\n' > /tmp/oz-sample.txt
uv run oz ingest file /tmp/oz-sample.txt --access-tier public --media-type text/plain
uv run oz ingest file /tmp/oz-sample.txt --access-tier restricted --source-uri urn:example:restricted-delivery
uv run oz blob verify <64-character-sha256>
uv run oz blob export <64-character-sha256> ./oz-sample.exported.txt
sha256sum /tmp/oz-sample.txt ./oz-sample.exported.txt
```

On macOS, use `shasum -a 256` in place of GNU `sha256sum`.

Export always refuses to overwrite an existing destination. There is no normal raw-object delete or overwrite command.

The two sample ingests intentionally have the same SHA-256 but different access tiers. OZ keeps one `blobs` row and records separate public/restricted artifacts, observations, and `blob_locations`; each bucket contains its own content-addressed copy. A public source never causes a restricted source locator or observation to become public.

Fetch one URL (redirects are validated hop-by-hop and recorded; no links are crawled):

```bash
uv run oz ingest url https://example.invalid/one-file.pdf --access-tier public
```

Use a real permitted public-network URL in operations. URL ingest rejects userinfo and every DNS answer that is loopback, private, link-local, multicast, unspecified, reserved, or otherwise non-global, including IPv4-mapped IPv6; redirect destinations receive the same check. Automated tests use only an in-process local HTTP server, enabled by an explicit test-only setting, and do not depend on a public site.

## Service endpoints

From the host, the application defaults are:

- PostgreSQL: `127.0.0.1:5432`
- S3 API: `http://127.0.0.1:8333`

Inside the Compose network, service clients would use `postgres:5432` and `http://seaweed-s3:8333`. SeaweedFS master, volume, and filer ports are intentionally not published to the host. Application code must never read SeaweedFS bind-mount directories directly.

## Shutdown and persistence

For routine shutdown:

```bash
docker compose stop
```

`docker compose down` removes containers and the private network but leaves the configured bind-mounted directories in place. Nevertheless, validate with `docker compose config --quiet` and review the three `OZ_*_ROOT` values directly in the private `.env` before any lifecycle or cleanup command. Do not print or share full `docker compose config` output: it contains expanded credentials. Never remove `.local/postgres-data` or `.local/object-data` to “reset” a system containing originals. One disk, even a 14 TB disk, is not a backup.

## Quality gate

Run the fast, service-independent gate:

```bash
./scripts/check.sh
```

With a disposable local Compose stack already running, the complete gate (including guarded container-recreation persistence tests) is one command:

```bash
OZ_RUN_INTEGRATION=1 \
OZ_RUN_COMPOSE_PERSISTENCE=1 \
OZ_INTEGRATION_COMPOSE_SAFE=1 \
OZ_HTTP_ALLOW_PRIVATE_NETWORKS_FOR_TESTS=true \
./scripts/check.sh
```

The `OZ_HTTP_ALLOW_PRIVATE_NETWORKS_FOR_TESTS` escape hatch is required only because the generated HTTP fixture binds to loopback; leave it false for normal ingestion and production. The persistence test refuses roots outside the repository's `.local/` tree (or CI's temporary directory), runs `docker compose down` followed by `up --wait`, then runs `up --force-recreate`, and verifies that every container ID changed while PostgreSQL rows, SeaweedFS objects/metadata, buckets, IAM policy, verify, and export still work. It never uses `down -v`. Both gates statically validate GitHub Actions workflow syntax and expression contexts with the locked actionlint 1.7.12 tool. The complete gate also checks formatting, lint, strict types, unit tests, service-backed integration tests, and Alembic model/migration drift. CI runs the complete gate on `push`, `pull_request`, and manual `workflow_dispatch`, starts fresh PostgreSQL and SeaweedFS services, and does not contact public websites.

## `db4dd` placement

Do not assume mountpoints. First run the read-only inventory in [storage layout operations](docs/operations/db4dd-storage-layout.md). After an administrator confirms filesystems and backup targets:

- point `OZ_OBJECT_DATA_ROOT` to a dedicated directory on the large HDD filesystem;
- point `OZ_POSTGRES_DATA_ROOT` to a durable SSD/NVMe filesystem with monitored free space;
- point `OZ_SCRATCH_ROOT` to a capacity-limited local scratch filesystem;
- keep `.env` outside Git and readable only by the service account.

Compose bind mounts make those choices environment-only. No database row contains a mountpoint or local absolute source path.

## Cloud migration boundary

The Python application calls only `put_blob`, `get_blob`, `head_blob`, and `verify_blob` through the S3 implementation, and stores logical backend/bucket/key rather than SeaweedFS paths. A blob may have simultaneous SeaweedFS, cloud, public, restricted, and backup locations with copy-specific verification state. Migration to Amazon S3, Cloudflare R2, Backblaze B2, or another candidate uses the same application code when the destination passes OZ's create-only and least-privilege S3 contract; it consists of copying/verifying objects, adding backend/location records, then changing environment settings without replacing the source locations. Provider branding alone is not proof of that contract—Backblaze B2 currently requires explicit staging validation because its official Put Object reference does not document `If-None-Match`. See [cloud migration operations](docs/operations/s3-cloud-migration.md).

Architecture decisions and failure/recovery behavior are documented under [`docs/adr`](docs/adr) and [`docs/operations`](docs/operations).
