# AGENTS.md — OZ repository rules

このリポジトリで作業する人間・AI agentは、以下を必ず守ること。この規則はリポジトリ全体に適用する。

## Phase 0 の境界

OZ Kernel v0.1 が扱うのは、原本のバイト列、S3互換ストレージ上の不変な保存先、取得元、取得run、観測、および検証である。文書同一性、文書版、人物、組織、会議、crawler、OCR、変換、要約、embedding、Graph DB、API、MCP、Web UI、各種exporter、認証、旧DB4DD importerはPhase 0に入れない。1つのPRに複数Phaseの変更を混ぜない。

旧 `31zuk1/DB4DD` は参考資料に限る。コードを無批判にコピーせず、Obsidianを正本とする構造、ファイル名をdocument identityとする設計、OpenAI要約pipelineをOZ Kernelへ持ち込まない。再利用候補はコードをコピーせず `docs/legacy-reuse-candidates.md` に知見として記録する。

## 永続データの不変条件

- PostgreSQLを唯一の正本とする。SQLite、DuckDB、Parquet、ローカルファイルを正本にしない。
- schema変更にはAlembic migrationと、判断理由を記録したADRが必要。起動時の自動table作成で代用しない。
- raw objectを通常のアプリケーション操作で上書き・削除しない。raw削除CLI/APIや、rawを無条件に置換するコードを追加しない。
- raw object keyは `sha256/<先頭2文字>/<次の2文字>/<64文字のSHA-256>` とする。ETagを内容同一性の根拠にしない。
- アプリケーションは原本をSeaweedFSの内部directoryやローカルmountから直接読まない。`put_blob`、`get_blob`、`head_blob`、`verify_blob` 相当のstorage interfaceとS3互換APIを通す。
- DBにローカル絶対パス、S3 endpoint、認証情報を保存しない。これはblob rowだけでなく、locator、run config、metadata、error textにも適用する。永続的なfile取得元が必要なら、運用者が `--source-uri` で環境非依存のlocatorを明示する。
- `public` 以外のraw artifactをpublic raw bucketへ関連付けない。同一SHAがすでにpublic bucketにあり、後から非public tierで投入された場合は、安全な移設手順なしに再利用しない。
- `sha256` はバイト列の同一性だけを表す。SHA、URL、タイトル、ファイル名、似た本文のいずれかだけで「同じ文書」と確定しない。
- source locatorとacquisition observationをblobから分離する。同じblobに複数の取得元・観測を記録できる状態を保つ。
- 永続化する時刻はtimezone-aware UTCとし、naive datetimeを使わない。
- placeholder、推測値、未確認のmount pointや容量を確定値として保存しない。未確認事項は明示的に未確認と記録する。

## セキュリティと運用

- secret、token、password、private key、実データをcommit、ログ出力、テストfixture化しない。`.env` と `.local/` はgit管理外とする。
- restricted、internal、ndaデータを外部LLMや未承認の外部サービスへ送信しない。テストには生成した小さなfixtureだけを使う。
- bucket名の `public` はアクセス区分であってanonymous write/readを意味しない。公開設定を自動で有効にしない。
- destructive command、既存データ削除、filesystem/partition/mount変更、portの外部公開、secret登録、本番投入、push、mergeを勝手に実行しない。対象を読み取り専用で確認し、必要な承認を得る。
- `docker compose down -v` を通常手順として案内しない。data rootを消す操作は明示的な復旧不能リスクとして扱う。
- LICENSE、第三者ロゴ・画像・商標上の関係、公式提携を独断で追加・表明しない。

## 変更時の品質基準

- 新機能とbug fixには、失敗条件を含む自動テストを追加する。外部Webサイトや実サービスをCIの前提にしない。
- schema、storage、access tier、ingest順序に触れる変更は、unit testだけでなく該当するintegration testを更新する。
- streaming境界を保ち、入力やS3 object全体をメモリへ読み込まない。最大サイズ、timeout、partial file cleanupを維持する。
- scratch fileは設定されたscratch rootだけに作り、成功・失敗の両方でcleanupする。絶対パスをDBへ漏らさない。
- commit前にリポジトリの一括quality gateを実行する。失敗を無視したり、checkを無効化して通したりしない。
- 変更はPhase 0の垂直スライスに必要な最小範囲に留め、将来用の空frameworkや未使用抽象化を大量に追加しない。
