# ADR-0011: S3 admin credentialとapplication credentialを分離する

- Status: Accepted
- Date: 2026-08-11

## Context

raw削除CLIが存在しなくても、通常application credentialがDeleteObjectやbucket policy変更を許されていれば、bug、credential漏洩、侵害workerから原本を削除できる。application code上の狭いinterfaceだけではstorage側のenforcementにならない。

## Decision

- bucket作成とpolicy設定専用のadmin credentialと、通常runtime専用のapplication credentialを別の環境変数で受け取る。
- `oz storage init` だけがadmin credentialを使う。ingest、verify、export、doctorはapplication credentialだけを使う。
- applicationには必要bucketのHead/List/Get/Putだけを許可し、DeleteObject、bucket削除、policy/ACL変更を許可しない。Putはapplicationの狭いstorage interfaceが必ず `If-None-Match: *` を付け、既存keyを上書きするAPIを公開しない。
- local SeaweedFSにも同じ分離を設定し、application credentialのDeleteObjectがAccessDeniedになるintegration testを必須にする。
- SeaweedFS 4.41へoperator指定のapplication keyを登録する前に、その公式validation（access-key IDは4–128文字のASCII英数字、secretは8–128文字）を検査し、無効値ではIAMを変更しない。
- anonymous accessは引き続き拒否する。admin credentialを通常workerやapplication logへ渡さない。
- cloud移行時はprovider native IAM policyで同じcontractを再現し、staging contract testを通す。

## Consequences

- `oz storage init` と通常commandで必要なsecret setが異なる。
- SeaweedFS 4.41のIAM policy contextでは `If-None-Match` を条件として強制できない。そのためcreate-only Putはapplication boundaryで保証し、storage IAMはDeleteObjectとpolicy/bucket mutationを拒否する。cloudではprovider nativeのconditional-write policy、versioning、object lockを追加できる場合にdefence-in-depthとして使う。
- corruption/missingを作るintegration fixtureだけはadmin clientを明示して使い、production CLIには修復・削除機能を追加しない。
