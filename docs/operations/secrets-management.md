# Secrets management

## Secretと非secret設定

Phase 0で少なくとも次をsecretとして扱う。

- `DATABASE_URL` に含まれるpassword
- `S3_ACCESS_KEY_ID`（識別子だがcredential情報として保護する）
- `S3_SECRET_ACCESS_KEY`
- `S3_ADMIN_ACCESS_KEY_ID`
- `S3_ADMIN_SECRET_ACCESS_KEY`
- backup destination credential、encryption key、provider token

endpoint、region、bucket名、local data rootは通常secretではないが、内部host構成やmount情報として公開範囲を限定する。DBにendpoint、credential、local absolute pathを保存しない。

## Local development

- `.env.example` には動作形式が分かる非実credentialだけを置き、本番値や使い回しpasswordを入れない。
- 実値を置く `.env` とdiagnostic outputを置く `.local/` は `.gitignore` 対象とする。
- `.env` はownerだけが読めるpermissionを使い、共有chat、issue、commit、shell transcriptへ貼らない。
- test/CIは一時service専用のephemeral credentialを使い、実S3/DBや外部Webへ接続しない。
- restricted/internal/nda fixtureや本番bytesを外部LLMへ送らない。unit/integration testは生成した小さなdataだけを使う。

## Production injection

環境変数はsecret manager、systemd credential、Docker secret相当の承認済み仕組みからprocessへ注入する。平文 `.env` が暫定的に必要なら、git外の管理者限定path、最小permission、暗号化backup、rotation期限を定める。Compose commandやprocess argumentにpasswordを直接書かない。

application logとerror保存時は次をredactする。

- URL形式のDB password
- access/secret key、Authorization header、cookie、signed URL query
- local absolute source path
- response header中のauthentication/session情報

URL locatorは取得元の原文を保持するため、userinfoまたは既知の署名・token query名を含む入力URLは取得前に拒否する。通常queryは削除も並べ替えもしない。redirectによって後から現れた既知credential query値は、redirect/final URL evidenceと `Location` headerで値だけを `REDACTED` 化する。未知の名前でsecretを運ぶURLをCLIへ渡してはならず、その場合は安全なlocal deliveryとsecretを含まない `--source-uri` を使用する。

`oz doctor` は設定の存在と接続性を報告しても値そのものを表示しない。exceptionをそのままDBの `error_message` やCI artifactへ保存せずsanitiseする。

## Least privilege

- bucket/IAM初期化用admin credentialと通常runtime用application credentialを必ず分ける。`oz storage init` だけがadmin値を読み、doctor、ingest、verify、exportはapplication値だけを読む。
- runtimeは設定bucketへの必要なHead/List/Get/Putだけに限定し、rawのDelete、bucket削除、policy/ACL変更権限を付けない。local SeaweedFSでもapplication credentialのDeleteObject拒否をintegration testする。
- S3のPut権限は既存key更新も許し得るため、applicationのcreate-if-absent検査に加え、providerが対応するversioning、object lock、policy条件をdefence-in-depthとして評価する。
- PostgreSQL application roleをsuperuserにせず、migration用権限とruntime DML権限を分離する。本番で同一roleを使う必要がある場合は理由と期限を記録する。
- restricted rawのcredentialをpublic deliveryやCIと共有しない。
- human accountとservice accountを分離し、退職・role変更時に個別revokeできるようにする。

SeaweedFS local single-nodeではadmin identityをS3 gatewayへ注入し、`oz storage init` が別application identityとmanaged policyを作る。application secretをSeaweedFS containerへ渡さず、anonymous writeを有効にしない。SeaweedFS 4.41のIAMはconditional headerをpolicy conditionに使えないため、create-onlyはapplicationのconditional Putで、削除・policy mutation拒否はIAMで強制する。

## Rotation

1. 新credentialを最小権限で発行する。値をlog/commitしない。
2. stagingまたは非破壊のHead/Get/temporary Putで動作確認する。raw既存keyを試験上書きしない。
3. secret injection先を更新し、必要なservice/CLI processを再起動する。
4. `oz doctor`、bucket確認、sample verifyを行う。
5. 旧credentialの利用が止まったことをaudit logで確認してrevokeする。
6. rotation時刻、credential ID、確認者、結果だけをsecretを含まない運用記録へ残す。

## Suspected leak

secret漏洩の疑いがあれば、repositoryからfileを消すだけで解決としない。

1. credentialを直ちにdisable/revokeし、新credentialへrotationする。
2. provider/DB audit logで不正access、object write/delete、schema/data変更を確認する。
3. `oz blob verify` とbackup比較でraw integrityを検査する。
4. Git history、CI artifact、log、chat等のcopy範囲を特定し、承認されたincident手順で除去・保持判断を行う。
5. restricted/nda dataへのaccess可能性があればdata ownerとsecurity責任者へ連絡する。

history rewrite、remote force-push、log削除はdestructive operationであり、agentが独断で実行しない。
