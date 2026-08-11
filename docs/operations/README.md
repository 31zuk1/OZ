# OZ Kernel Phase 0 operations

Phase 0の運用文書は次のとおり。

- [db4dd storage layout](db4dd-storage-layout.md): 実機確認、HDD/SSD候補の選定、data root配置
- [backup policy](backup-policy.md): backup対象、failure domain、検証とrestore drill
- [PostgreSQL backup and restore](postgresql-backup-restore.md): logical dumpと隔離環境へのrestore
- [S3-compatible cloud migration](s3-cloud-migration.md): SeaweedFSからcloud S3互換backendへの移行
- [secrets management](secrets-management.md): credentialの保管、権限、rotation、incident対応

本書群のpath、容量、scheduleのうち「未確認」「運用開始前に決定」と書かれた値は確定値ではない。productionで使う前に `db4dd` 上のread-only preflight結果と管理者の承認を記録すること。
