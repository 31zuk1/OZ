# OZ Kernel v0.1 architecture overview

## 目的と境界

OZ Kernel v0.1は、1つのローカルファイルまたは1つのURLから得た原本バイト列を不変保存し、その取得元、取得run、観測、hash、サイズ、S3上の保存先をPostgreSQLへ記録する最小基盤である。Phase 0で同一と判断するのはSHA-256が表すバイト列だけであり、「文書」の同一性や版関係は扱わない。

この境界より上のcrawler、OCR、Markdown変換、要約、embedding、document/person/organization/meetingモデル、entity resolution、API、MCP、Web UI、Graph、各種projection、認証、legacy importは実装対象外である。

## コンポーネント

```text
Typer CLI
  ├─ doctor / storage init
  ├─ ingest file / ingest url
  └─ blob verify / blob export
          │
          ├─ ingest service ── scratch directory
          │       │
          │       ├─ PostgreSQL repository ── PostgreSQL
          │       └─ storage interface ── S3-compatible API ── SeaweedFS
          │
          └─ configuration (environment / .env in local development)
```

アプリケーションがSeaweedFSのdata directoryを直接読むことはない。ローカルではSeaweedFSをS3互換実装として使うが、storage interfaceの外側を環境設定に閉じ込めるため、将来のAmazon S3、Cloudflare R2、Backblaze B2等への切替時もapplication codeを変更しない。

## 取り込みdata flow

1. CLIはtimezone-aware UTCの開始時刻を持つacquisition runを開始する。
2. file sourceまたは単一HTTP responseを、設定されたscratch directoryの一時ファイルへbounded streamingする。同時にSHA-256とbyte数を計算する。
3. 最大サイズ、HTTP status、timeout、media typeの最低限の整合性を検査する。URLの場合はresponse headersとredirect chainを観測情報として保持する。
4. digestから `sha256/<2>/<2>/<full SHA-256>` を作り、access tierからraw bucketとstorage classificationを決める。
5. storage interfaceで既存objectをHEADする。存在すればsizeと記録済みdigest metadataを検査してuploadを省略し、存在しなければcreate-if-absentとしてuploadして再度HEADする。
6. 1つのDB transactionでblob、logical storage backend、物理copyであるblob locationを再利用または作成し、artifact、source locator、locationを参照するobservationを記録してrunを成功にする。別の取得行為は、同じblobであっても別observationとして残す。
7. 成功・失敗を問わずscratch fileをcleanupする。失敗runには安全にsanitiseしたerrorを残し、ローカル絶対パスやsecretを保存しない。

object storeとPostgreSQL間に分散transactionはない。objectを先に確定し、DBを後からcommitすることで、upload失敗時にDBが存在しないobjectを正本として指すことを避ける。DB commit失敗後の未参照objectは削除せず、同じbytesの再投入で安全に採用する。詳細は [ADR-0005](../adr/0005-ingest-consistency-strategy.md) に記す。

### URL取得のnetwork境界

URL取得は初回URLとredirect先ごとにscheme・userinfoを検査し、OS resolverが返すA/AAAAをすべて評価する。loopback、private、link-local、multicast、unspecified、reserved、その他non-globalなaddress、IPv4-mapped IPv6内の同等addressが1つでも含まれれば、そのrequestを送らない。redirectはHTTP client任せにせず最大10 hopまで手動で追跡し、各hopをrequest前に再検証する。通常clientはenvironment proxyを使わず、接続後にtransportが示すpeer addressが事前DNS集合内であることも確認する。

httpx/TLSのhostname、SNI、certificate検証を維持するため、URL hostnameを事前解決したIPへ置換する方式は採用していない。このためDNS事前検査とhttpx自身の名前解決の間には小さなTOCTOUが残る。接続peer照合はrebindを検出してbody保存を拒否できるが、悪意あるDNSがraceに勝った場合のrequest送信自体を暗号学的に防ぐ完全なDNS pinningではない。将来custom transportを導入する場合もoriginal hostnameのSNI/certificate検証を失ってはならない。`OZ_HTTP_ALLOW_PRIVATE_NETWORKS_FOR_TESTS` はgenerated loopback fixture専用の明示的escape hatchであり、通常運用では必ずfalseにする。

## 永続data model

```text
blobs (one byte sequence)
  ├─ 1 ── * artifacts (role and access tier inside OZ)
  └─ 1 ── * blob_locations ── * ── 1 storage_backends
                │
                └─ acquisition_observations ── artifacts
                         ├─ * ── 1 source_locators
                         └─ * ── 1 acquisition_runs
```

