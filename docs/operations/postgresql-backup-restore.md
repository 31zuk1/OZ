# PostgreSQL backup and restore

## Scope

Phase 0のbaselineはPostgreSQLのlogical backupである。Point-in-time recoveryに必要なWAL archive、physical replication、managed PostgreSQL固有snapshotは、本番RPO/RTOとstorageを確認して別途設計する。running data directoryを `cp`、`rsync`、filesystem backupだけでcopyして正常backupと見なさない。

以下の例はCompose service名が `postgres` であることを前提にする。backup先path、database名、UTC timestampは管理者が確認した値に置き換える。例の `oz-postgres-YYYYMMDDTHHMMSSZ.dump` は実在file名ではない。

## Logical backup

1. backup destinationがrepository、single HDD、PostgreSQL data rootとは別failure domainであり、十分な空き容量とprivate permissionを持つことを確認する。
2. 必要ならingest停止windowを開始する。PostgreSQLのlogical dump自体はconsistent snapshotを取るが、object copyとの整合には [backup policy](backup-policy.md) の順序を使う。
3. shell historyやcommand lineへpasswordを書かず、container内の既存environment/authenticationを使ってcustom-format dumpを標準出力へ送る。

```bash
umask 077
docker compose exec -T postgres sh -c \
  'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl' \
  > /<approved-secure-backup-root>/oz-postgres-YYYYMMDDTHHMMSSZ.dump
```

4. commandの終了codeが0であることを確認し、dump catalogを読む。

```bash
docker compose exec -T postgres pg_restore --list \
  < /<approved-secure-backup-root>/oz-postgres-YYYYMMDDTHHMMSSZ.dump
```

5. OSで利用可能な承認済みSHA-256 toolを使い、dump fileのSHA-256、size、作成UTC時刻、Alembic revision、PostgreSQL major versionをbackup manifestへ記録する。credentialとDATABASE_URLは記録しない。

role/global objectを別途dumpする場合、password hash等のsecretを含み得るため暗号化・access制御された保管先を使う。Phase 0のapplication roleをsecret manager/IaCから再作成できるなら、その復旧手順を優先する。

## Restore drill

restore testはproduction DBを上書きせず、新しい空の隔離DBへ行う。次の `oz_restore_validation` は、人間がproduction database名と異なることを確認したtest用の明示名である。

```bash
docker compose exec -T postgres sh -c \
  'exec createdb -U "$POSTGRES_USER" oz_restore_validation'

docker compose exec -T postgres sh -c \
  'exec pg_restore -U "$POSTGRES_USER" -d oz_restore_validation --exit-on-error --no-owner --no-acl' \
  < /<approved-secure-backup-root>/oz-postgres-YYYYMMDDTHHMMSSZ.dump
```

`--clean`、`--create`、production databaseへのrestoreは通常のdrillで使わない。すでに同名test DBがある場合は自動dropせず、exact targetと保持すべきdataを確認する。

restore後は、隔離DBを指す一時的な `DATABASE_URL` をsecret-safeに設定して次を確認する。

- `alembic current` がdump manifestのrevisionと一致する。
- `alembic upgrade head` が必要かどうかをapplication versionとの組合せで判断する。勝手にproduction schemaへ適用しない。
- 主要tableのrow count、foreign key、SHA-256 unique、size非負constraintが保たれている。
- 対応するobject backup endpointを使って `oz doctor` と選定した `oz blob verify` が成功する。
- UTC timestamp、JSON metadata、non-ASCII URIが失われていない。

test DBの削除はrestore証跡を保存し、対象名を再確認し、管理者承認を得た後に行う。この文書は自動drop commandを提供しない。

## Production recovery outline

1. incident中の新規ingestを止め、source DB/object store/backupをread-onlyに保全する。
2. 復旧pointと対応するDB dump、object backup、application/migration versionをmanifestから選ぶ。
3. 新しいPostgreSQL instanceとS3-compatible destinationへrestoreし、元dataを直接上書きしない。
4. schema/row count/constraintとobject hashを隔離環境で検証する。
5. endpoint、bucket mapping、DATABASE_URLをreviewし、credentialをrotationした上でcutoverする。
6. `oz doctor`、sample/full `oz blob verify`、sample exportのSHA-256一致を確認する。
7. 旧環境はretention/incident policyが許可するまで削除しない。

## Limitations

- logical dumpだけでは、最後のdump以降のDB変更を復元できない。必要RPOが短ければWAL archive/PITRを別途実装する。
- DB dumpが成功してもobject backupが不足すれば、blob locationがmissing objectを指す。backendごとのlocation manifestとbackup cycleを一組として扱う。
- database restoreだけではS3 credential、bucket policy、endpoint TLS、host mountを復元しない。secrets/configuration runbookも必要である。
