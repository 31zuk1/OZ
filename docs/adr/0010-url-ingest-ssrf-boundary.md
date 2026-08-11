# ADR-0010: URL ingestでpublic network boundaryを強制する

- Status: Accepted
- Date: 2026-08-11

## Context

単一URL取得でも、入力を任意に指定できればlocalhost、Compose内部service、private network、cloud instance metadataへ到達するSSRF入口になる。CLI限定という現在の呼出形態に依存した安全性は、将来APIやMCPからserviceを再利用した時に失われる。

## Decision

- schemeはHTTP/HTTPSだけを許可し、userinfoを拒否する。
- 各request直前にhostnameのA/AAAAをすべて解決し、loopback、private、link-local、multicast、unspecified、reserved addressを1つでも含めば拒否する。
- IPv4-mapped IPv6は埋め込まれたIPv4としても検査する。
- HTTP clientの自動redirectを無効化し、redirect URLを解決して同じ検査を通した後にだけ次hopへ進む。redirect回数は有限にする。
- local/private接続の例外は、明示的なtest-only設定とテストfixtureに限る。既定は常に拒否し、doctorは例外設定を警告する。
- response metadataのcredential redactionとdownload size/timeout制限を維持する。
- 将来、取得対象が定型化した時はtargetごとのdomain allowlistとnetwork egress policyを追加する。denylistだけを最終境界と見なさない。

この方針は[OWASP SSRF Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)のscheme制限、A/AAAA全address検証、安全でないredirect無効化、network-layer defense-in-depthに従う。

## Consequences

- split-horizon DNSやprivate endpointを通常URL ingestへ使えない。必要なら個別にreviewしたconnector/allowlistを別Phaseで設計する。
- DNS検証とconnectの間のrebinding riskはapplication検査だけで完全には消えない。運用時のegress firewall、proxy、cloud metadata防御も必要である。
- CIのlocal HTTP serverはtest-only例外を明示しなければ動かないため、安全設定の意図しない緩和を検出できる。
