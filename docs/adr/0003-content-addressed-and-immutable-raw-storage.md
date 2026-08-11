# ADR-0003: content-addressed keyとraw object不変性

- Status: Accepted
- Date: 2026-08-11
- Scope: OZ Kernel v0.1 / Phase 0

## Context

同じ原本bytesが、別URL、別file delivery、別runから繰り返し観測される。保存先をsource名やfile名から作ると、同一bytesの重複、rename、URL変化、unsafe character、path collisionが発生する。またraw objectを後から上書きできると、PostgreSQLに記録したhashとprovenanceが過去にさかのぼって偽になる。

## Decision

完全にstagingできたbytesのSHA-256を計算し、raw object keyを次の決定的形式にする。

```text
sha256/<digest[0:2]>/<digest[2:4]>/<64-character lowercase digest>
```

例: `sha256/4a/91/4a91...`

- SHA-256とsizeはsourceからscratchへstreamingする間に計算し、入力全体をメモリへ載せない。
- upload前にHEADする。keyが存在しなければcreate-if-absentで保存し、存在すればuploadを省略してsizeとOZのdigest metadataを検査する。
- 同じkeyでsizeまたはdigest metadataが一致しない場合は上書きせずhard failureとし、storage corruptionまたはhash collisionの調査対象にする。
- upload後にもHEADでsizeとmetadataを検査する。後日の `verify_blob` はS3 APIから全bytesを読み、SHA-256とsizeを再計算する。
- ETagはmultipart uploadやprovider実装でMD5/SHA-256ではないため、bytes identityの根拠にしない。
- rawを削除・上書きするmethodを通常のstorage interface、CLI、APIに実装しない。exportは既存destinationをdefaultで上書きしない。
- DBの `blobs.sha256` はuniqueとし、同じbytesの複数取得はblobを増やさず、source locatorとobservationを増やす。保存copyは `blob_locations` に分離し、同じSHAをaccess tier別bucketや複数backendへ意図的に複製できる。
- SHA-256一致はbyte identityだけを意味する。文書同一性、意味、正当性、版、真正性を自動的に確定しない。

Phase 0の不変性はapplication interfaceと運用規則で保証する。storage administratorのcredentialやfilesystem administratorまで完全に書込不能にするcompliance WORMはPhase 0の保証範囲外であり、credential分離、off-host backup、providerのobject lock等は運用環境で追加評価する。

## Consequences

### Positive

- 同じbytesは同じbackend/bucket/keyに収束し、source名に依存せずdeduplicateできる。異なるaccess tierまたはbackendへのcopyはsecurity/移行上必要な別locationとして追跡する。
- provenance rowと保存bytesの対応を再計算で監査できる。
- upload後にsourceが消えても、hashを指定してexport/verifyできる。

### Negative / trade-offs

- 内容が1byteでも変われば別blobとなり、意味的に同じ文書の版関係は表現しない。
- content-addressed objectには人間可読なfile名がない。名称はlocator/metadata側で扱う必要がある。
- unreferenced objectの自動削除はimmutabilityと衝突するため行わない。capacity監査と人間の承認を伴う将来の保守手順が必要になる。
- application-level immutabilityだけでは、root/operatorによる直接改変やdisk failureを防げない。verifyとbackupが必要である。

## Rejected alternatives

- **URLまたはfile名をkeyにする:** source変化とcollisionがbyte identityを壊す。
- **random UUIDをkeyにしてDBだけでdeduplicate:** DB lookup前提となり、orphanの採用とobject単体監査が難しくなる。
- **ETagをcontent hashにする:** providerとupload方式により意味が変わる。
