# ADR-0002: S3互換境界とローカルSeaweedFSを採用する

- Status: Accepted
- Date: 2026-08-11
- Scope: OZ Kernel v0.1 / Phase 0

## Context

OZは当初、約14TBのlocal HDDを持つ単一Ubuntu serverで動かす想定だが、将来はAmazon S3、Cloudflare R2、Backblaze B2等のcloud object storageへ移行し得る。applicationがlocal directory layoutや特定vendorのSDK動作へ依存すると、移行時に原本access codeとprovenance schemaの両方を変更する必要が生じる。

Phase 0ではraw bytesのstreaming put/get/head/verify、bucket分離、永続化、認証付きaccessが必要である。一方、独自distributed storage protocolやfilesystem abstractionを設計することはscope外である。

## Decision

applicationと原本保存先の境界をS3互換APIに固定し、Python実装には成熟したS3 clientを使う。local single-node実装にはSeaweedFSのS3-compatible endpointを採用する。

- applicationは `put_blob`、`get_blob`、`head_blob`、`verify_blob` の狭い内部interfaceだけを利用する。
- SeaweedFSのvolume directoryやfiler内部pathをapplicationから直接 `open()` しない。運用backup以外の通常accessもS3 APIを通す。
- endpoint URL、region、path-style設定、credential、bucket名は環境変数とし、DBに保存しない。
- ComposeはSeaweedFSの必要serviceを具体的versionでpinし、data rootをbind mountしてcontainerのdown/upとforced recreation後も保持する。version選定の詳細は [ADR-0008](0008-pinned-container-versions.md) で扱う。
- host公開portは原則loopbackだけにbindし、anonymous writeを許可しない。bucket名の `public` はデータ区分であり、anonymous ACLではない。
- Phase 0はsingle-node構成を採るが、SeaweedFS service境界とdata rootを分け、将来volume serverを追加できる余地を残す。追加nodeやHA自体はPhase 0で実装しない。
- backend固有機能をcoreの正しさに使わない。ETag、version ID、provider固有retention等は補助metadataであり、bytesの同一性はOZが計算したSHA-256とsizeで検証する。
- storage contractは `PutObject` の `If-None-Match: *` によるcreate-only semanticsを要求する。「S3 compatible」という名称だけでは十分とせず、移行先で同時putを含むcontract testが通らなければcutoverしない。Amazon S3とCloudflare R2は公式に対応を明記する一方、判断日時点のBackblaze B2公式Put Object資料はこのheaderを明記していないため、B2は要検証候補とする。

SeaweedFSを選ぶ理由は、local disk上でS3 APIを提供しつつ、OZ applicationをlocal filesystem layoutから切り離せるためである。SeaweedFSを採用したこと自体は冗長化やbackupを意味せず、single-node・single-HDDのfailure domainは別途解消しなければならない。

## Consequences

### Positive

- storage contractを満たすcloudへの移行時は、object copyと環境変数切替を中心にでき、application codeとDBのobject keyを保てる。
- localとCIでも、本番候補と同じS3 API境界をintegration testできる。
- raw bytesへのaccess pathを一か所に集約し、直接path依存やaccidental overwriteを防ぎやすい。

### Negative / trade-offs

- 「S3互換」は全providerで完全に同じ意味ではない。conditional put、path style、multipart、metadata、list consistency等は移行先ごとにcompatibility testが必要である。
- PostgreSQLに加えてSeaweedFS service群のmonitoring、backup、capacity managementが必要になる。
- single-node SeaweedFSはhost/disk failureを吸収しない。別failure domainへのbackupなしでは原本を失う。

## Rejected alternatives

- **applicationからlocal directoryへ直接保存:** 単純だがmount pointとfilesystem layoutがcode/DBへ漏れ、cloud移行境界を壊す。
- **PostgreSQL large objectへ原本を格納:** 大容量raw objectとDBのbackup/restoreを過度に結合する。
- **独自object protocol:** Phase 0の目的に不要で、既存S3 toolingとcloud portabilityを失う。