- `blobs` はSHA-256で一意なバイト列、size、detected media typeだけを表し、保存先を持たない。
- `storage_backends` は `local-seaweedfs` や `aws-s3-prod` 等の論理名とbackend typeを表す。endpoint、mount、credentialは保存しない。
- `blob_locations` はbackend、bucket、object key、ETag、classification、available/missing/corrupt state、copy単位の検証時刻を表す。同じSHAに複数locationを持てる。
- `artifacts` はblobをOZ内でどのrole・access tierとして扱うかを表す。Phase 0のroleは `raw_source` だけである。
- `source_locators` はURL、file、manual、NDL delivery等の取得元を表す。URLは原文を保持しつつ、host小文字化、fragment除去、default port除去だけを行った保守的なnormalized URIを別に持つ。未知のquery parameterは削除も並べ替えもしない。
- `acquisition_runs` は1回の処理の開始、終了、状態、tool、設定の非secret部分、errorを表す。
- `acquisition_observations` は、あるrunであるlocatorからartifact/blobを観測し、成功時にどのstorage copyを使用したかを表すprovenance eventである。HTTP固有情報はURL取得時だけ入り、それ以外で架空の値を補わない。

全時刻はtimezone-aware UTCで保存する。DBにローカル絶対パス、S3 endpoint、mount point、credentialを保存しない。file入力の既定locatorは絶対PATHを永続化せず、再取得可能な環境非依存URIがある場合はoperatorが `--source-uri` で指定する。

## Storage namespaceとaccess tier

raw保存先の既定対応は次のとおりである。

| Access tier | Raw bucket |
| --- | --- |
| `public` | `oz-public-raw` |
| `internal` | `oz-restricted-raw` |
| `restricted` | `oz-restricted-raw` |
| `nda` | `oz-restricted-raw` |

`oz-derived` と `oz-exports` はrawとは別namespaceとして初期化するが、Phase 0 ingestの中心ではない。bucket名に `public` が含まれていても、anonymous accessを意味しない。

blobと保存copyは独立している。同じSHAをpublic sourceから取得すればpublic bucketのlocationを、internal/restricted/nda sourceから取得すればrestricted bucketのlocationを作成または検証する。このため同じbytesが両bucketに存在することは正常であり、blobは1行、artifact・observation・locationは区分ごとに保持される。public copyの存在だけで非公開source locatorやobservationを公開せず、restricted artifactの存在だけで独立したpublic bytesを非公開文書と確定しない。

## Storage interface

Phase 0のstorage境界は、少なくとも以下の操作に限定する。

- `put_blob`: 決定的keyへcreate-if-absentで保存する。既存objectは上書きしない。
- `get_blob`: streaming readerとして原本を返す。
- `head_blob`: objectの存在、size、ETag、metadataを取得する。
- `verify_blob`: S3 APIから全bytesをstreamingし、SHA-256とsizeをDB記録と比較する。

raw objectを削除する通常操作はinterfaceにもCLIにも置かない。さらに通常application credentialはDeleteObjectとpolicy変更を拒否され、bucket/IAM初期化だけが別admin credentialを使う。ETagはmultipartやproviderの実装で内容hashにならないため、同一性の判断には必ずSHA-256とsizeを使う。

## 障害と検出可能性

- download中断、最大サイズ超過、disk full: runを失敗として完了し、partial scratch fileをcleanupする。object/成功observationは作らない。
- S3 upload失敗: blob DB rowをcommitせず、失敗runを記録する。
- DB commit失敗: content-addressed objectが未参照で残り得る。削除せず再投入で採用する。
- object欠落・改変: `oz blob verify SHA256` がmissing、size不一致、digest不一致を失敗として返す。
- 同時投入: 決定的key、create-if-absent、upload後HEAD検証、DBのSHA-256 unique constraint/upsertで収束させる。取得行為ごとのobservationは失わない。
- process crash: OSの一時directory任せにせず、OZ専用scratch rootを使う。通常処理のfinally cleanupに加え、運用者が古い残骸を識別できる命名・所有権とする。`oz doctor` はrunning runとpartial fileの件数を警告するが、活動中fileとの誤認を避けるためPhase 0では自動削除しない。

`oz doctor` はconfiguration、PostgreSQL、Alembic head、unfinished run、S3 endpoint、必須bucket、scratch書込・残骸、data root容量、基本的なendpoint露出、およびDB/location/object/access-tier参照不整合を診断する。個別原本のend-to-end integrityは `oz blob verify` が現在設定backend上のcopyごとに担当する。1台のHDDにobjectが存在するだけではbackupではないことをdoctorと運用文書の両方で警告する。

## Deployment boundary

ComposeはPostgreSQLと単一node SeaweedFS S3 endpointを起動し、host portを原則 `127.0.0.1` にだけbindする。service間はCompose network上のservice名、hostからのCLIはloopback endpointを使う。object data root、PostgreSQL data root、scratch root、endpoint、region、credential、bucket名、HTTP制限は環境変数で切り替える。

開発時はrepository内のgit管理外 `.local/` を使える。`db4dd` では14.6 TiB HDDがroot filesystem、465.8 GiB SSDが未partition・未mountであることまでread-only確認済みであり、production directory作成やSSD初期化は未承認である。候補選定と確認手順は [db4dd storage layout](../operations/db4dd-storage-layout.md) に記す。
