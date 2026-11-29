# 独立 Antigravity App 的 HTTP 代理

日期：2026-11-28。对象：`/Applications/Antigravity.app`，版本 2.36.0。

独立 App 和 Antigravity IDE 是两款应用。IDE 的 `http.proxy` 用户设置不会自动配置独立 App。本次独立 App 的 Go 后台没有代理变量，Google OAuth 和模型列表刷新持续超时；系统代理已经开启，也不能据此判断 Go 后台已使用它。

## 已应用的配置

独立 App 自带登录 shell 环境读取功能。它启动时运行交互式登录 shell，并设置 `ANTIGRAVITY_RESOLVING_ENVIRONMENT=1`，然后把读到的环境交给 Go 后台。

`~/.zshrc` 顶部已加入：

```zsh
# >>> sb Antigravity App proxy >>>
if [[ "${ANTIGRAVITY_RESOLVING_ENVIRONMENT:-}" == 1 && -r "$HOME/.config/sing-box/antigravity-proxy.zsh" ]]; then
    source "$HOME/.config/sing-box/antigravity-proxy.zsh"
fi
# <<< sb Antigravity App proxy <<<
```

被加载的 `antigravity-proxy.zsh` 按要求简化为固定 HTTP 代理：

```zsh
export http_proxy="http://127.0.0.1:10887"
export https_proxy="$http_proxy"
export all_proxy="$http_proxy"
export HTTP_PROXY="$http_proxy"
export HTTPS_PROXY="$http_proxy"
export ALL_PROXY="$http_proxy"
export no_proxy="localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,.lan${no_proxy:+,$no_proxy}${NO_PROXY:+,$NO_PROXY}"
export NO_PROXY="$no_proxy"
```

脚本不检查 sb 模式、PID 或运行配置。调用条件只在 `.zshrc` 中限制为 App 的原生环境读取流程，普通终端不会自动加载这份设置。回环地址绕过代理，保证 App 能访问自己的本机后台。

## 使用

1. 启动 `sb mixed` 或 `sb claude`，让 `127.0.0.1:10887` 入口可用。
2. 正常点击 Antigravity 图标启动；从 Dock 启动也会读取上述环境。
3. 如果 App 在配置修改前已运行，正常退出并重新打开一次，让 Go 后台重新继承环境。

mixed 与 claude 共用同一个代理入口，因此两者切换时无需修改 App 设置。claude 使用仓库中的 Google、Antigravity 和 Google 加密 DNS 分流规则。

固定端口为 `10887`。若今后修改 sb 的监听端口，需要同步修改脚本第一行并重启 App。sb 停止后，已运行进程仍持有启动时的代理环境；脚本不会动态清除运行中进程的变量。

## 实际验证

不是只测试 curl：本次正常重启了独立 App，并读取其 Go 后台实际继承的代理环境；通过 App 自己的本机只读 `GetUserStatus` 接口验证账号状态。未输出账号信息或 token。

| 模式 | Go 后台 HTTPS_PROXY | 账号状态接口 | Google DoH |
| --- | --- | --- | --- |
| mixed | `http://127.0.0.1:10887` | HTTP 200，有用户状态 | HTTP 200，DNS Status=0 |
| claude | `http://127.0.0.1:10887` | HTTP 200，有用户状态 | HTTP 200，DNS Status=0 |

验证 claude 时再次正常重启 App，以确认该模式下的原生环境读取也生效。测试结束后已恢复原有 mixed 运行配置，后台账号状态接口仍返回 200；节点、系统 DNS 和登录、项目数据保持原样。

简化脚本后另行核对了真实登录 shell：App 标记开启时，大小写 HTTP/HTTPS/ALL_PROXY 均为固定 HTTP 地址；标记关闭的干净 shell 没有自动新增代理变量。shell 语法检查通过。

## 备份与回滚

- 原 `~/.zshrc` 备份：`backups/antigravity-app-proxy-20261128-181910/zshrc.before`。
- 两种模式的运行配置备份和验证摘要：`backups/antigravity-app-mode-check-20261128-184616/`。

回滚时删除 `.zshrc` 中上述标记包围的配置块，保留其他 shell 配置，再正常退出并从 Dock 重新打开 App。备份目录和 shell 配置备份文件分别使用 700、600 权限。

本次没有修改 App 的签名安装包或 macOS 全局 GUI 环境变量。IDE 的独立修复记录见 [Antigravity IDE 代理排查](antigravity-ide-proxy-troubleshooting.md)。
