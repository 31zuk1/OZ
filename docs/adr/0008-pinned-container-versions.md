# ADR 0008: Pin container versions and use the large-disk SeaweedFS build

- Status: accepted
- Date: 2026-08-11

## Decision

Phase 0 pins these images rather than using floating tags:

- PostgreSQL: `postgres:17.10-bookworm`
- SeaweedFS: `chrislusf/seaweedfs:4.41_large_disk` pinned to the published multi-architecture manifest digest in `compose.yaml`

All SeaweedFS roles use the identical image digest. The development logical-volume limit is a conservative 1,024 MB and is configurable; selecting the large-disk binary keeps the future 14 TB host from being locked into the standard binary's smaller logical-volume index format. The two formats are not interchangeable, so this is chosen before originals are stored.

## Rationale

PostgreSQL 17 is supported through November 2029, and 17.10 is its current bug/security-fix minor release at the decision date. Bookworm is a stable Debian base and the exact minor tag avoids an implicit major upgrade.

SeaweedFS 4.41 is the current non-prerelease release at the decision date. Versions before 4.30 and 4.34 are affected by published S3 path-traversal advisories, so older examples and 3.x images are unsuitable. A digest prevents an upstream tag move from silently changing the deployed bits. The official large-disk build supports logical volumes above the standard build's documented threshold and suits a mostly immutable source archive, while the configured limit can remain small until `db4dd` capacity and recovery tests are complete.

## Operations consequence

Image upgrades are explicit changes requiring release-note and security-advisory review, backup/restore rehearsal, Compose health verification, and an ADR update. Changing between standard and large-disk SeaweedFS binaries after data exists is not an in-place toggle and requires a documented S3-level migration.

## Primary references

- [SeaweedFS 4.41 release](https://github.com/seaweedfs/seaweedfs/releases/tag/4.41)
- [SeaweedFS official 4.41 Compose example](https://github.com/seaweedfs/seaweedfs/blob/4.41/docker/seaweedfs-compose.yml)
- [SeaweedFS large-disk FAQ](https://github.com/seaweedfs/seaweedfs/wiki/FAQ#how-to-configure-volumes-larger-than-30gb)
- [SeaweedFS S3 path traversal advisory](https://github.com/seaweedfs/seaweedfs/security/advisories/GHSA-w62w-66v9-vvgv)
- [SeaweedFS copy-source advisory](https://github.com/seaweedfs/seaweedfs/security/advisories/GHSA-56wq-x3wv-3ff4)
- [PostgreSQL versioning policy](https://www.postgresql.org/support/versioning/)
- [Official PostgreSQL image tags](https://hub.docker.com/_/postgres?tab=tags)
