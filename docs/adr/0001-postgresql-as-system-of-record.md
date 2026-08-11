# ADR-0001: PostgreSQLをOZ Kernelの正本とする

- Status: Accepted
- Date: 2026-08-11
- Scope: OZ Kernel v0.1 / Phase 0

## Context

Phase 0でも、1つのblobに複数artifact、source locator、acquisition run、observationが関連する。SHA-256一意性、参照整合性、同時投入時の競合制御、複数rowのatomic commit、timezone-aware UTC、schema evolutionが必要である。

object metadataだけに来歴を埋める方法は、sourceやobservationが増えたときの関係を安全に更新・検索できない。SQLiteは単一processの試作には軽量だが、OZの主実行環境である単一Ubuntu server上でも複数processと将来の移行を考えると、同時書込、運用監視、backup/restoreの正本として採用しない。DuckDB、Parquet、CSV等は分析・projectionには有用だがtransactionalなprovenance正本ではない。

## Decision

PostgreSQLをOZ Kernelの唯一のsystem of recordとする。

- blob、artifact、source locator、acquisition run、observationの関係と制約をPostgreSQLへ保存する。
- SHA-256一意性、sizeの非負制約、foreign key等、守れる不変条件はDB constraintでも強制する。
- 可変的なHTTP headers、redirect chain、source metadata等にはJSONBを使えるが、SHA-256、size、bucket、object key、status、access tier等の主要項目を不透明なJSONへ押し込めない。
- 永続時刻はtimezone付きcolumnにUTCとして保存し、application側もaware datetimeだけを渡す。
- schemaの作成・変更はAlembic migrationだけで行う。application起動時に `create_all()` 等で暗黙にschemaを変更しない。
- endpoint、credential、mount point、ローカル絶対パスはDBに保存せず、環境設定に置く。
- object bytesそのものはPostgreSQLへ格納せず、S3互換object storeに置く。DBはbucket、object key、SHA-256、sizeとstorage metadataを参照する。

## Consequences

### Positive

- 取得行為単位のobservationを失わず、同じblobへ複数sourceを関連付けられる。
- transaction、unique constraint、upsertにより同時投入を収束させられる。
- PostgreSQLの標準的なlogical backup、restore、monitoring、cloud移行手段を利用できる。
- 将来のread modelを再生成しても、来歴の正本が揺らがない。

### Negative / trade-offs

- 開発・CIにもPostgreSQL serviceが必要になり、SQLiteだけのtestより起動コストがある。
- migrationの作成、review、upgrade/downgrade検証とDB backup運用が必須になる。
- PostgreSQLとobject storeをまたぐdistributed transactionはないため、[ADR-0005](0005-ingest-consistency-strategy.md) の整合性戦略が必要になる。

## Rejected alternatives

- **SQLiteを正本にする:** 同時実行と本番移行の境界が変わり、Phase 0で検証した整合性が本番と一致しない。
- **object metadataだけを正本にする:** 多対多のprovenance、失敗run、query、transactional updateを十分に表現できない。
- **DuckDB/Parquet/CSVを正本にする:** 分析用read modelとしては適するが、参照整合性とtransactional writeの要件を満たさない。
