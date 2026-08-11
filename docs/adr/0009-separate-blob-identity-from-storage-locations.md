# ADR-0009: blob identityと複数storage locationを分離する

- Status: Accepted
- Date: 2026-08-11

## Context

SHA-256が表すのは一意なバイト列であり、保存場所ではない。従来の `blobs` はbucket、object key、ETag、検証時刻を直接持っていたため、同一bytesをpublic/restrictedの双方へ保存できず、SeaweedFSとcloud、primaryとbackupを並行追跡できなかった。

同じbytesがNDL等の非公開取得元と公的Webの公開取得元から独立に観測されることは正常である。public copyの存在は、非公開取得元そのものを公開してよいことを意味しない。一方、restricted artifactが存在することだけを理由に、独立して公開済みの同一bytesまで非公開と確定してはならない。

## Decision

- `blobs` は `sha256`、実測size、detected media type、作成時刻だけを持つ。
- `storage_backends` はendpointやcredentialではなく、`local-seaweedfs`、`aws-s3-prod` 等の安定した論理名とbackend typeだけを持つ。
- 物理copyは `blob_locations` とし、blob、backend、bucket、content-addressed key、ETag、storage metadata、classification、state、作成・検証時刻を持つ。
- `(storage_backend_id, bucket, object_key)` を一意にし、同じbackend/bucket内の同一bytesは1copyへ収束させる。別bucketまたは別backendのcopyは正常な複数locationとして保持する。
- location stateは少なくともavailable、missing、corruptを区別する。成功したfull byte verificationだけが `last_verified_at` を更新する。
- location classificationはpublic、internal、restricted、ndaを持つ。同じ物理locationへより厳しいtierを記録した場合は安全側へ単調に引き上げ、暗黙にdowngradeしない。旧schemaは関連artifactの最も厳しいtierから安全側に移行し、artifactのないorphanだけをunknownとして人間のreconciliation対象とする。
- ingestはartifact tierに対応するbucketを毎回選ぶ。同じSHAが別bucketにあっても対象bucketのcopyをcreate-onlyで作成または検証し、blobだけを共有する。
- 成功観測はartifactに加えて、その取得で使用した `blob_location` も参照する。失敗観測だけはartifact/locationをNULLにできる。
- `oz blob verify` は現在設定されたbackend上の対象locationをcopyごとに検査し、そのlocationだけのstateと検証時刻を更新する。他backendのendpointやcredentialをDBから推測しない。
- endpoint、mountpoint、region、credentialは引き続き環境設定に置き、DBへ保存しない。

## Migration

既存schemaを適用済みのdatabaseを壊さないためAlembic revisionを追加する。既存 `blobs` のstorage列はdefault logical backendの `blob_locations` へ移し、blob本体から削除する。classificationは関連artifactの最大tierから移し、根拠のないbucket名推測は行わない。

## Consequences

- 同一PDFをpublic/restricted bucketの双方へ安全に保存できる。
- local、cloud、backupのcopyと検証状態を独立に追跡できる。
- provider固有ETagの変化はblob identityへ影響しない。
- location選択、doctor、verify、exportは1対1のblob/location前提を捨てる必要がある。
- copy作成は各object storeとPostgreSQL間の分散transactionにはならないため、orphan/missing copyの検出と再conciliationは引き続き必要である。
