# Google 服务代理分流

日期：2026-11-28。以下包含当时 mixed、claude、tun 的历史验证记录。2026-11-30 起 claude 启动模式已移除，日常使用 mixed；Google 和 Claude 服务的代理规则继续保留在 mixed/tun。

## 之前的规则是否生效

已生效。原运行配置包含 `google.com`、`googleapis.com`、`gstatic.com` 等显式代理后缀，以及 CLI 更新域名通配规则。日志中的 `using outbound/vless[proxy-cdn]` 证明对应连接已选中代理。其后连接 `104.17.137.164:443` 超时、`network is unreachable` 或 `missing default interface` 是物理网络、接口或节点连接阶段的问题，不能据此认定域名分流没有命中。

此前还存在覆盖范围限制：CLI 更新域名通配规则不会匹配 IDE 更新服务；mixed 当时依靠默认 proxy 出口访问未匹配域名，而 claude 默认直连，需要补齐规则。

## 本次改造

- 纳入 `ruleset/geosite-google.srs`，来源为 [SagerNet sing-geosite](https://github.com/SagerNet/sing-geosite/tree/rule-set)。启动时加载本地文件，`sb update` 与其他规则集一起更新。
- `lib.py` 在生成三个桌面模式运行配置时注入 `geosite-google → proxy`，优先于 `resolve` 和国内、私网直连规则。claude 重建路由后也会补入，保留其默认出口。
- Google DNS 查询优先选择 `remote`，避免已有配置中的国内 DNS 规则抢先；本机基础配置中的 remote 是经 proxy 的 Google DoT。
- 保留常用 Google 域名的显式覆盖和 Google Public DNS 固定 IPv4/IPv6 地址 TCP 443/853 的代理规则。
- 两个更新服务均保留精确前缀通配：`antigravity-cli-auto-updater-*.run.app`、`antigravity-ide-auto-updater-*.run.app`。
- 配置模板和 iOS 导出同步加入 Google 策略；iOS 使用远程规则集 URL。

规则集依赖维护者收录的域名，不能保证未来所有新域名自动覆盖；发现遗漏时仍可补到 `proxy-domains.txt`。Google 规则也会覆盖收录的 Google 托管平台域名。现有广告拒绝策略保留。

分流只处理进入 sing-box 的流量。mixed/claude 下，Antigravity 独立 App 使用专用登录 shell 钩子继承 `http://127.0.0.1:10887`，IDE 使用用户设置 `http.proxy`；详见 [独立 App 配置](antigravity-app-proxy.md) 与 [IDE 排查](antigravity-ide-proxy-troubleshooting.md)。

## 验证

`python3 -m unittest tests.test_env_sync tests.test_cfst_install -q`：45 项通过。测试启动隔离实例，通过两个本机模拟上游观察真实出口，在 mixed、tun、claude 生成规则中确认 Google 域名优先于模拟的国内直连规则，其他地址及端口维持默认分流；验证 Google DNS 选择 remote、无关域名仍选择 local。tun 的此项测试保留生成的路由，但移除 TUN 入站后从临时 mixed 入口发起，不涉及系统 TUN 接管。另验证 iOS 导出包含 Google 规则及远程规则集。

公网测试使用独立临时端口，不切换正式实例模式，不修改正式运行文件或系统 DNS。

| 检查 | mixed | claude |
| --- | --- | --- |
| Google generate_204 | HTTP 204 | HTTP 204 |
| gstatic generate_204 | HTTP 204 | HTTP 204 |
| CLI 后端更新清单 | HTTP 200 | HTTP 200 |
| Google DoH | HTTP 200，DNS Status=0 | HTTP 200，DNS Status=0 |
| Google DoT | DNS Status=0 | DNS Status=0 |

OAuth token 地址的无凭据 GET 均返回 404，仅作为 TLS/HTTP 可达性验证；未执行登录。IDE 更新服务的测试 URL 返回 HTTP 400，因此仅证明服务可达，未验证 IDE 的完整更新流程。

这次没有再次重启两款 App；之前两模式真实 App 账号状态验证结果保存在 `backups/antigravity-app-mode-check-20261128-184616/verification.json`。

## 规则集快照

本次纳入的二进制 SHA-256：`67de78f83e73f406b7afa9c043797954d0e3c00b906a05d86b406a35f38a72d7`。

下载地址：`https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-google.srs`。规则匹配语义参见 [sing-box Route Rule](https://sing-box.sagernet.org/configuration/route/rule/)。

## 正式实例应用

补全规则已热加载到 mixed 实例 PID 75191，CLI 后端更新清单返回 HTTP 200。模式、节点选择、接口和系统 DNS 设置保持原样；配置、验证结果备份于 `backups/google-services-policy-20261128-193712`。后续正常启动 sb 会自动重新生成该策略，无需手工修改运行 JSON。
