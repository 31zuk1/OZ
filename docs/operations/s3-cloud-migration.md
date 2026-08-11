# S3-compatible cloud migration

## Goal and boundary

SeaweedFSからAmazon S3、Cloudflare R2、Backblaze B2等へ移行するとき、OZ application codeとcontent-addressed object keyを変更しない。blob identityも書き換えず、destinationを新しい `storage_backend` と `blob_location` として追加する。source locationはcutover後も削除・上書きしない。

S3-compatible provider間には差がある。移行前にpath-style、region、TLS endpoint、conditional put、multipart、user metadata、bucket naming、encryption、versioning/retention、rate/size limitをstagingで検証する。ETag一致をmigration acceptanceに使わない。

OZのcreate-only contractは `PutObject` の `If-None-Match: *` が既存keyを置換せず412/409相当で拒否されることを要求する。Amazon S3とCloudflare R2はこのconditional writeを公式資料で明記している。2026-08-11時点のBackblaze B2公式S3 Put Object資料は `If-None-Match` をsupported headerとして明記していないため、B2は候補ではあるが事前承認済みdestinationではない。stagingで同時putを含むcreate-only挙動を実証できないproviderへはcutoverしない。headerを無視するprovider向けにconditionalを外す変更はraw immutabilityを弱めるため、単なる環境切替として扱わない。

公式参照:

- [Amazon S3 PutObject conditional request](https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html)
- [Cloudflare R2 S3 API compatibility](https://developers.cloudflare.com/r2/api/s3/api/)
- [Backblaze B2 S3 Put Object](https://www.backblaze.com/apidocs/s3-put-object)

## Preconditions

- 最新の検証済みPostgreSQL backupとsource object backupがある。
- sourceの4 bucket、object count、total bytes、DBに記録されたbucket/key/digest/sizeをinventory化している。
- destinationのdata location、契約、encryption、retention、egress、restricted/nda dataの取扱いをownerが承認している。
- anonymous writeが無効で、public raw bucketも自動public ACLになっていない。
- runtime credential、migration credential、bucket administration credentialを可能な範囲で分離している。
- destination capacity、quota、request rate、migration期間を見積もっている。

## Backend and bucket mapping

`blobs` は保存先を持たず、実際のbackend/bucket/keyは `blob_locations` に保存される。環境変数 `OZ_STORAGE_BACKEND_NAME` と `S3_BUCKET_*` だけを変更しても、copyが作成済みであることにはならない。

destinationでは新しい安定したlogical backend名を決める。同じ名前を別endpointへ使い回すとsource/destination copyを区別できない。bucket名はprovider制約に合わせて変えられるが、次が必要になる。

1. source backend/bucketからdestination backend/bucketへの明示mappingをreviewする。
2. 全objectをcreate-onlyでcopyし、bytesとmetadataを検証する。
3. destinationの `storage_backends` と、検証済みcopyごとの `blob_locations` を追加する。source locationをUPDATEで置換しない。
4. source/destinationのblob SHA集合、location数、classification、stateが期待どおりであることをreviewする。

これはschema変更ではないがprovenanceの保存copyを増やす重要操作である。ad-hocな手作業やapplication起動時の自動更新にせず、version管理されたscript/ADRとbackupを要求する。raw bytesやobject keyは変更しない。

## Migration procedure

1. **Staging compatibility test:** 生成した非機密fixtureで `oz storage init`（または管理者によるbucket作成）、ingest、duplicate ingest、同一bytesの並行ingest、HEAD、export、verifyをdestination上で試す。並行ingestは同じbackend/bucketで1object/1locationへ収束し、upload winnerが1つだけであることをprovider version inventoryも含めて確認する。bucket作成権限をapplicationへ恒久付与しない。
2. **Destination provisioning:** access tierに対応した4 bucket、encryption、versioning/retention、logging、private network/TLSを用意する。admin credentialと、DeleteObject/policy変更を拒否するapplication credentialを分離し、restricted rawをpublic policyへ置かない。
3. **Initial copy:** S3 API対応toolで全keyと必要なuser metadataをcopyする。SeaweedFSの内部volume directoryを直接読まない。destination既存keyの不一致は上書きせず停止する。削除同期optionを使わない。
4. **Initial verification:** bucket/key inventory、size、user metadataを比較し、content-addressed keyが示すSHA-256をdestination bytesから再計算する。multipart ETagが変化しても、それだけで失敗としない。
5. **Catch-up:** source側ingestを継続する場合は増分copyを繰り返す。copy中もrawを削除しない。
6. **Quiesce:** cutover windowで新規ingestを止め、実行中runを収束させ、最終delta copyを行う。
7. **Database location registration:** destination backend rowと、full verification済みobjectごとのlocation rowをtransactionalな管理toolで追加する。source locationはavailableのまま保持する。
8. **Configuration switch:** `OZ_STORAGE_BACKEND_NAME`、`S3_ENDPOINT_URL`、`S3_REGION`、application/admin credential、`S3_FORCE_PATH_STYLE`、必要なら `S3_BUCKET_*` をdestination値へ切り替える。secretをcommand line、log、Gitへ出さない。
9. **Acceptance:** destinationに対する `oz doctor`、全bucket確認、application credentialのDelete拒否、選定したfull/sample `oz blob verify`、sample exportのSHA-256一致、duplicate ingestのupload回避を確認する。
10. **Resume and observe:** ingestを再開し、error、latency、request rate、cost、capacityを監視する。

copy toolの具体的commandは、選定providerとtool versionでdry-run/immutable semanticsを確認してから運用runbookへ追加する。曖昧なsource/destination、wildcard、`--delete`、既存key上書きを含むcommandをproductionで実行しない。

## Rollback

- source SeaweedFSとbackupをcutover後もread-only相当で保持し、自動削除しない。
- 新destinationへのwrite開始後にsourceへ戻す場合、両backendのlocation差分を先にinventory化する。片方向copyを推測で実行しない。
- application設定をsource backendへ戻し、source locationが全て存在・一致することを確認する。destination locationはprovenanceとして保持し、rollbackのために削除しない。
- rollback後も `oz doctor`、verify、exportで検証する。

source削除、credential revoke、contract解約はmigration acceptance、保持期間、backup/restore drill、人間の明示承認が完了した後の別作業とする。Phase 0の通常CLIはraw削除機能を持たない。
