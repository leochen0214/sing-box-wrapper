# Antigravity IDE 代理问题排查与修复

日期：2026-11-28。环境：macOS arm64，Antigravity IDE 2.7.0，Antigravity 扩展 1.12.0，sb TUN 模式，mixed 入口 `127.0.0.1:10887`。

本文记录 Antigravity IDE 的修复；其中的后台 READY 和账号连通性验证不代表独立 Antigravity App 的代理状态。独立 App 的环境配置及 mixed/claude 实测结果见 [独立 App 代理配置](antigravity-app-proxy.md)。

后续已补入 `geosite-google`，在三个桌面模式中优先代理 Google 域名；同时新增 `antigravity-ide-auto-updater-*.run.app`，与下文记录的 CLI 更新域名一并覆盖。最新配置、45 项回归及两模式公网验证见 [Google 服务代理分流](google-proxy-routing.md)。下文按排查阶段记录当时结果。

## 问题与结论

本次遇到的错误及后续模式验证发现的问题，需要分别判断：

| 错误 | 含义 | 本次处理 |
| --- | --- | --- |
| `lookup oauth2.googleapis.com: no such host` | 登录后台未能解析 Google OAuth 域名 | 检查系统 DNS 和 sb 的解析入口；用户切回 `proxy-cdn` 后复测 DNS、OAuth 连接 |
| `Invalid URL protocol: the URL must start with http: or https: (UND_ERR_INVALID_ARG)` | IDE 下载器收到不支持的代理协议，更新清单请求被拒绝 | 在 IDE 用户设置中显式指定 HTTP 代理，并重载窗口 |
| claude 启动报 `rule-set not found: geosite-category-ads-all` | 该模式保留了 DNS 过滤规则，却丢失它引用的 rule-set 定义 | 生成 claude 配置时保留基础配置的 `route.rule_set`，并增加启动与 DNS 拦截回归测试 |
| Google DNS 的 TCP 443/853 连接使用 `outbound/direct` 后超时 | 应用经 sb 发起的独立 DoH/DoT 请求没有命中代理规则；sb 自身的 DNS `detour` 不负责分流这些应用连接 | 增加 `dns.google` 和 Google DNS 固定地址的 TCP 443/853 代理规则 |

第二个错误来自基于 VS Code 的 **Antigravity IDE** 的 Node/Undici 下载路径。机器当时存在指向 sb 的系统 SOCKS 代理，而 IDE 尚无显式 HTTP 代理设置。不能仅根据错误中的 HTTPS 更新地址，就认定远端 URL 写错或 Google 服务不可用。

TUN 负责接管网络流量；代理 URL 的协议兼容问题仍需要在 IDE 中修正。不要通过关闭 TLS 证书校验来处理这个错误。

## 最终配置

1. sb 的基础配置和正在运行的 TUN 配置均使用 `proxy-cdn`。
2. Antigravity IDE 的用户设置文件：

   ```text
   ~/Library/Application Support/Antigravity IDE/User/settings.json
   ```

   合并以下设置，保留已有的其他设置：

   ```json
   {
     "http.proxy": "http://127.0.0.1:10887",
     "http.proxySupport": "override"
   }
   ```

   sb 的 mixed 入口同时支持 HTTP 和 SOCKS。本次给 IDE 使用 `http://`，HTTPS 目标通过 HTTP CONNECT 建立隧道，目标站点的 TLS 校验保持开启。

3. 在 IDE 中按 `Cmd+Shift+P`，执行 `Developer: Reload Window`，然后重试 Antigravity 面板。重载前的旧错误会保留在日志中，应检查最新启动记录。

如果以后需要重新选择节点，先执行 `sb select proxy-cdn`，再运行 `sb tun` 应用配置。`sb select` 只更新基础配置，单独执行不会立即改变现有进程。

## mixed 与 claude 模式

这两个模式都保留 `127.0.0.1:10887` 的 mixed 入口，因此 IDE 的 HTTP 代理设置可以沿用，不要求启用 TUN。

- `mixed`：按现有分流规则处理请求。
- `claude`：`proxy-domains.txt` 中的域名走代理，其余按该模式的默认出口处理。名称虽为 claude，该名单也包含 Antigravity 所需的 Google 域名。

Antigravity 的关键域名覆盖如下：

| 用途 | 代理名单条目 |
| --- | --- |
| Google 登录 | `google.com` |
| OAuth、模型 API、后端压缩包下载 | `googleapis.com`（包含 `oauth2.googleapis.com`、`daily-cloudcode-pa.googleapis.com`、`storage.googleapis.com`） |
| Antigravity 网站 | `antigravity.google` |
| IDE 后端更新清单 | `antigravity-cli-auto-updater-*.run.app`（覆盖服务编号和区域变化） |

