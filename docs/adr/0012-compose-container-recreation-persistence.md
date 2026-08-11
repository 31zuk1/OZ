# ADR-0012: persistenceはcontainer再作成で検証する

- Status: Accepted
- Date: 2026-08-11

## Context

`docker compose restart` は既存containerを停止・再起動するだけであり、container writable layerに偶然残ったstateを検出できない。OZはPostgreSQL data、SeaweedFS master/volume/filer metadata、bucket metadata、IAM/policyをcontainer lifecycleから分離して保全する必要がある。

## Decision

- guarded persistence integration testは、生成fixtureをingestした後に `docker compose down` と `docker compose up -d --wait` を行う。
- 前後のcontainer IDが全serviceで変化したことをassertする。
- 続けて `docker compose up -d --wait --force-recreate` を行い、image/config更新に相当する再作成も検証する。
- 各再作成後にPostgreSQL row、bucket/object、full SHA verification、export、application IAM制約を確認する。
- 永続対象は明示的bind mountとし、anonymous volumeやcontainer writable layerを正本にしない。
- testはrepository `.local/` またはCI一時directory以外のdata rootを拒否し、`down -v` を実行しない。

[Docker Compose `up` documentation](https://docs.docker.com/reference/cli/docker/compose/up/)は `--force-recreate` が設定/image差分なしでもcontainerを再作成することを示す。[Docker Compose quickstart](https://docs.docker.com/compose/gettingstarted/)も、永続volumeがdown/up cycleを越えてstateを保持し、`down -v` はdataを削除する操作であることを説明している。

## Consequences

- integration test時間はrestartより長くなるが、永続化漏れを実際に検出できる。
- filer metadataやbucket policyがbind mount外に落ちた場合、testはverify、bucket、IAMのいずれかで失敗する。
