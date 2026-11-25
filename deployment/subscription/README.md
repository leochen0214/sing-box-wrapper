# nongliba.cc HTTPS CDN 订阅

代码、部署模板和 CDN 探测统一在 sing-box-wrapper 维护。nongli 项目负责域名、证书和网站 nginx 模板，只需在 HTTPS server 内保留一条 include。

订阅服务相关源码、部署模板和本文档集中在 `deployment/subscription/`：

| 文件 | 用途 |
|---|---|
| `subscription.py` | VPS 上运行的订阅服务源码 |
| `subscription_ops.py` | 本机探测、打包及部署命令，由 `sb subscription` 调用 |
| `install.py` | VPS 安装、预检及回滚 |
| `cdn-subscription.service` | systemd 模板 |
| `cdn-subscription.location` | nginx 路由模板 |

公共 CDN 探测逻辑继续复用仓库根目录的 `cdn.py`；订阅测试统一放在 `tests/test_subscription.py`。生成的 `.subscription-pool.json` 仍位于仓库根目录并被 git 忽略。目录整理不改变 VPS 上的安装位置或现有订阅 URL。

当前实现是独立的订阅适配服务：不修改 S-UI 数据库、不更换 VPS IP、不改变现有 Reality/ShadowTLS/CDN 入站或本机 sb 的节点选择。S-UI 仍负责客户端身份和代理转发。

## 订阅行为

固定地址：

```text
https://nongliba.cc/sub-cdn/clong?token=<SUB_TOKEN>&device=iphone
https://nongliba.cc/sub-cdn/clong?token=<SUB_TOKEN>&device=openwrt
```

返回 Base64 编码的 VLESS URI 列表，主节点名为 `proxy-cdn`，其余为固定名称的备用节点。每次成功 GET 独立轮换相应设备的主 IP；手机和路由器互不影响。认证失败、上游不可用不会推进轮换位置。轮换状态存入 SQLite，服务重启后保留。

响应及 nginx 路由都禁用缓存，订阅路由关闭 nginx access log，避免 token 进入访问日志。服务只监听 `127.0.0.1:2097`，通过现有 HTTPS nginx 暴露。

刷新只能获取候选 IP，不能在服务器端证明 IP 在手机 5G 或家庭宽带可用。小火箭刷新后检查 `proxy-cdn` 的地址并重新连接；HomeProxy 可将所有 CDN 节点加入 URLTest。候选全部失效时需重新优选并发布池；本实现没有在家庭路由器安装后台扫描任务，也不保证不断线切换。

## 生成和更新候选池

```bash
# 复用 cdn.py，执行 TLS、WS、真实 VLESS HTTPS 和加密 DNS 验证。
# 使用临时探测配置，不改变现有代理、路由或系统 DNS。
sb subscription probe-pool --scan

# 也可以显式补充候选（候选仍必须通过完整验证）。
sb subscription probe-pool --ip 141.101.114.1
```

默认写入本机 `.subscription-pool.json`，至少两个 IP 验证通过才覆盖旧池。池记录检测域名、WS 路径、时间和检测网络来源；部署时拒绝超过 24 小时或与目标域名/路径不同的结果。

## 准备部署包

现有 nongli `.env` 包含 `DOMAIN=nongliba.cc`、`SNI_ROUTING=true` 和 `SUB_TOKEN`，只读使用它，无需复制一份凭据到源码。

```bash
sb subscription prepare \
  --env-file /Users/chenlong35/python/nongli/.env \
  --client clong \
  --output /tmp/subscription-dmit.tar.gz
```

prepare 只在本机生成 0600 权限的私有包，不连接 VPS。包内含 token，不要入库或公开分享。

## 部署

```bash
sb subscription deploy --ssh dmit --bundle /tmp/subscription-dmit.tar.gz
```

服务器预检会确认 WS 入站、客户端关联、S-UI 实际 UUID 与订阅 UUID 一致。安装前备份相关文件到 `/var/backups/nongli-cdn/<时间>-<随机值>`；启动服务、验证轮换和缓存头、执行 `nginx -t` 后 reload nginx。失败时恢复原文件并恢复原服务状态。

部署内容：

| 路径 | 用途 |
|---|---|
| `/opt/cdn-subscription/subscription.py` | 订阅服务 |
| `/etc/cdn-subscription/config.json` | root 私有配置，通过 systemd credential 传给动态用户 |
| `/etc/cdn-subscription/pool.json` | CDN IP 池 |
| `/var/lib/cdn-subscription/rotation.sqlite3` | 设备独立轮换状态 |
| `/etc/nginx/cdn-subscription/cdn-subscription.location` | HTTPS 订阅路由 |
| `/etc/systemd/system/cdn-subscription.service` | systemd 服务 |

部署脚本会在 VPS 的 nongli HTTPS server 内加入：

```nginx
include /etc/nginx/cdn-subscription/*.location;
```

同一行已加入 `/Users/chenlong35/python/nongli/nginx/nongli.conf` 的 HTTPS server（`# --- CDN relay` 前），避免以后网站部署覆盖订阅接入。nginx 支持空的通配 include，因此可以先更新模板再安装服务。

## 验证

```bash
python3 -m unittest discover -s tests -p 'test_subscription.py' -v
ssh dmit systemctl status cdn-subscription --no-pager
```

上线后还需从外网检查：正确 token 返回可解析订阅；无 token/错误 token 返回 403；两次刷新主 IP 不同；手机和路由器互不影响；响应含 no-store 且 Cloudflare 不返回 HIT；原网站和旧 `/sub/` 仍可用。最终由手机和家庭宽带验证真实访问。

## 当前部署记录

2026-11-25 已部署到 `dmit`。服务 active 且已启用开机启动，nginx 配置检查通过，S-UI 主进程未重启。配置备份位于 `/var/backups/nongli-cdn/20261125T051751Z-c3f3221d`。

外网已验证：两种设备均获得 4 个 CDN 节点，刷新主 IP 变化且互不影响；UUID、TLS、WS 参数正确；无 token/错误 token 返回 403；Cloudflare 返回 DYNAMIC、响应包含 no-store；原网站和旧 HTTP 订阅均返回 200。用户已确认 iPhone 小火箭订阅生效，手机网络的延迟仍需在设备端优选；尚未从家庭宽带验证。
