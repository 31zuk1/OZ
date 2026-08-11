# Backup policy

## 原則

OZの復旧にはPostgreSQLのprovenanceとS3-compatible object bytesの両方が必要である。どちらか片方だけのbackupでは復旧完了にならない。

- PostgreSQLはsystem of recordであり、定期logical backupとrestore testを行う。
- raw objectはimmutable keyを維持したまま、別failure domainへ増分copyする。
- migration、Compose、application code、運用文書はGitで保全するが、Gitはdatabase/object backupの代替ではない。
- secretはobject/DB backupと別の承認済みsecret管理手段で保全する。backup archiveへ平文 `.env` を混ぜない。
- backupは作成成功だけでなく、checksum確認と隔離環境へのrestore drillが成功して初めて利用可能と判断する。
- 14TB HDD 1台、同じhostの別directory、同じdisk上のsnapshotだけをbackupと呼ばない。

## Production開始前に決める項目

Phase 0実装時点では、実データ量、更新頻度、許容停止時間、off-site destinationが未確認である。次は推測値で埋めず、運用責任者がproduction ingest前に決定して記録する。

- RPO（失ってよい最大時間）とRTO（復旧に使える最大時間）
- PostgreSQL dumpの頻度、保持世代、暗号化、保存先
- object copyの頻度、帯域制限、保持/versioning/object-lock方針
- on-site別diskとoff-site copyの組合せ
- backup job/容量/失敗alertの通知先と担当者
- restore drillの頻度、検証項目、証跡保管先
- nda/restricted dataを置ける地域、契約、暗号化、access policy

これらが未決定の間は「backup済み」「production ready」と報告しない。

## Backup対象

| 対象 | 最低限保全するもの | 注意点 |
| --- | --- | --- |
| PostgreSQL | 全schema、data、Alembic revision、必要なrole定義 | live data directoryの単純copyで代用しない |
| `oz-public-raw` | key、bytes、必要なuser metadata | `public` はanonymous ACLを意味しない |
| `oz-restricted-raw` | key、bytes、metadata、厳格なaccess control | public destination/policyへcopyしない |
| `oz-derived`, `oz-exports` | 復旧要件に応じたbytes/metadata | rawと同じ保護が必要か運用前に分類する |
| Configuration | secretを除くeffective設定、version、Compose、migration | endpoint/mountの運用値はgit管理外に記録 |
| Secrets | DB/S3 credentialの復旧手段 | data backupと分離し、平文commitしない |

## 整合したbackup cycle

S3とPostgreSQLに共通snapshotはない。rawがimmutableであることを利用し、可能なら短いingest停止windowで次を行う。

1. 新しいingest開始を止め、実行中runが完了または安全に失敗したことを確認する。
2. 4 bucketをS3 API経由で別failure domainへcopyする。destinationの既存keyを削除せず、同一key不一致をerrorにする。
3. PostgreSQL logical dumpを取得し、dump file自体のcryptographic checksumを記録する。
4. objectのdelta copyをもう一度行い、DB dump時点までに参照されたobjectをdestinationへ揃える。
5. backup manifestにUTC時刻、source/destination、bucketごとのobject count/bytes、DB dump checksum、Alembic revision、tool version、errorを記録する。credentialは含めない。
6. destinationのobject count/sizeだけで完了とせず、keyから期待SHA-256を抽出してbytesを再hashする。運用開始時とmigration時はfull verificationを優先し、規模によりsampleへ変更する場合はrisk acceptanceを記録する。
7. ingestを再開し、次回差分copyで停止window後のobjectを保全する。

copy toolはS3 APIを使い、SeaweedFS内部directory layoutへ依存しない。`sync --delete` のようにdestinationからobjectを消すoptionを通常jobへ入れない。raw keyの既存destination bytesが異なる場合は上書きせずbackupを失敗させる。

## Monitoringとfailure handling

- job終了code、stderr、処理object数、転送bytes、所要時間、残容量を監視する。
- 前回成功からRPOを超えたらalertにする。alert閾値はRPO決定後に設定する。
- failed backupを新しい成功としてmarkせず、最後に検証済みの世代を保持する。
- backup先credentialの失効、quota、retention lock、encryption key復旧性も定期確認する。
- source corruptionをbackupへ伝播しないため、versioning/immutabilityと複数世代を検討する。単一mirrorは誤操作やcorruptionを複製し得る。

## Restore acceptance

隔離環境で次が確認できるまでrestore drillを成功としない。

- PostgreSQL dumpを新しい空DBへerrorなくrestoreできる。
- Alembic revisionがapplicationの期待と一致する。
- DBのblob/artifact/locator/run/observation件数とconstraintが妥当である。
- backup object endpointへ向けた `oz doctor` が接続・bucketを確認できる。
- 選んだblobだけでなく、policyで決めたsample/full setの `oz blob verify` がsize/hash一致になる。
- restricted bucketがpublic ACLやanonymous writeを持たない。
- 復旧所要時間がRTO内である。超えた場合は手順・帯域・backup方式を見直す。
