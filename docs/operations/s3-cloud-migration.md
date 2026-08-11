# S3-compatible cloud migration

## Goal and boundary

SeaweedFSからAmazon S3、Cloudflare R2、Backblaze B2等へ移行するとき、OZ application codeとcontent-addressed object keyを変更しない。移行するのはbytes/metadata、bucket policy、credential、environment configuration、および物理bucket名が変わる場合の管理されたDB dataである。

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

## Bucket mapping caveat

`blobs.bucket` には実際のbucket名が保存されている。環境変数 `S3_BUCKET_*` だけを変更しても、既存rowのbucket名は変わらない。

可能ならdestinationでもDB記録と同じbucket名を使う。providerのglobal naming制約等で同じ名前を使えない場合は、次が必要になる。

1. source bucketから新しい物理bucketへの明示mappingをreviewする。
2. 全objectを新bucketへcopyし、bytesとmetadataを検証する。
3. ingestを止めたcutover transactionで、対象 `blobs.bucket` をold→newへ更新する管理data migrationを用意する。
4. row数、許可されたmapping以外が変わっていないこと、rollback SQL/backupがあることをreviewする。

これはschema変更ではないがprovenanceの保存先を変更する重要操作である。ad-hocな手作業やapplication起動時の自動更新にせず、version管理されたscript/ADRとbackupを要求する。raw bytesやobject keyは変更しない。

## Migration procedure

1. **Staging compatibility test:** 生成した非機密fixtureで `oz storage init`（または管理者によるbucket作成）、ingest、duplicate ingest、同一bytesの並行ingest、HEAD、export、verifyをdestination上で試す。並行ingestは1object/1blobへ収束し、upload winnerが1つだけであることをprovider version inventoryも含めて確認する。bucket作成権限をruntimeへ恒久付与する必要はない。
2. **Destination provisioning:** access tierに対応した4 bucket、encryption、versioning/retention、logging、private network/TLS、least-privilege policyを用意する。restricted rawをpublic policyへ置かない。
3. **Initial copy:** S3 API対応toolで全keyと必要なuser metadataをcopyする。SeaweedFSの内部volume directoryを直接読まない。destination既存keyの不一致は上書きせず停止する。削除同期optionを使わない。
4. **Initial verification:** bucket/key inventory、size、user metadataを比較し、content-addressed keyが示すSHA-256をdestination bytesから再計算する。multipart ETagが変化しても、それだけで失敗としない。
5. **Catch-up:** source側ingestを継続する場合は増分copyを繰り返す。copy中もrawを削除しない。
6. **Quiesce:** cutover windowで新規ingestを止め、実行中runを収束させ、最終delta copyを行う。
7. **Database mapping:** bucket名が変わる場合のみ、検証済みの管理data migrationを1 transactionで適用する。同じ名前ならDB rowを変更しない。
8. **Configuration switch:** `S3_ENDPOINT_URL`、`S3_REGION`、`S3_ACCESS_KEY_ID`、`S3_SECRET_ACCESS_KEY`、`S3_FORCE_PATH_STYLE`、必要なら `S3_BUCKET_*` をdestination値へ切り替える。secretをcommand line、log、Gitへ出さない。
9. **Acceptance:** destinationに対する `oz doctor`、全bucket確認、選定したfull/sample `oz blob verify`、sample exportのSHA-256一致、duplicate ingestのupload回避を確認する。
10. **Resume and observe:** ingestを再開し、error、latency、request rate、cost、capacityを監視する。

copy toolの具体的commandは、選定providerとtool versionでdry-run/immutable semanticsを確認してから運用runbookへ追加する。曖昧なsource/destination、wildcard、`--delete`、既存key上書きを含むcommandをproductionで実行しない。

## Rollback

- source SeaweedFSとbackupをcutover後もread-only相当で保持し、自動削除しない。
- 新destinationへのwrite開始後にsourceへ戻す場合、両者の差分とDB bucket mappingを先にinventory化する。片方向copyを推測で実行しない。
- bucket名をdata migrationした場合は、事前backupとreview済みreverse mappingでDBを戻し、source objectが全て存在・一致することを確認する。
- rollback後も `oz doctor`、verify、exportで検証する。

source削除、credential revoke、contract解約はmigration acceptance、保持期間、backup/restore drill、人間の明示承認が完了した後の別作業とする。Phase 0の通常CLIはraw削除機能を持たない。