最后一项在本次检查中补入，避免 claude 模式把该请求交给默认出口。修改名单后，重新运行需要的 `sb mixed` 或 `sb claude` 才会加载新规则。证书校验保持开启。

随后将更新清单的固定域名改为上述通配符。`proxy-domains.txt` 和 `direct-domains.txt` 中，普通条目保持后缀匹配；含 `*` 的条目转换为大小写不敏感、完整域名匹配的 `domain_regex`，同时用于运行时路由、代理 DNS 选择和 iOS 路由导出。编号或区域变化不再需要逐个更新域名；若服务前缀或 `.run.app` 后缀改变，仍需修改规则。通配符不会扩大成所有 `run.app` 服务均走代理。

通配符改造后相关回归共 43 项通过，覆盖新旧域名、服务编号和区域变化、大小写、非目标服务、伪装后缀、仅通配符或空名单时的真实 DNS 选路，以及 iOS 路由导出。临时 claude 实例中的真实更新清单返回 200；随后已将规则重载至正式 mixed 实例（PID 75191），正式清单请求也返回 200。模式、节点和系统 DNS 保持不变，备份及验证记录位于 `backups/domain-wildcard-20261128-191023/`。

同时修复了 claude 的配置生成：在保留基础 DNS 策略时，一并保留它引用的 `route.rule_set`。原先缺少定义会在启动阶段报错，单纯的配置检查未暴露这个问题，因此新增了真实实例启动和 DNS 过滤行为的回归测试。

本次分别生成 mixed、claude 配置，将监听端口替换为临时本机高端口后启动隔离实例。保持原有 DNS 和路由策略，移除共享缓存，不创建 TUN，不修改系统代理或 DNS。实测结果：

| 模式 | DNS | OAuth GET | 更新清单 GET |
| --- | --- | --- | --- |
| mixed | 成功，约 1.45 秒 | `404`，约 1.33 秒 | `200`，约 1.75 秒 |
| claude | 成功，约 1.46 秒 | `404`，约 2.58 秒 | `200`，约 1.42 秒 |

OAuth 的 `404` 只验证接口连通性，含义同下文。测试前后已核对基础配置、生产运行配置、PID、模式、上次配置路径和 DNS 恢复记录的摘要，均保持不变。

回归命令 `python3 -m unittest -q test_env_sync test_cfst_install`：补充 Google DNS 分流测试后，共 40 项通过。测试会实际启动 claude 实例，确认 DNS rule-set 仍拦截测试域名，并用本机模拟上游验证 Google DNS 的 IPv4/IPv6 443/853 请求命中代理，而同一地址的 80 端口及其他地址仍走原默认出口；这些分流回归测试不访问公网 DNS 服务器。

随后用户将正式实例切换为 `sb claude`，再次验证通过：运行配置的 selector 为 `proxy-cdn`，默认出口为 `direct`，DNS rule-set 和更新清单代理规则均存在。正式入口 `127.0.0.1:10887` 上的 OAuth GET 返回 `404`（约 1.45 秒），更新清单返回 `200`（约 1.46 秒），本机 DNS 和系统解析均成功；Antigravity 后台的本机 HTTP 入口返回 `200`。此次只做读取和连通性检查，没有切换模式或修改运行配置，也没有提交登录凭据。

### 后续修复：Google DoH/DoT 误走直连

当日稍后出现 `8.8.8.8` / `8.8.4.4` 的 443/853 端口直连超时。上一次验证覆盖 OAuth、更新清单和本机 DNS，没有覆盖应用自行发起的加密 DNS 请求，不能据此保证所有应用 DNS 路径正常。

检查时，sb 内部的 Google DoT 服务器仍配置为 `detour: proxy`，本机 DNS 查询正常；但经正式 claude 代理请求 `https://dns.google/resolve` 时 TLS 超时。未根据这些日志确定具体发起请求的应用。

修复范围：

- 将 `dns.google` 加入 `proxy-domains.txt`。
- 三个桌面模式生成配置时，增加仅匹配 Google Public DNS 固定地址的 TCP 443/853 代理规则：`8.8.8.8/32`、`8.8.4.4/32`、`2001:4860:4860::8888/128`、`2001:4860:4860::8844/128`。
- 保持普通 DNS 的 hijack 策略和 sb 内部的 DNS detour；没有把所有 443/853 或所有公网 IP 一概送入代理。

