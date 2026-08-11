# ADR-0004: access tierとraw bucketを最初から分離する

- Status: Accepted
- Date: 2026-08-11
- Scope: OZ Kernel v0.1 / Phase 0

## Context

Phase 0で実際の非公開NDL dataは投入しないが、将来 `internal`、`restricted`、`nda` の原本を安全に扱う必要がある。すべてのrawを1つのpublic-oriented namespaceへ置いてから後で分類すると、ACLやexportの誤設定一つで非公開bytesが露出する。後付けの分類は、すでに複製・backupされたobjectを完全に回収することも難しい。

SHA-256はbytesだけのidentityであり、同じbytesが公開Webと非公開deliveryの双方から得られる場合がある。blob identityと保存copyは [ADR-0009](0009-separate-blob-identity-from-storage-locations.md) に従い分離し、取得ごとのtierとcopyを失わない規則が必要である。

## Decision

artifactに次のaccess tierを必須で持たせる。

- `public`
- `internal`
- `restricted`
- `nda`

raw objectのbucket割当は次のとおりとする。

| Access tier | Bucket |
| --- | --- |
| `public` | `oz-public-raw` |
| `internal` | `oz-restricted-raw` |
| `restricted` | `oz-restricted-raw` |
| `nda` | `oz-restricted-raw` |

さらにrawと処理結果を混在させず、`oz-derived` と `oz-exports` を別bucketとして初期化する。Phase 0のraw ingestは前2bucketだけを使う。

次の規則を適用する。

- `public` observationはpublic raw locationを、`internal`、`restricted`、`nda` observationはrestricted raw locationを使用する。
- 同じSHAが別bucketにあってもblob rowだけを共有し、今回のtierに対応するbucketへcontent-addressed copyをcreate-onlyで作成または検証する。
- 成功observationは使用した `blob_location_id` を記録する。non-public observationがpublic classified locationを参照する状態をDB/doctorで検出する。
- public locationとrestricted locationが同じSHAに共存することは正常であり、重複blobとは扱わない。source locator、artifact tier、observationを相互に公開可能と推測しない。
- source側が主張する公開区分を自動的に信用しない。Phase 0 CLIは `--access-tier` を必須にし、指定忘れを `public` と解釈しない。
- bucket名の `public` はOZ内の区分であり、anonymous read/writeを許可する指示ではない。少なくともanonymous writeは禁止し、実際の公開deliveryはPhase 0のscope外とする。
- access tierはartifactの扱いであり、SHA-256やURLから推測しない。
- `oz doctor` はnon-public observationがpublic locationを参照するcross-table違反、unknown classification、missing/corrupt state、現在設定外のraw bucket参照をerrorとして報告する。

## Consequences

### Positive

- 非公開rawがpublic bucketへ混入する代表的な誤設定を早期に防げる。
- cloud移行時にもbucket単位でpolicy、credential、encryption、retentionを分けられる。
- 同じbucket/backend内では同じbytesを1copyへ収束させつつ、区分またはbackendが異なる必要なcopyは明示的に追跡できる。

### Negative / trade-offs

- 1つのrestricted bucket内で `internal`、`restricted`、`nda` を物理分離しないため、application/DBのtier enforcementとcredential policyが必要である。より細かなbucket分離は実データ要件を確認する将来ADRで判断する。
- 同じbytesをpublic/restricted双方へ置く場合、物理容量は2copy分必要である。これはprovenanceとaccess境界を保持するための意図的な重複である。
- location classificationを後から弱めるdowngradeは自動化しない。

## Rejected alternatives

- **全rawを1bucketへ保存:** ACL/policy mistakeのblast radiusが大きく、後からの分離が難しい。
- **blob rowに保存先を1つだけ持たせ、安全側bucketを共有:** 同じpublic bytesとnon-public取得行為、複数backend、backup copyを表現できない。
- **URL/domainからtierを自動推測:** sourceの意味と契約上の制約を安全に判断できない。
