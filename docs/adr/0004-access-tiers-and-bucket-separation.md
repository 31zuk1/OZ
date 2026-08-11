# ADR-0004: access tierとraw bucketを最初から分離する

- Status: Accepted
- Date: 2026-08-11
- Scope: OZ Kernel v0.1 / Phase 0

## Context

Phase 0で実際の非公開NDL dataは投入しないが、将来 `internal`、`restricted`、`nda` の原本を安全に扱う必要がある。すべてのrawを1つのpublic-oriented namespaceへ置いてから後で分類すると、ACLやexportの誤設定一つで非公開bytesが露出する。後付けの分類は、すでに複製・backupされたobjectを完全に回収することも難しい。

一方、SHA-256で一意な `blobs` rowがbucket/object keyを1組だけ持つため、同じbytesを異なるtierで観測した場合の安全な規則が必要である。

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

- `public` 以外のartifactが `oz-public-raw` のobjectを参照する状態を作らない。
- restricted raw bucketにすでに同じblobがある場合、後のpublic observationは同じrestricted objectを参照できる。公開artifactであっても自動的にpublic bucketへcopyしない。
- public raw bucketにすでに同じblobがあり、後からnon-public tierとして投入された場合は、その取り込みを安全側に失敗させる。自動copy、元object削除、tier downgradeはしない。すでに公開されたbytesをnon-publicへ「戻せる」と見なさず、管理者のincident/classification reviewを必要とする。
- source側が主張する公開区分を自動的に信用しない。Phase 0 CLIは `--access-tier` を必須にし、指定忘れを `public` と解釈しない。
- bucket名の `public` はOZ内の区分であり、anonymous read/writeを許可する指示ではない。少なくともanonymous writeは禁止し、実際の公開deliveryはPhase 0のscope外とする。
- access tierはartifactの扱いであり、SHA-256やURLから推測しない。
- `oz doctor` はnon-public artifactがpublic raw objectを参照するcross-table違反と、現在設定外のraw bucket参照をerrorとして報告する。

## Consequences

### Positive

- 非公開rawがpublic bucketへ混入する代表的な誤設定を早期に防げる。
- cloud移行時にもbucket単位でpolicy、credential、encryption、retentionを分けられる。
- 同じbytesを複数回保存せずに、安全側のrestricted placementを維持できる。

### Negative / trade-offs

- 1つのrestricted bucket内で `internal`、`restricted`、`nda` を物理分離しないため、application/DBのtier enforcementとcredential policyが必要である。より細かなbucket分離は実データ要件を確認する将来ADRで判断する。
- public→non-publicのclassification conflictは自動解決せず、ingestが失敗する。
- public artifactがrestricted bucketに残る場合、将来の公開deliveryは明示的なreview/copy workflowを必要とする。そのworkflowはPhase 0では実装しない。

## Rejected alternatives

- **全rawを1bucketへ保存:** ACL/policy mistakeのblast radiusが大きく、後からの分離が難しい。
- **tierごとに同じSHA objectを無条件複製:** deduplicationを損ない、copy間の検証・削除・classification driftを増やす。
- **URL/domainからtierを自動推測:** sourceの意味と契約上の制約を安全に判断できない。