地址与端口依据：[Google Public DNS 地址](https://developers.google.com/speed/public-dns/docs/using)、[Google DNS-over-TLS](https://developers.google.com/speed/public-dns/docs/dns-over-tls)。路由匹配字段参见 [sing-box Route Rule](https://sing-box.sagernet.org/configuration/route/rule/)。

先通过回归测试及隔离实例验证，再备份并重载正式 claude 实例。正式实例仍为 PID `71730`，模式、selector 和系统 DNS 恢复记录保持不变；重载会短暂重建连接。重载后实测：

| 路径 | 结果 |
| --- | --- |
| 本机 DNS 查询 | 成功，约 1.38 秒 |
| Google DoH | HTTP `200`、DNS `Status=0`，约 1.40 秒 |
| Google DoT | 通过 sb 建立 `8.8.8.8:853` TLS 隧道，校验 `dns.google` 的证书，并收到正常 DNS 应答，约 2.71 秒 |

DoT 测试使用系统 CA，未关闭证书校验。运行配置变更及验证结果保存在 `backups/google-dns-routing-20261128-180100/`，其中包含变更前后配置和 `verification.json`。这次修复已应用至正式实例，无需再次重启；后续运行 `sb claude` 也会由更新后的代码生成相同分流策略。

## 为什么也能覆盖后台代理

本机 Antigravity 扩展的代理初始化代码会读取 VS Code 的 `http.proxy`、`http.proxySupport` 等设置，并同步相关的 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量。

Go 标准 HTTP 客户端的默认传输层支持 `HTTP_PROXY`、`HTTPS_PROXY`、`NO_PROXY` 及其小写形式；不能只设置 `ALL_PROXY` 就假定标准客户端会使用它。具体程序如果自定义了传输层，仍应以它自己的代理实现为准。参见 [Go net/http 文档](https://pkg.go.dev/net/http#ProxyFromEnvironment)。

本次通过 IDE 的用户配置处理代理，不需要为后台二进制单独修改启动参数，也没有修改应用安装文件。

## 验证方法

### 1. DNS

```bash
dig @127.0.0.1 oauth2.googleapis.com A +time=4 +tries=1
dscacheutil -q host -a name oauth2.googleapis.com
```

两者分别验证 sb 的本机 DNS 入口和 macOS 应用常用的系统解析路径。本次均能返回地址。

### 2. OAuth 接口连通性

```bash
curl -q --proxy http://127.0.0.1:10887 --noproxy '' \
  --connect-timeout 5 --max-time 15 \
  -sS -o /dev/null -w 'HTTP=%{http_code}\n' \
  https://oauth2.googleapis.com/token
```

这里没有提交登录凭据。GET 请求返回 `404` 可以证明当次 HTTP/TLS 连接成功，不能证明账号登录成功；实际 token 交换由应用完成。

### 3. IDE 更新清单

```bash
curl -q --proxy http://127.0.0.1:10887 --noproxy '' \
  --connect-timeout 5 --max-time 15 \
  -fSs -o /tmp/antigravity-manifest.json -w 'HTTP=%{http_code}\n' \
  https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/darwin_arm64.json
```

本次通过 HTTP 代理返回 `200`，耗时约 2.3 秒。这个地址记录的是本次应用使用的生产发布入口，后续版本可能更换。

### 4. 应用自身的安装日志

日志位于：

```text
~/Library/Application Support/Antigravity IDE/logs/<启动时间>/window*/exthost/output_logging_*/*Antigravity.log
```

本次设置生效后，日志从 `UND_ERR_INVALID_ARG` 转为成功发现后端 `v1.5.19`，下载约 86 MB 的发布包，通过 SHA512 校验，完成安装并启动服务。

## 本次验证结果

- 已确认基础配置和运行配置的 selector 均为 `proxy-cdn`。
- 已确认 DNS 能解析 OAuth 域名，OAuth 接口可以建立连接。
- 已确认更新清单通过 HTTP 代理返回 `200`。
- IDE 重载后完成后端下载，日志显示 `SHA512 checksum verified successfully` 和 `Antigravity Backend successfully installed`。
- 后台已启动，日志显示服务 `READY`、`Antigravity server is running`；CLI 版本为 `1.5.19`，服务版本为 `2.36.0`。
- 账号是否已完成登录仍需要在应用界面确认，不能用下载或 HTTP 连通性替代验证。

## 备份与回滚

本次配置变更的备份记录位于：

```text
~/.config/sing-box/backups/antigravity-ide-proxy-20261128-070805/
```

原先不存在 IDE 用户 `settings.json`，备份中的 `state.json` 记录了这一点。需要回滚时，只删除本次新增的 `http.proxy` 和 `http.proxySupport` 两项，保留后续添加的其他设置，然后重载窗口。

IDE 的 `http.proxy` 用户设置修复本身不依赖修改 sb 路由；后续模式与 DNS 分流修复如上文所述。应用的 TLS 校验保持开启。
