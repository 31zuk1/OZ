# db4dd storage layout

## 現在確認できていること

2026-08-11にSSH経由のread-only preflightを実際の `db4dd` で実行した。format、partition、mount、既存data、sudo、serviceの変更は行っていない。詳細な観測結果はgit管理外の `.local/reports/preflight.md` にある。

| 用途候補 | device | 観測結果 | 判断 |
|---|---|---|---|
| raw object | `/dev/sda2` | TOSHIBA MG08ACA16TE、14.6 TiB SATA HDD、ext4、UUID `ba06b83d-9916-4ea9-be65-e61f24d4c2f4`、`/` にmount、約13.7 TiB空き | 容量上の候補。ただしOS/rootと同じfilesystemであり、容量枯渇の影響分離がない |
| PostgreSQL | `/dev/sdb` | Crucial CT500MX500SSD1、465.8 GiB SATA SSD、partition/filesystem/UUID/mountpointなし | 性能上の候補。使用には明示承認したpartition/format/mount作業が必要 |
| scratch | `/dev/sda2` または将来確認する別領域 | `/tmp` はtmpfs約31 GiB | 大きなdownloadには `/tmp` を使わず、容量limitを設けた専用directoryを選ぶ |

`smartctl` は未導入だったためSMART情報は取得していない。Docker Engine、Docker Compose、既存OZ、production `.env` も存在しなかった。sourceはsecretなしで `/home/mizuki/OZ` へstage済みで、user領域のpin済みuvとCPython 3.12環境までは構築済みである。Docker導入、SSD初期化、production secret、data root、service起動は未実施である。

## 再確認に使うread-only command

配置変更前と定期監査時には次を読み取り専用で再実行する。出力にserial number等の公開不要情報が含まれる場合は、repositoryへcommitせず管理者用記録に保管する。

```bash
hostname
uname -a
lsblk -o NAME,SIZE,FSTYPE,UUID,MOUNTPOINTS,MODEL
lsblk -d -o NAME,SIZE,ROTA,TRAN,MODEL,SERIAL
findmnt -o TARGET,SOURCE,FSTYPE,OPTIONS,AVAIL,USE%
df -hT
```

`smartctl` がすでに存在する場合だけ、scan結果で特定したexact deviceに対してread-only情報を取る。device名を推測しない。

```bash
command -v smartctl
sudo smartctl --scan-open
sudo smartctl -a /dev/<scanで確認したcandidate-hdd>
sudo smartctl -a /dev/<scanで確認したcandidate-ssd-or-nvme>
```

この確認では `mkfs`、`fdisk`、`parted`、`wipefs`、filesystem resize、mount/umount、`/etc/fstab` 編集、SMART self-test、file移動・削除を行わない。既存mountの変更やdirectory作成にsudoが必要なら、候補選定後に別途exact pathとownerをreviewして承認を得る。

## 候補選定条件

### `OZ_OBJECT_DATA_ROOT` — raw object中心

約14TB HDDと思われるfilesystemのうち、次を満たす既存mountを候補にする。

- `lsblk` のsize、model、transportと `findmnt` のsourceが対応し、管理者が対象diskを確認できる。
- filesystemとmountが安定しており、UUID等でdevice identityを追跡できる。現在のmount設定をこの作業で変更しない。
- 既存dataの用途と競合せず、raw corpusの見積り、SeaweedFS metadata、成長分、backup/copy作業分を含むfree-space headroomがある。
- read-onlyでなく、Docker/SeaweedFSを実行する専用userから必要な範囲だけ書込可能にできる。
- SMART/OS logに未解決のmedia error、reallocated/pending sector、I/O error等がない。健康判定は数値だけで自動確定せず管理者が行う。
- root filesystem、removable一時mount、既存業務data directoryを無断で流用しない。

`/dev/sda2` の既存root filesystemが承認された場合のproduction directoryは、home直下ではなく専用service pathを管理者が作成し、容量監視を付ける。次は候補であり、directoryはまだ存在しない。

```dotenv
OZ_OBJECT_DATA_ROOT=/srv/oz/object-data
```

SeaweedFSが使うsubdirectoryはCompose定義の配下に閉じ込める。applicationはこのpathをDBへ保存せず、S3 API経由のbucket/object keyだけを扱う。

### `OZ_POSTGRES_DATA_ROOT` — PostgreSQL

SSD/NVMeと思われるfilesystemのうち、次を満たす既存mountを候補にする。

- `ROTA`、transport、modelと管理者のhardware inventoryからSSD/NVMeと確認できる。
- PostgreSQL database、index、WAL、vacuum、一時処理、upgrade/restore検証に必要な容量とheadroomがある。
- filesystemがdurable writeを提供し、unsafeなwrite cacheやfsync無効化を前提にしない。
- I/O contentionが大きい別workloadと無断で共用せず、free spaceとlatencyを監視できる。
- backup先とは別failure domainである。SSDに置くこと自体はbackupにならない。

`/dev/sdb` は未初期化なので、mountpointを確定するまで `OZ_POSTGRES_DATA_ROOT` を設定しない。たとえば `/srv/oz/postgres-data` を同じHDD上に先行作成すると、SSDを選んだ意味が失われ、後の停止移行が必要になる。production ingest開始前にSSDの既存data/signature確認、partition table、filesystem、mount options、UUIDによる永続mount、owner/modeを人間がreviewする。

running PostgreSQL data directoryを通常のfile copyだけでbackupしない。backup/restoreは [PostgreSQL backup and restore](postgresql-backup-restore.md) に従う。

### `OZ_SCRATCH_ROOT` — 一時staging

scratchは成功・失敗後にcleanupされる一時領域であり、object storeへ保存しない。

- 同時ingest数 × `OZ_MAX_DOWNLOAD_BYTES` と運用headroomを満たすfilesystemを選ぶ。
- disk fullがPostgreSQLを停止させないよう、可能ならPostgreSQL data rootと容量failureを分離する。
- 原本のaccess tierにかかわらずprivate dataを含み得るため、専用directory、限定owner/mode、backup対象外を基本とする。
- reboot時cleanupに依存せず、applicationが正常系・異常系でcleanupする。stale fileを消すときは活動中processと区別し、ageだけで無断削除しない。

```dotenv
OZ_SCRATCH_ROOT=/srv/oz/scratch
```

これも `/dev/sda2` 上の候補であり、directoryは未作成である。PostgreSQLと別filesystemになるようSSDをscratchへ流用してはいけない。まずPostgreSQL容量を確保し、その後の空き容量と同時ingest上限から配置を決める。

## 配置決定前の確認記録

production設定を作る前に、管理者は少なくとも次をgit管理外の運用記録へ残す。

- device、model、size、UUID、filesystem、mount point
- 選択時のfree spaceと既存用途
- object/PostgreSQL/scratch directoryのownerとmode
- SMART/OS health確認日時と確認者
- backup先のdevice/providerとfailure domain
- capacity alert閾値、RPO/RTO、restore drill責任者

## Single-HDD risk

14TB HDDが1台だけなら、SeaweedFSが正常稼働していてもdisk故障、controller故障、host障害、誤操作、盗難、災害で全rawを失うsingle point of failureである。同じHDD内の別directory、同じhost内の別container、RAIDでない単一volume上のcopyはbackupではない。

production ingestを開始する前に、少なくとも別physical diskまたはoff-host S3-compatible destinationへのcopyと、[backup policy](backup-policy.md) のrestore検証を用意する。冗長化とbackupは別物であり、将来volume serverを増やしてもoff-host backupを省略しない。
