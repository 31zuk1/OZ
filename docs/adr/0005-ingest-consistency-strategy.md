# ADR-0005: scratch-first ingestと修復可能な整合性戦略

- Status: Accepted
- Date: 2026-08-11
- Scope: OZ Kernel v0.1 / Phase 0

## Context

1回のingestは、source read、scratch write、S3-compatible object write、複数のPostgreSQL rowをまたぐ。PostgreSQLとS3に共通のdistributed transactionはない。download中断、size超過、disk full、upload失敗、DB commit失敗、process crash、同時に同じbytesを投入するraceを完全に消すことはできない。

原本を失わず、rawを上書き・削除せず、不整合を検出して安全にretryできる順序が必要である。

## Decision

### Processing order

1. PostgreSQLにacquisition runを `running` として開始し、tool名/versionとsecret・絶対pathを除いたeffective configを記録する。
2. source locatorを保守的に作成または再利用する。URL原文は保持するが、file入力のlocal absolute pathは保存しない。
3. sourceをOZ専用scratch rootの一時fileへbounded streamingし、同時にSHA-256とsizeを計算する。URLではtimeout、redirect上限、最大bytesを強制し、status、headers、redirect chainを収集する。
4. completeなstagingだけをmedia type検査へ進める。partial fileをobject storeへ送らない。
5. access tierから対象bucketを選び、content-addressed keyをHEADする。既存ならsize/digest metadataを検証してuploadを省略し、未存在ならcreate-if-absentでuploadして再HEADする。同じSHAが別tier/backendにあっても、その対象へ必要なcopyを作る。
6. 1つのPostgreSQL transactionでblob、storage backend、blob locationをupsertし、artifactと成功observationをそのlocationへ結び、runを `succeeded` にする。SHA-256 unique constraintのraceではwinnerのblobを読み直して整合性を比較する。各取得runのobservationは別eventとして残す。
7. どの段階で失敗してもrunを `failed` として完了し、利用可能なlocator/HTTP観測情報とsanitiseしたerrorを記録する。完全なblobが得られなかった失敗observationではartifact参照を持たないことを許容する。成功observationではartifactを必須とする。
8. `finally` 相当でscratch fileをcleanupする。cleanup自体の失敗はログとdoctor対象にし、元のingest errorを隠さない。

URLの `Content-Length` は事前拒否の補助に使うが信用せず、実際にstreamしたbyte数で上限を強制する。`Content-Type` もprovenanceとして保持できるが盲信せず、最低限のbyte inspectionとoperator指定を優先順位付きで扱う。

SSRF境界として、初回および手動redirectの各request前にhostnameのA/AAAAをすべて解決し、1件でもnon-global addressがあれば拒否する。通常HTTP clientはenvironment proxyを無効にし、transportが公開する接続peerを事前DNS集合と照合する。TLS SNI/certificateを壊すURLのIP置換は行わないためDNS preflightと実接続の間のraceは完全には消えず、peer照合はrequest後の検出である。このresidual riskは受容し、loopback取得を許す設定はgenerated integration fixtureだけに明示適用する。

source URL原文を保持する要件とcredential非保存を両立するため、userinfoまたは既知の署名・token queryを含む入力URLは拒否する。受理した通常queryは削除・並べ替えず原文を保持する。redirectで後から現れた既知credential queryは取得には使用するが、redirect chain、final URL、`Location` response headerでは値をredactする。認証・session系response headerも観測JSONへ保存しない。

### Failure outcomes

| Failure point | Allowed durable state | Recovery / detection |
| --- | --- | --- |
| source read / download / scratch | failed run、任意の失敗observation。raw objectとblob rowはない | source修復後に新runとしてretry。partial scratchをcleanup |
| S3 upload前/中 | failed run。complete objectを前提とするblob rowはない | HEADで不存在/不一致を確認しretry |
| S3 upload成功後、DB commit前 | content-addressed unreferenced objectが残り得る | 削除しない。同じbytesのretryがHEADで検証してadopt |
| DB locationあり、objectが欠落/改変 | DBは正本だがexternal copyが不整合 | `oz blob verify` がmissing/size/digest mismatchを返しlocation stateを更新する。backupから同一keyへ管理者が復旧 |
| 同一bytesの同時ingest | 同一bucket/keyへの競合、SHA unique競合 | conditional create、post-HEAD、unique/upsertで1 blobへ収束。observationはrunごとに保持 |
| process crash | `running` run、scratch残骸、またはunreferenced object | doctor/運用監査でstale runとscratchを検出。活動中fileと区別できない残骸を自動削除しない |

### Non-destructive reconciliation

- 通常のretryは同じdeterministic keyをHEADし、size/digestが一致すれば再uploadせずDB recordを完成させる。
- 既存objectのmetadata/sizeが期待値と異なる場合は上書きで「修復」せず、hard failureとして管理者へ報告する。
- `oz blob verify` はDB記録からactive backendの全locationを引き、copyごとにS3 APIで再hashして検証時刻とstateを更新する。local volume directoryを直接検査しない。
- Phase 0はorphan objectの自動削除を行わない。object listとDBの全差分監査や承認付きgarbage collectionは別Phaseの設計課題とする。
- `oz doctor` はservice/migration/bucket/scratch/capacityの健全性を検査し、stale runや参照objectの存在検査を実装できる範囲で報告する。個別bytesの完全検証は `oz blob verify` の責務とする。

### Idempotency and observations

同じbytesの同一backend/bucketへの再投入はstorage locationとblobについてidempotentだが、別tier/backendへの投入は別locationを作る。取得行為そのものは消さず、各実行を別acquisition run/observationとして記録する。`--idempotency-key` を実装する場合も、client retryを同じrunに収束させる用途に限定し、異なる時刻・sourceの実観測を勝手にdeduplicateしない。

## Consequences

### Positive

- partial bytesをrawとして確定せず、upload失敗時にDBが存在しないobjectを成功扱いしにくい。
- DB commit失敗後もrawを削除せず、安全なretryで収束できる。
- observationを取得行為として保持しつつ、blob/objectの重複を避けられる。

### Negative / trade-offs

- upload成功・DB失敗ではunreferenced objectが残り、capacityを消費する。
- raw objectとDBの完全なatomicityはなく、verify、backup、運用監査が必要である。
- scratchには一時的に原本size分の空き容量が必要であり、capacity checkと最大download sizeの設定が必要になる。
- stale run/scratchを機械的に削除すると活動中processを壊すため、Phase 0では保守的な報告を優先する。
- exportはscratchで全bytesを検証してから、既存destinationを上書きせず最終fileを排他的に作る。通常errorでは途中fileを除去するが、final copy中のprocess/host crashでは不完全なexport先が残り得る。raw objectは変化しないため、operatorがdestinationをhash確認してから必要なら明示的に除去し再実行する。

## Rejected alternatives

- **downloadからS3へ直接streamしながらhash:** 最終digest keyが先に決まらず、partial upload cleanupと上限超過時の扱いが複雑になる。
- **DB rowを成功commitしてからupload:** upload失敗時に、正本が存在しないraw objectを指す。
- **DB失敗時にupload済みrawを削除:** raw immutabilityに反し、race中の別runが採用したobjectを消す危険がある。
- **全体をメモリへ読み込む:** 大きな公文書を扱う前提と最大resident memory要件に反する。
