# sing-box macOS 客户端

一个 sing-box CLI 包装脚本，支持两种使用场景：

- **场景 A：连接自建 VPS**（VLESS Reality / ShadowTLS）
- **场景 B：使用机场订阅**（Clash / V2Ray / SS / sing-box 格式）

也能一键生成 iPhone sing-box (SFI) 配置。Windows 版见 [README_win.md](README_win.md)。

---

## 安装

```bash
# 依赖
brew install sing-box       # 需包含 with_utls, with_quic, with_gvisor tags

# 添加到 PATH（只需执行一次）
ln -s ~/.config/sing-box/sb /usr/local/bin/sb

# 可选：安装 CloudflareSpeedTest（CDN IP 优选，测 200+ IP）
sb cdn install
```

根据你的场景，跳到对应章节：

- [场景 A：自建 VPS](#场景-a自建-vps)
- [场景 B：机场订阅](#场景-b机场订阅)

---

## 场景 A：自建 VPS

### A.1 获取凭据到 .env

不带 profile 名会使用默认的 `.env`，所有命令最简。

**方式一（推荐）：SSH 自动提取**

前提：本机 `~/.ssh/config` 里已配置 VPS 的 SSH alias，可以 `ssh myvps` 免密连接。

```bash
sb import --ssh myvps        # 默认用法：从 VPS 自动提取凭据到 .env
```

`sb import` 会 SSH 到 VPS，读取 s-ui 数据库，把 UUID、密码、公钥、SNI 等所有凭据写入 `.env`。

**方式二：手动填写**

```bash
cp .env.example .env         # 复制模板
vim .env                     # 手动填入 VPS_IP/UUID/密码/公钥等
```

### A.2 生成 config.json

```bash
sb init                      # 默认用法：从 .env → config.json
```

`config.template.json` 是模板（入库），`.env` 是凭据（.gitignore），两者合并生成 `config.json`。

### A.2.1 自动跟进模板并保留手动修改

新执行的 `sb init` 会登记模板路径及生成时的默认值。已有的自建配置先执行一次：

```bash
sb sync-template                         # 登记默认配置的模板基线
sb -c config-dmit.json sync-template     # 指定配置
# 自定义模板可在首次登记时显式提供路径
sb -c config-custom.json sync-template /path/to/custom.template.json
```

旧配置没有历史模板基线，首次登记会保留全部现有差异，不推断哪些字段曾被手改。以后每次启动 `sb` / `sb mixed` / `sb tun`，会对比“上次模板默认值、当前基础配置、新版模板 + .env”进行三方合并：未修改的默认字段随模板更新；手动修改或删除的字段保留；新字段自动加入。DNS 上游、出站、入站和规则集按唯一 `tag` 合并。无 tag 的列表及有序分流规则列表若被手改，会整体保留并报告冲突，避免改变规则顺序。

CDN 优选 IP 和 selector/urltest 的选择状态独立保留；VPS IP 继续按已登记的 `.env` 绑定同步。模板若改变 VPS 出站绑定，会停止自动合并并提示人工检查。机场订阅、未登记外部配置不会自动套用模板。

变更先通过 `sing-box check`，再备份基础配置和来源登记到 `backups/template-sync-*` 后保存；验证失败保持原配置。模板基线保存在私有 `.sb-profiles.json`，可能包含凭据，请连同备份保持私有。运行时 `.config-run.json` 每次启动重新生成，应修改模板或基础配置来保留设置。

此机制在启动/显式同步时生效，不监听文件变化、不自动重启正在运行的代理。`git pull` 后运行当前使用的启动命令即可应用；也可以先用 `sb sync-template` 只更新磁盘基础配置。

### A.3 启动代理

```bash
sb                           # 默认用法：读取 config.json，mixed 模式
sb tun                       # tun 模式，全局接管（sb 内部会对 sing-box 自动 sudo）
```

> **不要加 `sudo` 前缀跑 sb**。sb 对 TUN、本机 DNS 监听和系统 DNS 设置按需提权，bash 脚本自己以 user 身份跑。
> 如果用 `sudo sb tun`，PID / MODE / `.config-run.json` 都会被写成 root 所有，下次 `sb mixed`（user 上下文）会碰到 Permission denied。

两种模式对比见 [mixed vs tun](#mixed-vs-tun)。

运行中直接 `sb tun` / `sb mixed` 可以平滑切换，Ctrl+C 停止并清理。

### VPS 更换 IP

只修改 `~/.config/sing-box-wrapper/.env` 中的 `VPS_IP`，再运行 `sb`、`sb mixed`
或 `sb tun` 即可，无需手改 `config.json` 或再次执行 `sb init`。

启动时自动同步自建 VPS 的 Reality / ShadowTLS 地址及 TUN 的 IP 排除路由，
保留节点选择、CDN 优选 IP、DNS 和分流设置；生成并校验新配置后才停止旧实例。
`.env` 缺失、IP 无效或新配置校验失败时，原有代理继续运行。
`sb check` 和 `sb export` 也会读取最新 IP。

命名 profile 的 `.env.<name>` 会继承同目录 `.env`，自己的字段优先。
例如默认配置与 dmit 共用 VPS 时，删除 `.env.dmit` 中的 `VPS_IP` 即可共用 `.env` 的地址，
`sb init dmit`、`sb import dmit` 和 `sb -c config-dmit.json ...` 均支持继承。
不同 VPS 的 `.env.vps` 继续显式填写自己的 `VPS_IP`。

配置来源由同目录 `.sb-profiles.json` 自动登记：`sb init` 登记自建配置、对应环境文件及
模板中使用 `${VPS_IP}` 的出站；`sb sub` 登记订阅配置。启动时只同步已登记的自建出站，
不根据节点名称或 `.env` 文件是否存在猜测配置来源。备用订阅和未登记的外部配置保持原样。

`.sb-profiles.json` 由 sb 维护，不需要手工修改。已登记的环境文件缺失、绑定的出站被删除、
重复或改名时会报错，避免继续使用旧地址。配置生成中断时会保留明确的未完成状态，
重新执行原来的 `sb init` 或 `sb sub` 命令即可修复。
如果将配置迁移到其他目录，需同时携带对应的来源登记和环境文件，或重新生成配置。

这里统一的是本机 sb 的地址；网站源站 DNS、nongli 的部署地址和其他设备配置仍需单独处理。

> **推荐：日常默认走 CDN 中转节点**
>
> Cloudflare CDN IP 被封锁的概率远低于 VPS 直连 IP，被封后只需 `sb cdn ip` 重选一个 IP 即可继续用，不必更换 VPS。性能上 `proxy-reality` 直连最快（见 A.4），但 CDN 在稳定性 / 抗封锁上更省心，所以建议作为日常默认：
>
> ```bash
> sb cdn install               # 仅首次：安装 CloudflareSpeedTest
> sb cdn ip                    # 扫描并完整验证候选
> sb cdn set 1                 # 重新验证并应用列表第 1 个 IP
> sb select proxy-cdn          # 切到 CDN 节点
> sb stop && sb                # 重启生效
> ```
>
> 之后日常只需 `sb`/`sb tun`，需要纯直连压榨延迟时再 `sb select proxy-reality`。

### A.4 切换代理节点

自建 VPS 的 `proxy` selector 内置三种出站：

| tag | 协议 | 连接方式 | 特点 |
|------|-----------|---------|------|
| `proxy-cdn` ⭐ | VLESS over Cloudflare WebSocket | CDN 中继 | `sb cdn ip` 完整检测，`sb cdn set` 验证后切换 |
| `proxy-reality` | VLESS Reality | 直连 VPS:443 | XTLS Vision，性能最好（VPS IP 没被封时延迟最低） |
| `proxy-shadowtls` | ShadowTLS v3 + Shadowsocks | 直连 VPS:443 | 伪装 TLS 握手，抗检测的备选 |

```bash
sb select                    # 列出所有节点，* 标记当前
sb select proxy-cdn          # 推荐日常使用（CDN 中转）
sb select proxy-reality      # 切回直连追求最低延迟
sb select auto               # 切回 urltest 自动选最快

sb stop && sb                # 切换后重启生效
```

### A.4.1 CDN 完整验证与切换

```bash
sb cdn test                  # 当前 IP：TCP、TLS/WS、实际代理请求、加密 DNS
sb cdn test 104.29.111.30     # 检测指定 IP，不修改配置
sb cdn ip                    # 扫描并完整验证候选，只推荐，不自动切换
sb cdn list                  # 查看时间、通过率、完整请求耗时及历史结果
sb cdn set 1                 # 重新验证列表第 1 个 IP，通过后应用
sb cdn set 104.29.111.30      # 指定 IP 同样需要重新验证
sb cdn ip --apply            # 当前节点失败时允许切换；当前健康则保留
sb cdn recover               # 恢复中断或未完成的切换事务
```

默认检测 3 轮，至少 2 轮成功且最后一轮成功才允许切换。每轮要求配置中的加密 DNS 查询成功，并且 Google `generate_204`（HTTP 204）或 Cloudflare `cdn-cgi/trace`（HTTP 200 且含 `ip=` 行）至少一个达到预期。禁止用重定向、挑战页面或关闭证书验证来通过检测。WebSocket 101 只是中间结果，不能代替 VLESS 认证和真实转发。

扫描前会先校验 DNS 配置。`dns.final` 必须指向 `tls`、`https`、`quic` 或 `h3` 上游；配置不满足时直接报错并保留历史结果，不会把它当作所有 IP 均不可用。仅 `git pull` 不会更新本机被忽略的 `config.json`；首次登记模板基线也会保守保留已有差异。旧配置中的 `type: tcp` / `server: 8.8.8.8` 是明文 DNS，需要备份后将该远程上游改为以下 DoT 配置（保留其他 DNS 上游和分流规则），并用 `sing-box check -c config.json` 校验：

```json
{
  "tag": "remote",
  "type": "tls",
  "server": "8.8.8.8",
  "server_port": 853,
  "detour": "proxy",
  "tls": { "enabled": true, "server_name": "dns.google" }
}
```

`sb cdn ip/test` 读取磁盘配置并使用独立实例验证；运行中的正式代理会在下次重启/重载时加载 DNS 修改。

检测使用独立本机高端口的临时实例，不改变系统代理/DNS，不创建 TUN。mixed 下保留 cfst 做 TCP 粗筛；TUN 下因 cfst 2.3.4 不支持绑定出口，改用绑定物理接口的 TCP 粗筛，避免经旧节点绕行。最终只按完整验证结果准入，超过 300ms 的当前节点也会单独验证。

`cdn ip` 与旧版相比默认不再自动切换；未验证或失败的候选不进入 `cdn-ips.txt`。列表第二列为成功完整请求的耗时中位数（毫秒），不再是 TCP 握手延迟。`.cdn-results.json` 保存详细历史状态，不能替代切换前新验证。

应用前检查配置和正式实例是否变化，加锁并备份；通过 `SIGHUP` 重载后，在正式实例中创建临时专用入口，强制经过新 CDN 出站和对应加密 DNS 复测，随后移除这些入口。不改变 selector 的协议选择。重载会短暂重建连接，可能中断现有请求。任一步失败则恢复原配置并验证恢复；恢复进程退出时会恢复系统 DNS。若自动恢复未完成，会保留 `.cdn-switch.json` 与原 DNS 恢复记录，运行 `sb cdn recover` 继续恢复，或运行 `sb stop` 恢复原配置并停止。

使用 `-c` 时必须对应当前运行配置；实例未运行时只保存已验证的基础配置，不启动服务。回滚备份包含凭据，位于 `backups/cdn-switch-*`，应保持私有。

可选的 `cdn-settings.json` 支持以下设置（省略时使用默认值）：

```json
{
  "connect_timeout": 3,
  "request_timeout": 8,
  "rounds": 3,
  "parallel": 3,
  "limit": 8,
  "dns_name": "www.apple.com"
}
```

`parallel` 最大为 3；`limit` 是新候选的完整验证数量，当前 IP 始终额外验证。也可用 `targets` 配置 HTTPS 目标列表，每项包含 `url`、预期 `status` 和可选的 `contains`。检测依赖 Python 3、curl 和 sing-box 1.13.3 兼容字段，不需要额外 Python 包。

验证命令：`python3 -m unittest discover -s tests -v`；真实线路集成测试：`python3 tests/integration_cdn.py`。后者需要可用的第二个 CDN IP，使用临时配置和本机端口；root 下会额外验证关闭自动路由的 TUN 配置，不修改主机默认路由、系统代理或系统 DNS。

### A.5 多 VPS 切换（进阶）

当有多个 VPS 时，用**命名 profile** 给每个 VPS 一套独立的 env + config 文件。带 profile 名的命令行为如下：

| 默认 | 带 name |
|---|---|
| `sb import --ssh myvps` | `sb import dmit --ssh dmit` |
| `.env` | `.env.dmit` |
| `sb init` | `sb init dmit` |
| `config.json` | `config-dmit.json` |
| `sb` | `sb -c config-dmit.json` |

```bash
# 初始化两个 VPS
sb import dmit --ssh dmit && sb init dmit     # → .env.dmit + config-dmit.json
sb import vps  --ssh vps  && sb init vps      # → .env.vps  + config-vps.json

# 运行不同 VPS
sb -c config-dmit.json                         # 启动 dmit
sb -c config-vps.json                          # 切到 vps
```

### A.6 导出到 iPhone sing-box (SFI)

```bash
sb export                    # → export.json（已做 SFI 1.11 兼容转换）
sb serve                     # 起临时 HTTP 服务，显示拉取 URL
```

多 VPS：`sb export dmit` → `export-dmit.json`，`sb serve dmit` 提供该文件。

iPhone：Profiles → New Profile → Type: **Remote** → 粘贴 URL → 保存 → Mac 上 Ctrl+C 关闭服务。

> **推荐用 iPhone 开热点，Mac 连上后再 `sb serve`。**
>
> 原因：很多 WiFi（尤其公司/酒店/部分家用路由器）开启了 AP Isolation（客户端隔离），Mac 和 iPhone 虽然同网段但无法互通。iPhone 热点不会做隔离。
>
> 拉取前先关闭 iPhone 上 sing-box 的 Enabled 开关，否则 tun 会拦截局域网访问。

或者 AirDrop `export.json` 到 iPhone，选择用 sing-box 打开。

### A.7 优化 CDN 节点 / VPS IP 被封时

日常用的就是 CDN 节点（A.3 推荐路径），所以下面这组命令是**日常维护**也是**应急切换**：

```bash
sb check                     # 检测当前 VPS IP 是否被封
sb cdn install               # 首次：安装 CloudflareSpeedTest（测 200+ IP）
sb cdn ip                    # 扫描并完整验证候选，默认不切换
sb cdn list                  # 查看已优选的可用 IP 列表
sb cdn test [IP|N]            # 完整验证当前/指定 IP 的代理请求与加密 DNS
sb cdn set <IP|N>            # 手动切到指定 IP 或第 N 个
sb stop && sb                # 重启生效
```

`sb cdn ip` 在 mixed 模式优先使用 CloudflareSpeedTest（cfst）做 TCP 粗筛；未安装或运行于 TUN 时使用绑定物理接口的 TCP 探测。候选随后进行完整代理请求和加密 DNS 验证，只有通过的 IP 才进入可用列表。

安装和升级从 [CloudflareSpeedTest 官方发布](https://github.com/XIU2/CloudflareSpeedTest/releases) 下载：

```bash
sb cdn install              # 首次安装最新版本；已安装时提示升级命令
sb cdn version              # 查看本机版本，无需联网
sb cdn update               # 升级到官方最新版本
sb cdn update v2.3.5        # 安装指定版本，也可用于回退
```

升级先检查官方最新版本；已是目标版本时直接退出，不下载发布包。
页面查询失败时改查 GitHub 官方 API，每条路径最多等待 8 秒；都失败则报告无法确认版本。
需要升级时才下载并验证新程序，再替换 `cfst`；版本检查或下载失败时保留原程序。
只更新可执行文件，保留 `ip.txt`、`ipv6.txt`、`cdn-ips.txt` 和代理配置，当前 sb 无需重启。
上述安装维护命令也可在尚未生成 `config.json` 时使用。

如果当前 IP 断流，可运行 `sb cdn ip --apply`：验证候选后切换并复测，失败则回滚；当前节点健康时保留。

---

## 场景 B：机场订阅

### B.1 生成配置

```bash
sb sub "https://机场订阅URL" cloudflare
# → sub.json + config-cloudflare.json
```

支持自动识别三种订阅格式：
- **Clash YAML** (`proxies:` 开头)
- **V2Ray/SS base64** (`ss://`/`vmess://`/`vless://`/`trojan://` URI 列表)
- **sing-box JSON**（机场根据 User-Agent 返回的完整配置）

生成的 `config-cloudflare.json` 以 `config.template.json` 为骨架，`proxy` 是 `selector` 类型包含所有订阅节点。

### B.2 启动代理

```bash
sb -c config-cloudflare.json           # mixed 模式
sb -c config-cloudflare.json tun       # tun 模式
```

### B.3 切换节点

```bash
sb -c config-cloudflare.json select          # 列出所有节点
sb -c config-cloudflare.json select "JP"     # 按 tag 切换
sb -c config-cloudflare.json select 12       # 按序号切换
sb -c config-cloudflare.json select auto     # 切回自动选最快

sb stop && sb -c config-cloudflare.json
```

### B.4 导出到 iPhone

```bash
sb export --sub "https://机场订阅URL"    # → export.json（仅含机场节点）
sb serve                                 # 起临时 HTTP 服务供 iPhone 拉取
```

同场景 A.6，推荐用 iPhone 热点。

---

## 通用功能

### mixed vs tun

日常使用 `sb` 或 `sb mixed`。原 `claude` 启动模式已移除；Claude、OpenAI、Google 的代理保护统一保留在 mixed/tun。mixed 自动检测默认网络接口，国外及未匹配流量默认代理，国内域名和手工白名单直连，企业服务使用独立公司 DNS。

代理节点故障时，匹配代理的请求失败，不自动回退到直连或本地 DNS。这个保证限于进入 sb 的请求且 sb 正常运行的情况；sb 完全退出后会恢复系统代理/DNS，不提供系统防火墙级断网保护。

| | mixed（默认） | tun |
|---|---|---|
| 命令 | `sb` 或 `sb mixed` | `sb tun` |
| 接入方式 | SOCKS5/HTTP 代理 | 虚拟网卡全局接管 |
| 监听 | `127.0.0.1:10887` | 系统级，无需配置 |
| 应用需要 | 手动设置代理或 `curl -x socks5://...` | 所有应用自动走代理 |
| root | 本机 DNS 53 端口需要（自动 sudo） | 需要（自动 sudo） |
| 适合 | 仅浏览器/特定应用 | 全局翻墙 |

两种模式路由规则相同，区别只在流量进入方式。

### 自定义域名路由

编辑两个文本文件即可（每行一个域名，支持 `#` 注释），修改后**重启 sb 即生效**，无需 `sb init`：

- `proxy-domains.txt` — 强制走代理的域名（插入到 geoip-cn 规则之前）
- `direct-domains.txt` — 强制直连的域名（插入到 geosite-cn 规则之后）

Google 服务使用内置的 `geosite-google` 规则集，在 mixed、tun 中均优先于国内直连规则走 `proxy`，对应 DNS 优先选用经代理的 `remote`。规则集来自 [SagerNet sing-geosite](https://github.com/SagerNet/sing-geosite/tree/rule-set)，通过 `sb update` 更新，iOS 导出也包含此策略。常用 Google 域名及两个 Antigravity 更新服务仍保留在 `proxy-domains.txt` 中；新服务未被规则集覆盖时，可继续在该文件补充。实现、验证和日志解释见 [Google 服务代理分流](docs/google-proxy-routing.md)。

普通条目保持后缀匹配，例如 `example.com` 包含它的所有子域名。含 `*` 的条目按完整域名通配匹配，`*` 可以匹配任意字符（包含多级子域），例如 `antigravity-cli-auto-updater-*.run.app` 可覆盖服务编号和区域变化，且不会匹配其他前缀的 Cloud Run 服务。`*.example.com` 只匹配子域名，不包含根域名 `example.com`。运行配置的路由、DNS 强制代理规则和 iOS 路由导出均支持这些条目。

```bash
echo "googlevideo.com" >> proxy-domains.txt   # 国外域名被直连导致不通
echo "gsuus.com" >> direct-domains.txt        # 国内域名被代理导致不通
sb stop && sb                                  # 重启生效
```

### 验证是否生效

```bash
# mixed 模式
curl -x socks5h://127.0.0.1:10887 https://ifconfig.me    # 应返回代理 IP，域名由代理解析
curl -x socks5h://127.0.0.1:10887 https://myip.ipip.net  # 应返回国内 IP（CN 直连）

# tun 模式
curl https://ifconfig.me
```

mixed、tun 模式均监听 `127.0.0.1:53`，将系统 DNS 交给 sing-box；模板默认经代理访问 Google DoT (`8.8.8.8:853`)，仅国内域名和直连白名单使用本地 DNS，公共解析失败不回退到本地 DNS；企业内网域名使用下述独立解析规则。DNS 默认使用 `ipv4_only`，避免当前节点不可用的 IPv6 出口影响应用；TUN 仍接管 IPv6 流量。macOS 启动时自动保存物理网络服务的 DNS 设置并改为 `127.0.0.1`，停止时恢复；恢复文件为 `.system-dns-before-sb.json`。若进程被强制终止，可运行 `sb stop` 恢复 DNS。

### 公司内网 DNS：原因、配置与排查

公司内网服务出现 `lookup ... SERVFAIL` / `NXDOMAIN` 时，应同时检查域名解析和流量出站。例如 `console.internal.example.com`、`assistant.example.com`、`api.workspace.example.com` 在办公网内可能需要公司 DNS 返回内部地址；公共 DNS 可能返回不存在或解析失败。以下域名和路径均为示例，使用时替换为实际服务地址。即使日志显示 `outbound/direct`，也不能说明使用了公司 DNS。

`direct-domains.txt` 控制连接直连，并使用普通本地 DNS；它不会为域名指定企业 DNS。仅加入 `internal.example.com` 不能保证使用公司 DNS，因而可能仍有解析故障。处理方式是为明确的公司域名同时指定企业 DNS 和企业网络出站，公共域名继续遵循原有 DNS 与代理策略。

在仓库目录创建本机配置：

```bash
cp -n corp-network.example.json corp-network.json
chmod 600 corp-network.json
```

编辑 `corp-network.json` 的域名列表。通用示例：

```json
{
  "domain_suffix": ["internal.example.com"],
  "dns_server": "dhcp"
}
```

若公司同时使用多个域名，可参考以下示例；`domain_suffix` 包含根域名及其所有子域名：

```json
{
  "domain_suffix": ["corp.example.net", "internal.example.com", "example.com"],
  "dns_server": "dhcp"
}
```

这里包含整个 `example.com`，是为了覆盖使用公网后缀的企业服务，例如 `assistant.example.com` 和 `*.workspace.example.com`；它也会让其他 `example.com` 域名交给公司 DNS。若只需要少量内部服务，可将范围缩小为实际所需的子域名。公共静态资源和对象存储域名不应仅因属于同一公司就全部交给企业 DNS；需要直连时可保留在 `direct-domains.txt`，只有确认需要内部解析的子域名才加入这里。

`corp-network.json` 已被 git 忽略；入库维护的是通用示例和 `corp_network.py`。修改配置后重启正在使用的模式，例如：

```bash
sb stop && sb mixed
# 需要 TUN 接管时改为 sb tun
```

运行时由 `lib.py` 调用 `corp_network.py` 生成以下规则，不需要手工修改 `.config-run.json`：

| 环节 | 处理方式 |
|---|---|
| 发现企业 DNS | macOS 下 `dhcp` 从当前物理接口的 DHCP 数据读取第一个有效 DNS 地址，跳过回环地址，避免将 sb 接管后的 `127.0.0.1` 当成上游形成回环 |
| 企业域名解析 | 新增 `sb-corp-dns`，通过物理接口直接访问公司 UDP DNS；域名规则放在其他 DNS 规则之前 |
| 企业服务连接 | 在通用 `resolve` 动作之前匹配域名；若运行配置已发现 `corp-proxy`，沿用公司 PAC 代理，否则使用 `sb-corp-direct`，并将它的域名解析器固定为 `sb-corp-dns` |
| 公共服务 | 不修改 `dns.final` 和既有公共 DNS 上游；Google、OpenAI、Claude 等已配置的代理域名继续使用经代理的 `remote` 加密 DNS |

`direct-domains.txt` 同时用于直连路由和本地 DNS 规则。公司 DNS 使用物理接口上的明文 UDP 53 是此内网方案的预期行为；范围限于 `corp-network.json` 中配置的域名。公共服务的 DNS 泄漏检查应单独观察对应的测试域名。

`dhcp` 在生成运行配置时读取地址，不会持续监听网络切换，也不会在多个公司 DNS 之间自动探活切换。没有 DHCP DNS、使用其他系统或需要 VPN 专用 DNS 时，将 `dns_server` 改为实际可达的公司 DNS IP；不要填写 `127.0.0.1` 或 `::1`。企业 VPN、XAgent 或网络准入仍须可用。离开办公网后，固定的企业解析规则可能不可用；暂不需要该功能时可将 `corp-network.json` 移出仓库目录，再重启当前模式。

按下面的顺序验证。命令中的 `en0` 应替换为 sb 启动时显示的物理接口：

```bash
# 1. 查看 DHCP 下发的 DNS（不要使用已被接管的 127.0.0.1 作为企业上游）
ipconfig getpacket en0 | rg domain_name_server

# 2. 经正式运行的 sb DNS 查询，预期 status: NOERROR，并返回公司网络可用的地址
dig @127.0.0.1 console.internal.example.com A +time=3 +tries=1
dig @127.0.0.1 assistant.example.com A +time=3 +tries=1
dig @127.0.0.1 api.workspace.example.com A +time=3 +tries=1

# 3. 经正式代理访问服务，不跟随登录跳转，不关闭证书校验
curl --noproxy '' -x http://127.0.0.1:10887 --max-time 15 -o /dev/null -sS \
  -w 'HTTP %{http_code}\n' https://console.internal.example.com/projects/
curl --noproxy '' -x http://127.0.0.1:10887 --max-time 15 -o /dev/null -sS \
  -w 'HTTP %{http_code}\n' https://console.internal.example.com/repos/
```

若本机查询仍返回 `SERVFAIL` / `NXDOMAIN`，将 `dig` 的 `@127.0.0.1` 换为实际公司 DNS IP 对照：公司 DNS 也失败时，检查办公网络、VPN 或上游解析；仅本机失败时，确认配置文件、域名范围和重启是否生效。解析成功但连接超时时，继续检查公司路由、PAC 和网络准入；添加直连域名不能代替这些条件。

本次修复后，实际办公环境中的公司域名经本机 DNS 查询已返回 `NOERROR`，两个内网页面经正式代理访问返回 HTTP 302，说明可连接并收到跳转响应，登录后的页面功能仍需在浏览器确认。以上示例地址不属于实际测试对象。自动化覆盖包括 mixed、tun 的规则生成、DHCP DNS 发现及独立 sing-box 实例的实际 DNS/HTTP 请求，可运行 `python3 -m unittest discover -s tests -p 'test_corp_network.py' -v`。

统一 mixed 后，还完成了物理网卡 `en0` 和回环接口 `lo0` 的实际抓包：为 Google、Google Chat、ChatGPT、OpenAI API/资源、Claude/Anthropic、Net.Coffee 及未列入代理名单的测试域名共 12 个域名生成随机子域名，分别通过正式运行的 `127.0.0.1:53` 发起 UDP A、UDP AAAA 和 TCP A 查询，共 36 项，以避免 DNS 缓存掩盖上游查询。所有测试查询均在回环接口上捕获，在物理网卡上未观察到对应的明文 TCP/UDP 53 查询；经本机解析器和直接向公司 DNS 发起的两项企业域名对照均在物理网卡上捕获。查询均收到 `NOERROR` 或预期的 `NXDOMAIN` 响应，两处抓包均正常结束，内核丢包数为 0。原始 pcap 和 JSON 报告保存在本机被 git 忽略的 `backups/dns-capture-*` 私有目录中。

独立 Chromium 浏览器通过正式 mixed HTTP 代理访问 Net.Coffee 并执行快速检测，页面显示美国出口，5 个 DNS 解析器均为 Google 美国节点，未报告 DNS 泄漏。此次浏览器使用临时配置，不改变现有浏览器的安全 DNS、扩展或账号设置；现有浏览器需按自己的实际配置另测。隔离实例的实际请求测试还验证了国内域名/白名单的本地 DNS 与直连、公共域名默认代理，以及代理连接或远程 DNS 故障时不回退到直连或本地解析。

上述抓包结论仅覆盖本次通过 sb 本机 DNS 入口发起的测试查询，不代表所有应用、其他接口、独立 DoH/VPN 解析器或 VPS 侧 DNS 均已验证，也没有验证登录后的网页功能。

### 公共服务的 DNS 与代理边界

mixed 模式也能保护普通系统 DNS 查询，但应用连接仍需使用系统代理或显式 HTTP/SOCKS 代理。浏览器应使用系统解析；独立的 DoH、VPN 解析器和不遵守系统代理的应用需要单独配置。Linux 的系统 DNS 需要手动指向 `127.0.0.1`。

应用通过 sb 访问 Google 加密 DNS 时，`dns.google` 以及 Google Public DNS 固定 IPv4/IPv6 地址上的 TCP 443/853 会强制走代理，避免这些地址被国内或直连规则误分流。规则只覆盖这些端点；应用完全绕过 sb 的请求仍需单独配置。

DNS 泄漏检查：浏览器访问 <https://ip.net.coffee/dns/> 或 <https://browserleaks.com/dns>，测试域名应通过 remote 解析。国内或企业域名按规则使用本地/公司 DNS 属于预期行为；若测试页出现本地解析器，应排查测试域名规则、浏览器独立 DoH 及代理绕过。Google 的实际递归服务器地址可能不同于入口 `8.8.8.8`；同时抓取物理网卡上的 DNS 流量，确认测试域名没有通过明文 TCP/UDP 53 端口发出。

### Antigravity 代理配置（macOS）

先运行 `sb mixed`，两款应用均使用 HTTP 代理 `http://127.0.0.1:10887`。

**Antigravity IDE**

在 `~/Library/Application Support/Antigravity IDE/User/settings.json` 中合并以下设置，保留已有配置：

```json
{
  "http.proxy": "http://127.0.0.1:10887",
  "http.proxySupport": "override"
}
```

按 `Cmd+Shift+P`，执行 `Developer: Reload Window`。

**Antigravity 独立 App**

使用仓库中的 [antigravity-proxy.zsh](antigravity-proxy.zsh)，在 `~/.zshrc` 顶部添加以下内容（已配置则无需重复添加）：

```zsh
if [[ "${ANTIGRAVITY_RESOLVING_ENVIRONMENT:-}" == 1 && -r "$HOME/.config/sing-box/antigravity-proxy.zsh" ]]; then
    source "$HOME/.config/sing-box/antigravity-proxy.zsh"
fi
```

完整退出 Antigravity，再从 Dock 或应用程序目录重新打开。

使用 mixed 无需修改上述设置。若修改 sb 代理端口，同步修改 IDE 的 `http.proxy` 和 `antigravity-proxy.zsh` 中的端口；仓库安装在其他目录时，调整 `.zshrc` 中的脚本路径。

---

## 参考

### 命令一览

```bash
# VPS 配置
sb import <name> [--ssh alias]    # 从 VPS 提取凭据到 .env.<name>
sb init [name]                    # 从模板 + .env 生成 config.json
sb sync-template [template.json]  # 登记/同步模板；保留手改，后续启动自动同步

# 订阅配置
sb sub <url> [name]               # 订阅转换（有 name 则生成 config-<name>.json）
sb subscription --help           # HTTPS CDN 订阅服务：探测池、准备及部署

# 启动 / 停止
sb [mixed]                        # 系统代理模式（默认）
sb tun                            # TUN 全局模式（内部自动 sudo，勿加前缀）
sb stop                           # 停止
sb status                         # 查看状态
sb -c file.json mixed             # 指定配置文件

# 节点选择
sb select [tag|idx|auto]          # 列出/切换节点

# iPhone 导出
sb export [name]                  # 生成 iPhone sing-box 配置
sb export [name] --sub <url>      # 生成 iPhone 配置（使用机场节点）
sb serve [name]                   # 起临时 HTTP 服务供 iPhone 拉取

# 维护
sb check [IP]                     # 检测 IP 是否被封
sb cdn [ip|list|set|test|recover|install|update|version] # CDN 完整验证及测速工具维护
sb log [level]                    # 日志级别（info/warn/error/debug）
sb update                         # 更新 geosite/geoip 规则集
```

HTTPS CDN 订阅服务的源码、部署模板和操作说明位于 [deployment/subscription](deployment/subscription/README.md)。

### 目录结构

```
~/.config/sing-box/
├── sb                          # macOS 启动脚本（入库）
├── lib.py                      # sb 调用的 Python 工具库（入库）
├── sb.ps1 / sb.bat             # Windows 版
│
├── config.template.json        # 配置模板，${VAR} 占位符（入库）
├── .env.example                # 环境变量模板（入库）
├── .env.<name>                 # VPS 凭据（.gitignore）
├── config-<name>.json          # sb init / sb sub 生成（.gitignore）
│
├── proxy-domains.txt           # 强制代理域名（入库）
├── direct-domains.txt          # 强制直连域名（入库）
├── corp_network.py             # 企业域名 DNS 与出站规则生成（入库）
├── corp-network.example.json   # 企业网络配置示例（入库）
├── corp-network.json           # 本机企业域名与 DNS（.gitignore）
├── corp-bypass-domains.txt     # 代理绕过域名（.gitignore，本地特定）
├── cdn-ips.txt                 # CDN 优选 IP 缓存（.gitignore）
│
├── export.json / export-<name>.json  # iPhone 配置（.gitignore）
├── sub.json                    # sb sub 输出的节点列表（.gitignore）
│
├── .config-run.json            # 运行时配置（sb 自动生成）
├── .sing-box.pid               # PID 文件
├── .current-mode               # 当前模式
├── cache.db                    # sing-box 缓存
├── tests/                      # 测试文件（含环境同步与 cfst 安装测试）
│
└── ruleset/                    # 规则集（入库，sb update 更新）
    ├── geosite-private.srs
    ├── geosite-cn.srs
    ├── geosite-geolocation-cn.srs
    ├── geosite-google.srs
    ├── geoip-cn.srs
    └── geosite-category-ads-all.srs
```

### DNS 分流与路由规则

**DNS：**

| DNS 服务器 | 用途 |
|---|---|
| `tls://8.8.8.8:853`（remote，TLS 名称 `dns.google`） | 默认，走代理出站 |
| `223.5.5.5`（local） | 国内域名和直连白名单 |
| `sb-corp-dns`（可选，公司 UDP DNS） | 仅 `corp-network.json` 配置的域名，优先匹配 |

- 显式代理域名、内置关键词和 Google 规则集优先使用 remote
- 保留广告域名（geosite-category-ads-all）的 DNS 拒绝策略
- 国内域名规则集和直连白名单使用 local；其他域名默认 remote，显式代理及 Google 规则优先

**路由规则：**

DNS 入口先劫持到内部解析器，显式代理域名和内置 Claude 关键词优先匹配。mixed/tun 保留 UDP 443 和广告拒绝规则，`geosite-google → proxy` 在国内及私网直连规则之前，Google Public DNS 的 TCP 443/853 另有固定 IP 代理规则。mixed 会先匹配域名，再 resolve，再匹配 IP。mixed/tun 的模板默认出口为 proxy，默认节点为 proxy-cdn。企业 PAC 只用于明确配置的企业域名，不能接管公共默认出口。

### Tun 模式 route_exclude_address

tun 入站中 `route_exclude_address` 包含 VPS IP 是 tun 模式正常工作的前提。

TUN 下需要避免连接代理服务器的流量再次进入 TUN。保留代理地址的排除项，并配合网络接口检测，可以避免路由回环；mixed 不创建 TUN，不依赖这些排除项。自动接口检测选择物理出口接口，DNS 是否经代理仍由 DNS 上游及分流规则决定。

- **自建 VPS 配置**：`config.template.json` 中使用 `${VPS_IP}/32` 占位符，`sb init` 自动替换
- **订阅配置**：`sb sub` 自动收集所有节点 IP 填入此列表

### 故障排查

| 现象 | 原因 | 解决 |
|---|---|---|
| mixed 模式 curl 超时 | sing-box 未运行或端口错 | `sb status`，`lsof -i :10887` |
| tun 模式全部超时 | `route_exclude_address` 缺失或 IP 不对 | 检查 config.json 中 tun 入站的 `route_exclude_address` |
| `sb tun` 权限不足 | 未输入 sudo 密码 | 脚本会自动请求 sudo，输入密码即可 |
| TLS 握手失败 | Reality 公钥或 SNI 不匹配 | 核对 `public_key` 和 `server_name` |
| iPhone 拉取 serve 超时 | WiFi AP Isolation 或 SFI tun 拦截 | 用 iPhone 热点 + 拉取前关闭 Enabled |
| sing-box not found | 未安装或不在 PATH | `brew install sing-box` |
| 切换模式后旧进程残留 | PID 文件与实际不一致 | `sb stop` 会兜底 pkill |

---

## 附录：sb 脚本工作原理

1. `sb init <name>`：从 `config.template.json` + `.env.<name>` 生成 `config-<name>.json`
2. `sb -c <file> mixed/tun`：
   - 读取指定配置，根据模式过滤 inbounds（mixed 移除 tun，tun 保留全部）
   - 如果 shadowtls 密码为空，自动移除 shadowtls 相关 outbound
   - 写入 `.config-run.json`
   - 停掉已有 sing-box（通过 `.sing-box.pid`）
   - 启动 sing-box（tun 用 sudo），前台等待，Ctrl+C 清理
