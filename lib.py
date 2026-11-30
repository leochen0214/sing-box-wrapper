#!/usr/bin/env python3
"""sb 的 Python 工具库：每个子命令对应一个 verb，由 sb 脚本调用。

用法: python3 lib.py <verb> [args...]
"""
from __future__ import annotations

import argparse
import base64
import copy
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from template_sync import merge_defaults
from corp_network import apply_corp_network


# ──────────────────────────── 平台抽象 ────────────────────────────

def _detect_sys_dns() -> str | None:
    """系统当前的首选 DNS（DHCP 分配的，用于解析公司内网）。
    macOS: scutil --dns 输出 nameserver[0]。
    Linux: 读 /etc/resolv.conf 第一条 nameserver；systemd-resolved 下是 127.0.0.53，
           sing-box 会再走它转发，OK。
    跳过 CGNAT (100.64.0.0/10) 范围的 DNS —— 这些通常是 Tailscale MagicDNS /
    公司 ZTNA 类虚拟接口上的 DNS，但 sing-box 的 direct 出站绑了 default_interface=en0
    时根本路由不到 utun*，会卡到 DNS 超时（实际现象：百度等国内站全 502）。
    返回 None 表示没拿到 → build_run_config 里会落回模板默认 (223.5.5.5)。
    """
    import ipaddress
    candidate = None
    try:
        if sys.platform == 'darwin':
            out = subprocess.check_output(
                ['scutil', '--dns'], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                if 'nameserver[0]' in line:
                    candidate = line.split(':')[-1].strip()
                    break
        else:  # linux / 其它 unix
            with open('/etc/resolv.conf') as f:
                for line in f:
                    s = line.strip()
                    if s.startswith('nameserver'):
                        parts = s.split()
                        if len(parts) >= 2:
                            candidate = parts[1]
                            break
    except Exception:
        return None
    if candidate:
        try:
            if ipaddress.ip_address(candidate) in ipaddress.ip_network('100.64.0.0/10'):
                return None  # CGNAT，几乎一定是 Tailscale/VPN 虚拟解析器
        except ValueError:
            pass
    return candidate


def _dns_server_host(server: str) -> str:
    """Return the hostname/IP part of a sing-box DNS server address."""
    parsed = urllib.parse.urlparse(server)
    if parsed.hostname:
        return parsed.hostname
    return server.rsplit(':', 1)[0].strip('[]')


def _is_domain_server_address(server: str) -> bool:
    host = _dns_server_host(server)
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def _add_dns_domain_resolvers(config: dict) -> None:
    servers = config.get('dns', {}).get('servers', [])
    bootstrap = next(
        (
            s.get('tag')
            for s in servers
            if s.get('tag') and not _is_domain_server_address(str(s.get('server', '')))
        ),
        None,
    )
    if not bootstrap:
        return
    for server in servers:
        address = str(server.get('server', ''))
        if _is_domain_server_address(address) and server.get('tag') != bootstrap:
            server.setdefault('domain_resolver', bootstrap)


# ───────────────────────────── init ─────────────────────────────

def _system_dns_path(dir_path: str) -> str:
    return os.path.join(dir_path, '.system-dns-before-sb.json')


def cmd_system_dns_save(dir_path: str) -> None:
    """Save macOS physical network services' DNS settings before changing them."""
    if sys.platform != 'darwin':
        return
    path = _system_dns_path(dir_path)
    state = {}
    if os.path.exists(path):
        with open(path) as f:
            state = json.load(f)
    order = subprocess.check_output(['networksetup', '-listnetworkserviceorder'], text=True)
    service = None
    for line in order.splitlines():
        match = re.match(r'^\(\d+\) (.+)$', line)
        if match:
            service = match.group(1)
        elif line.startswith('('):
            device = re.search(r'Device: (en\d+)\)', line)
            if service and device and service not in state:
                raw = subprocess.check_output(['networksetup', '-getdnsservers', service], text=True).strip()
                if "aren't any DNS Servers" in raw:
                    state[service] = []
                else:
                    servers = raw.splitlines()
                    for server in servers:
                        ipaddress.ip_address(server.strip())
                    state[service] = servers
            service = None
    if not state:
        raise RuntimeError('没有找到可设置 DNS 的物理网络服务')
    # open existing files without truncating permissions; new snapshots are private.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write('\n')


def _set_system_dns(service: str, servers: list[str]) -> None:
    args = ['networksetup', '-setdnsservers', service, *(servers or ['Empty'])]
    if os.geteuid() != 0:
        args = ['sudo', '-n', *args]
    subprocess.run(args, check=True)


def cmd_system_dns_restore(dir_path: str) -> None:
    path = _system_dns_path(dir_path)
    if sys.platform != 'darwin' or not os.path.exists(path):
        return
    with open(path) as f:
        state = json.load(f)
    errors = []
    for service, servers in state.items():
        try:
            _set_system_dns(service, servers)
        except subprocess.CalledProcessError:
            errors.append(service)
    if errors:
        raise RuntimeError('恢复 DNS 失败，保留恢复文件: ' + ', '.join(errors))
    os.unlink(path)
    print('系统 DNS 已恢复')


def cmd_system_dns_enable(dir_path: str) -> None:
    if sys.platform != 'darwin':
        return
    cmd_system_dns_save(dir_path)
    path = _system_dns_path(dir_path)
    with open(path) as f:
        state = json.load(f)
    try:
        for service in state:
            _set_system_dns(service, ['127.0.0.1'])
    except Exception:
        cmd_system_dns_restore(dir_path)
        raise
    print('系统 DNS → 127.0.0.1:53 → sing-box → 代理 DNS')


def cmd_local_dns_enabled(run_config: str) -> None:
    with open(run_config) as f:
        config = json.load(f)
    enabled = any(
        ib.get('tag') == 'dns-in' and ib.get('listen') == '127.0.0.1' and ib.get('listen_port') == 53
        for ib in config.get('inbounds', [])
    )
    if not enabled:
        sys.exit(1)


def _read_env(env_file: str) -> dict[str, str]:
    """命名 profile 继承同目录 .env，显式设置的字段优先。"""
    env: dict[str, str] = {}
    default_env = os.path.join(os.path.dirname(os.path.abspath(env_file)), '.env')
    if os.path.basename(env_file).startswith('.env.') and os.path.isfile(default_env):
        env.update(_read_env(default_env))
    with open(env_file) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, sep, value = line.partition('=')
            if sep:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                env[key.strip()] = value
    return env


def cmd_env_get(env_file: str, key: str) -> None:
    print(_read_env(env_file).get(key, ''))


def _write_config(config: dict, path: str, check_dir: str | None = None) -> None:
    """先校验临时文件，再原子替换；失败时保留原配置。"""
    path = os.path.abspath(path)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', prefix='.sb-config-', suffix='.json',
            dir=os.path.dirname(path), delete=False,
        ) as f:
            tmp = f.name
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.write('\n')
        if check_dir is not None:
            result = subprocess.run(
                ['sing-box', 'check', '-c', tmp, '-D', os.path.abspath(check_dir)],
                capture_output=True, text=True,
            )
            if result.returncode:
                raise ValueError(f'配置校验失败：{result.stderr.strip() or result.stdout.strip()}')
        os.replace(tmp, path)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def _read_profiles(config_path: str) -> tuple[str, dict]:
    path = os.path.join(os.path.dirname(os.path.abspath(config_path)), '.sb-profiles.json')
    if not os.path.exists(path):
        return path, {'version': 1, 'profiles': {}}
    with open(path) as f:
        registry = json.load(f)
    if not isinstance(registry, dict) or registry.get('version') != 1 or not isinstance(registry.get('profiles'), dict):
        raise ValueError(f'{path} 的配置来源登记格式无效')
    return path, registry


def _register_profile(config_path: str, profile: dict | None) -> None:
    """由生成入口登记来源；不从文件名、节点名或环境文件推断。"""
    path, registry = _read_profiles(config_path)
    name = os.path.basename(config_path)
    if profile is None:
        registry['profiles'].pop(name, None)
    else:
        registry['profiles'][name] = profile
    _write_config(registry, path)


def _write_generated_config(config: dict, path: str, profile: dict, check_dir: str) -> None:
    # 两个文件不能一起原子替换；中间状态明确禁止同步，防止新订阅沿用旧 VPS 登记。
    _, registry = _read_profiles(path)
    previous = registry['profiles'].get(os.path.basename(path))
    _register_profile(path, {'source': 'pending'})
    try:
        _write_config(config, path, check_dir=check_dir)
    except (ValueError, OSError):
        _register_profile(path, previous)
        raise
    _register_profile(path, profile)


def _bound_outbounds(config: dict, profile: dict) -> list[dict]:
    bindings = profile.get('ip_outbounds')
    if not isinstance(bindings, dict) or not bindings:
        raise ValueError('自建配置没有有效的 VPS_IP 出站绑定，请重新执行 sb init')
    managed = []
    for tag, expected_type in bindings.items():
        matches = [ob for ob in config.get('outbounds', []) if ob.get('tag') == tag]
        if len(matches) != 1 or matches[0].get('type') != expected_type or 'server' not in matches[0]:
            raise ValueError(f'已登记的 VPS_IP 出站 {tag} 缺失、重复或类型改变，请重新执行 sb init')
        managed.append(matches[0])
    return managed


def _vps_address(env: dict[str, str], env_file: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        return ipaddress.ip_address(env.get('VPS_IP', ''))
    except ValueError:
        raise ValueError(f'{env_file} 中的 VPS_IP 必须是有效的 IPv4 或 IPv6 地址') from None


def _apply_vps_ip(config: dict, managed: list[dict], address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """只修改已绑定的出站及对应 TUN 排除地址，不读取或写入文件。"""
    server = str(address)
    new_cidr = f'{server}/{address.max_prefixlen}'
    old_cidrs = {'${VPS_IP}/32', '${VPS_IP}/128'}
    changed = False
    for ob in managed:
        old_server = ob.get('server', '')
        try:
            old_address = ipaddress.ip_address(old_server)
            old_cidrs.add(f'{old_address}/{old_address.max_prefixlen}')
        except ValueError:
            pass
        if old_server != server:
            ob['server'] = server
            changed = True
    for ib in config.get('inbounds', []):
        if ib.get('type') != 'tun':
            continue
        old_excludes = ib.get('route_exclude_address', [])
        excludes = [cidr for cidr in old_excludes if cidr not in old_cidrs]
        if new_cidr not in excludes:
            excludes.append(new_cidr)
        # 保持已有顺序，避免仅因当前 IP 排除项的位置变化而反复写文件。
        if set(excludes) != set(old_excludes):
            ib['route_exclude_address'] = excludes
            changed = True
    return changed


def _load_synced_config(base_config: str, check_dir: str | None = None) -> dict:
    with open(base_config) as f:
        config = json.load(f)
    _, registry = _read_profiles(base_config)
    profile = registry['profiles'].get(os.path.basename(base_config))
    if profile is None:
        return config  # 未登记的外部配置不自动修改。
    if not isinstance(profile, dict):
        raise ValueError('配置来源登记格式无效')
    source = profile.get('source')
    if source == 'subscription':
        return config
    if source == 'pending':
        raise ValueError('配置生成尚未完成，请重新执行原来的 sb init 或 sb sub 命令')
    if source != 'vps' or not isinstance(profile.get('env'), str) or not profile['env']:
        raise ValueError('配置来源或环境文件登记无效')

    managed = _bound_outbounds(config, profile)
    config_dir = os.path.dirname(os.path.abspath(base_config))
    env_file = os.path.join(config_dir, profile['env'])
    address = _vps_address(_read_env(env_file), env_file)
    original = copy.deepcopy(config)
    # Update old host exclusions before a template merge changes their node's server.
    ip_changed = _apply_vps_ip(config, managed, address)
    next_profile = copy.deepcopy(profile)
    metadata = profile.get('template')
    if metadata is not None:
        if not isinstance(metadata, dict) or not isinstance(metadata.get('path'), str) or not isinstance(metadata.get('defaults'), dict):
            raise ValueError('模板基线登记无效，请运行 sb sync-template 重新登记')
        template_path = os.path.join(config_dir, metadata['path'])
        updated, bindings = _render_template_config(env_file, template_path)
        if bindings != profile['ip_outbounds']:
            raise ValueError('模板改变了 VPS_IP 出站绑定，请检查后运行 sb init 重新生成')
        config, conflicts = merge_defaults(metadata['defaults'], config, updated)
        next_profile['template']['defaults'] = updated
        if conflicts:
            print('模板更新保留本地修改：' + ', '.join(conflicts), file=sys.stderr)
        managed = _bound_outbounds(config, next_profile)
    ip_changed = _apply_vps_ip(config, managed, address) or ip_changed
    if metadata is not None and (config != original or next_profile != profile):
        _commit_template_sync(config, base_config, original, next_profile,
                              check_dir or os.path.dirname(os.path.abspath(__file__)))
    elif ip_changed:
        # sb 的运行目录是脚本目录，与 -c 配置文件所在目录无关。
        _write_config(config, base_config, check_dir=check_dir or os.path.dirname(os.path.abspath(__file__)))
    if ip_changed:
        print(f'已同步 {os.path.basename(base_config)} 的 VPS_IP → {address}', file=sys.stderr)
    return config


def cmd_sync_config(base_config: str) -> None:
    _load_synced_config(base_config)


def _render_template_config(env_file: str, tpl_file: str) -> tuple[dict, dict]:
    env = _read_env(env_file)
    address = _vps_address(env, env_file)
    env['VPS_IP'] = str(address)

    # CDN_UUID fallback 到 VLESS_UUID
    if 'CDN_UUID' not in env or not env['CDN_UUID']:
        env['CDN_UUID'] = env.get('VLESS_UUID', '')

    with open(tpl_file) as f:
        content = f.read()
    template = json.loads(content)
    # 绑定来自模板中的显式变量，节点名称仅作为已登记出站的标识。
    bindings = {ob['tag']: ob['type'] for ob in template.get('outbounds', [])
                if ob.get('server') == '${VPS_IP}'}

    def replace_var(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in env:
            print(f"  Warning: ${{{key}}} 未在 .env 中定义", file=sys.stderr)
            return m.group(0)
        return env[key]

    content = re.sub(r'\$\{(\w+)\}', replace_var, content)
    config = json.loads(content)
    if address.version == 6:
        for ib in config.get('inbounds', []):
            if ib.get('type') == 'tun':
                ib['route_exclude_address'] = [
                    f'{address}/128' if cidr == f'{address}/32' else cidr
                    for cidr in ib.get('route_exclude_address', [])
                ]

    # 如果 shadowtls 密码为空，移除相关 outbound 并简化 proxy
    ss_pw = env.get('SS_CLIENT_PASSWORD', '')
    if not ss_pw:
        remove_tags = {'proxy', 'proxy-shadowtls', 'shadowtls-out', 'proxy-reality'}
        kept = [ob for ob in config['outbounds'] if ob.get('tag') not in remove_tags]
        reality = next((ob for ob in config['outbounds'] if ob.get('tag') == 'proxy-reality'), None)
        if reality:
            reality['tag'] = 'proxy'
            kept.insert(0, reality)
        config['outbounds'] = kept
        reality_binding = bindings.get('proxy-reality')
        bindings = {tag: kind for tag, kind in bindings.items() if tag not in remove_tags}
        if reality and reality_binding:
            bindings['proxy'] = reality_binding

    _add_dns_domain_resolvers(config)

    return config, bindings


def _commit_template_sync(config: dict, base_config: str, original: dict, profile: dict, check_dir: str) -> None:
    """Validate before writes. Config-first commit allows a conservative retry after interruption."""
    with tempfile.TemporaryDirectory(prefix='sb-template-check-') as folder:
        _write_config(config, os.path.join(folder, 'config.json'), check_dir=check_dir)
    with open(base_config) as handle:
        if json.load(handle) != original:
            raise ValueError('同步期间基础配置发生变化，请重试；未覆盖其他修改')
    directory = os.path.dirname(os.path.abspath(base_config))
    backup = tempfile.mkdtemp(prefix='template-sync-', dir=_backup_directory(directory))
    for path in (base_config, _read_profiles(base_config)[0]):
        if os.path.exists(path):
            with open(path, 'rb') as source, open(os.path.join(backup, os.path.basename(path)), 'xb') as target:
                os.chmod(target.name, 0o600)
                target.write(source.read())
    if config != original:
        _write_config(config, base_config)
    # If interrupted here, the old baseline conservatively preserves local values on retry.
    _register_profile(base_config, profile)
    print(f'模板同步已校验，备份：{backup}', file=sys.stderr)


def _backup_directory(directory: str) -> str:
    path = os.path.join(directory, 'backups')
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def cmd_sync_template(base_config: str, tpl_file: str) -> None:
    _, registry = _read_profiles(base_config)
    profile = registry['profiles'].get(os.path.basename(base_config))
    if not isinstance(profile, dict) or profile.get('source') != 'vps':
        raise ValueError('仅支持已登记的自建配置；机场订阅和外部配置不会自动跟随模板')
    if profile.get('template') is not None:
        _load_synced_config(base_config)
        print('模板已同步；下次启动时将自动生成新的运行时配置')
        return
    directory = os.path.dirname(os.path.abspath(base_config))
    with open(base_config) as handle:
        current = json.load(handle)
    _bound_outbounds(current, profile)
    defaults, bindings = _render_template_config(os.path.join(directory, profile['env']), tpl_file)
    if bindings != profile['ip_outbounds']:
        raise ValueError('模板与现有 VPS_IP 出站绑定不同，请指定原模板或检查后运行 sb init')
    profile = copy.deepcopy(profile)
    profile['template'] = {'path': os.path.relpath(os.path.abspath(tpl_file), directory), 'defaults': defaults}
    _commit_template_sync(current, base_config, current, profile, os.path.dirname(os.path.abspath(__file__)))
    print('已登记模板基线并保留现有配置差异；以后模板变化会在启动时自动合并')


def cmd_init_config(env_file: str, tpl_file: str, out_file: str) -> None:
    config, bindings = _render_template_config(env_file, tpl_file)

    profile = {
        'source': 'vps',
        'env': os.path.relpath(os.path.abspath(env_file), os.path.dirname(os.path.abspath(out_file))),
        'ip_outbounds': bindings,
        'template': {
            'path': os.path.relpath(os.path.abspath(tpl_file), os.path.dirname(os.path.abspath(out_file))),
            'defaults': copy.deepcopy(config),
        },
    }
    _bound_outbounds(config, profile)
    _write_generated_config(config, out_file, profile, os.path.dirname(os.path.abspath(tpl_file)))


# ──────────────────────── import (远程脚本) ────────────────────────
# 在 VPS 上执行，通过 ssh stdin 传入。保持为普通字符串常量，避免 heredoc。

REMOTE_IMPORT_SCRIPT = r'''import sqlite3, json, sys
db = "/usr/local/s-ui/db/s-ui.db"
conn = sqlite3.connect(db)
result = {}
row = conn.execute("SELECT config FROM clients LIMIT 1").fetchone()
if row and row[0]:
    client = json.loads(row[0])
    result["VLESS_UUID"] = client.get("vless", {}).get("uuid", "")
    result["SHADOWTLS_PASSWORD"] = client.get("shadowtls", {}).get("password", "")
    ss_client = client.get("shadowsocks16", {}).get("password", "")
    if ss_client:
        result["SS_CLIENT_PASSWORD"] = f"{ss_client}:{ss_client}"
for row in conn.execute("SELECT tag, out_json, options FROM inbounds"):
    tag, out_json_raw, options_raw = row
    out_json = json.loads(out_json_raw) if out_json_raw else {}
    options = json.loads(options_raw) if options_raw else {}
    if tag == "vless-reality":
        tls = out_json.get("tls", {})
        reality = tls.get("reality", {})
        result["REALITY_PUBLIC_KEY"] = reality.get("public_key", "")
        result["REALITY_SHORT_ID"] = reality.get("short_id", "")
        result["REALITY_SNI"] = tls.get("server_name", "")
    elif tag == "shadowtls-in":
        result["SHADOWTLS_SNI"] = options.get("handshake", {}).get("server", "")
    elif tag == "vless-ws-in":
        result["CDN_DOMAIN"] = out_json.get("tls", {}).get("server_name", "")
conn.close()
result.setdefault("SHADOWTLS_SNI", "")
result.setdefault("CDN_DOMAIN", "")
for k, v in result.items():
    print(f"{k}={v}")
'''


def cmd_remote_import_script() -> None:
    sys.stdout.write(REMOTE_IMPORT_SCRIPT)


# ───────────────────────────── log ─────────────────────────────

def cmd_log_get(base_config: str) -> None:
    with open(base_config) as f:
        print(json.load(f)['log']['level'])


def cmd_log_set(base_config: str, level: str) -> None:
    with open(base_config) as f:
        c = json.load(f)
    c['log']['level'] = level
    with open(base_config, 'w') as f:
        json.dump(c, f, indent=2, ensure_ascii=False)


# ───────────────────────────── cdn ─────────────────────────────

def cmd_cdn_current(base_config: str) -> None:
    """打印当前 proxy-cdn 的 IP 和 Host 域名，空格分隔。"""
    with open(base_config) as f:
        c = json.load(f)
    for ob in c['outbounds']:
        if ob.get('tag') == 'proxy-cdn':
            ip = ob.get('server', '')
            domain = ob.get('transport', {}).get('headers', {}).get('Host', '')
            print(ip, domain)
            return


def cmd_cdn_set_ip(base_config: str, ip: str) -> None:
    # Legacy internal entry point must not bypass full verification/rollback.
    from cdn import main as cdn_main
    raise SystemExit(cdn_main(['--root', os.path.dirname(os.path.abspath(__file__)),
                              '--config', os.path.abspath(base_config), 'set', ip]))


CDN_FALLBACK_IPS = (
    '104.16.0.1 141.101.114.1 162.159.0.1 172.67.0.1 103.21.244.1 '
    '108.162.192.1 173.245.48.1 188.114.96.1 190.93.240.1 198.41.128.1'
)


def cmd_cdn_fetch_ips() -> None:
    """从 Cloudflare 拉取 IP 段并输出每段首个可用 IP；失败时输出内置列表。"""
    ips: list[str] = []
    try:
        req = urllib.request.Request(
            'https://www.cloudflare.com/ips-v4',
            headers={'User-Agent': 'sing-box'}
        )
        raw = urllib.request.urlopen(req, timeout=5).read().decode()
        for line in raw.splitlines():
            line = line.strip()
            if not re.match(r'^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$', line):
                continue
            try:
                net = ipaddress.ip_network(line)
                ips.append(str(net.network_address + 1))
            except ValueError:
                continue
    except Exception:
        pass
    print(' '.join(ips) if ips else CDN_FALLBACK_IPS)


def cmd_cdn_ms(seconds: str) -> None:
    """秒 → 毫秒（curl %{time_connect} 解析）。"""
    try:
        v = float(seconds or 0)
        print(int(v * 1000) if v > 0 else 0)
    except Exception:
        print(0)


# ──────────────────────────── check ────────────────────────────

def cmd_check_vps_ips(base_config: str) -> None:
    """输出配置中出现的 VPS IP，每行一个（跳过 proxy-cdn）。"""
    c = _load_synced_config(base_config)
    seen: set[str] = set()
    for ob in c.get('outbounds', []):
        ip = ob.get('server', '')
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            continue
        if ip not in seen and ob.get('tag', '') != 'proxy-cdn':
            seen.add(ip)
            print(ip)


def cmd_check_ports(ip: str) -> None:
    ports = [443, 8443, 22]
    blocked_count = 0
    for port in ports:
        family = socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(5)
        start = time.time()
        try:
            s.connect((ip, port))
            ms = (time.time() - start) * 1000
            print(f'  :{port:<5}  ✓ {ms:.0f}ms')
            s.close()
        except socket.timeout:
            print(f'  :{port:<5}  ✗ 超时')
            blocked_count += 1
        except ConnectionRefusedError:
            print(f'  :{port:<5}  ✗ 拒绝连接（端口未开放）')
        except Exception as e:
            print(f'  :{port:<5}  ✗ {e}')
            blocked_count += 1

    print()
    if blocked_count == len(ports):
        print(f'结论: {ip} 大概率被封（所有端口不可达）')
    elif blocked_count > 0:
        print(f'结论: {ip} 部分端口不可达，可能被针对性封端口')
    else:
        print(f'结论: {ip} 未被封，如果代理不通则是协议被 DPI 识别')


# ──────────────────────────── update ────────────────────────────

RULESET_FILES = [
    'geosite-private',
    'geosite-cn',
    'geosite-geolocation-cn',
    'geosite-category-ads-all',
    'geosite-google',
    'geoip-cn',
]


def cmd_update_ruleset_list() -> None:
    print(' '.join(RULESET_FILES))


def cmd_count_rules(tmp_json: str) -> None:
    """统计 sing-box rule-set decompile 输出的规则条数。"""
    try:
        with open(tmp_json) as f:
            rules = json.load(f)['rules']
        total = sum(
            len(v) for r in rules for k, v in r.items() if isinstance(v, list)
        )
        print(total)
    except Exception:
        print('?')


# ──────────────────────── build-run-config ────────────────────────

def _read_domain_matchers(dir_path: str, filename: str) -> dict[str, list[str]]:
    """普通条目保持后缀匹配；含 * 的条目转换为完整域名的 RE2 正则。"""
    path = os.path.join(dir_path, filename)
    if not os.path.isfile(path):
        return {}
    suffixes, patterns = [], []
    with open(path) as f:
        for line in f:
            domain = line.strip()
            if not domain or domain.startswith('#'):
                continue
            if '*' in domain:
                escaped = re.escape(domain.rstrip('.')).replace(r'\*', '.*')
                patterns.append('(?i)^' + escaped + r'\.?$')
            else:
                suffixes.append(domain)
    return {key: values for key, values in
            (('domain_suffix', suffixes), ('domain_regex', patterns)) if values}


def _add_google_proxy_policy(config: dict, dir_path: str) -> None:
    """Google 域名先于国内直连规则匹配；兼容已有及外部基础配置。"""
    route = config.setdefault('route', {})
    tag = 'geosite-google'
    if not any(rs.get('tag') == tag for rs in route.get('rule_set', [])):
        path = 'ruleset/' + tag + '.srs'
        if not os.path.isfile(os.path.join(dir_path, path)):
            return
        route.setdefault('rule_set', []).append({
            'tag': tag, 'type': 'local', 'format': 'binary', 'path': path,
        })
    rules = route.setdefault('rules', [])
    proxy_rule = {'rule_set': [tag], 'outbound': 'proxy'}
    if proxy_rule not in rules:
        # 域名规则必须先于 resolve，且不能被 CN、私网或公司默认出口抢先。
        index = next((i for i, r in enumerate(rules)
                      if r.get('action') == 'resolve' or
                      r.get('outbound') in ('direct', 'corp-proxy')), len(rules))
        rules.insert(index, proxy_rule)
    dns = config.get('dns', {})
    if any(s.get('tag') == 'remote' for s in dns.get('servers', [])):
        dns_rule = {'rule_set': [tag], 'server': 'remote'}
        dns_rules = dns.setdefault('rules', [])
        if dns_rule not in dns_rules:
            index = next((i for i, r in enumerate(dns_rules)
                          if r.get('server') and r['server'] != 'remote'), len(dns_rules))
            dns_rules.insert(index, dns_rule)


def cmd_build_run_config(
    base_config: str,
    run_config: str,
    dir_path: str,
    cmd: str,
    default_iface: str,
) -> None:
    config = _load_synced_config(base_config, check_dir=dir_path)

    # 读取域名文件注入自定义路由规则（编辑后重启即生效，无需 sb init）
    proxy_match = _read_domain_matchers(dir_path, 'proxy-domains.txt')
    direct_match = _read_domain_matchers(dir_path, 'direct-domains.txt')
    if any(s.get('tag') == 'remote' for s in config.get('dns', {}).get('servers', [])):
        config['dns'].setdefault('rules', [])[0:0] = [
            *([dict(proxy_match, server='remote')] if proxy_match else []),
            {'domain_keyword': ['datadog', 'sentry', 'sift'], 'server': 'remote'},
        ]
    rules = config.get('route', {}).get('rules', [])
    proxy_rule = dict(proxy_match, outbound='proxy') if proxy_match else None
    if proxy_rule:
        idx = next((i for i, r in enumerate(rules) if 'geoip-cn' in r.get('rule_set', [])), len(rules))
        rules.insert(idx, proxy_rule)
    if direct_match:
        idx = next((i for i, r in enumerate(rules) if 'geosite-cn' in r.get('rule_set', [])), len(rules) - 1)
        rules.insert(idx + 1, dict(direct_match, outbound='direct'))

    default_iface_val = default_iface or None
    resolve_strategy = config.get('dns', {}).get('strategy', 'prefer_ipv4')

    # 桌面模式提供本机 DNS；系统解析也能进入代理，而不依赖应用使用 SOCKS。
    # 仅在生成桌面运行配置时添加，避免导出到 iOS。
    local_dns = {'type': 'direct', 'tag': 'dns-in', 'listen': '127.0.0.1', 'listen_port': 53}
    config['inbounds'] = [ib for ib in config['inbounds'] if ib.get('tag') != 'dns-in'] + [local_dns]
    dns_resolver = config.get('route', {}).get('default_domain_resolver')
    claude_rules = [
        {'outbound': 'proxy', 'domain_keyword': ['datadog', 'sentry', 'sift']},
        {'outbound': 'proxy', 'ip_cidr': ['160.79.104.0/21', '2607:6bc0::/32']},
    ]
    # 应用的 DoH/DoT 请求不会进入 sb 自身的 DNS detour；固定 IP 也需单独分流。
    encrypted_dns_rules = [{
        'network': 'tcp', 'port': [443, 853],
        'ip_cidr': ['8.8.8.8/32', '8.8.4.4/32',
                    '2001:4860:4860::8888/128', '2001:4860:4860::8844/128'],
        'outbound': 'proxy',
    }]
    # DNS 入口与 Claude 强制规则必须先于私网、广告和国内直连规则。
    rules.insert(0, {'inbound': ['dns-in'], 'action': 'hijack-dns'})
    if proxy_rule:
        rules.remove(proxy_rule)
    insert_at = next((i for i, r in enumerate(rules) if r.get('action', 'route') not in ('sniff', 'hijack-dns')), len(rules))
    rules[insert_at:insert_at] = encrypted_dns_rules + ([proxy_rule] if proxy_rule else []) + claude_rules

    # 清理遗留的 _cdn_enabled 字段（若历史 config.json 还残留），不影响功能
    config.pop('_cdn_enabled', None)

    if cmd == 'mixed':
        config['inbounds'] = [ib for ib in config['inbounds'] if ib['type'] != 'tun']
        # 重排路由规则：域名规则在前 → resolve → IP 规则在后
        # resolve 会将域名替换为 IP，之后域名规则不再匹配，所以必须先检查域名规则
        old_rules = config['route']['rules']
        domain_rules = []
        ip_rules = []
        for r in old_rules:
            if r.get('ip_is_private') or r.get('ip_cidr') or any('geoip' in rs for rs in r.get('rule_set', [])):
                ip_rules.append(r)
            else:
                domain_rules.append(r)
        config['route']['rules'] = domain_rules + [{'action': 'resolve', 'strategy': resolve_strategy}] + ip_rules
        if default_iface_val:
            config['route'].pop('auto_detect_interface', None)
            config['route']['default_interface'] = default_iface_val
    elif cmd == 'claude':
        config['inbounds'] = [ib for ib in config['inbounds'] if ib['type'] != 'tun']
        # 检测公司 PAC 代理（macOS 专属，从 networksetup 拿 PAC URL → 解析 PROXY host:port）
        # Linux 上没有等价机制，跳过。如需支持可后续在 .env 加 CORP_PAC_URL 字段。
        corp_proxy = None
        if sys.platform == 'darwin':
            try:
                pac_url = subprocess.check_output(
                    ['networksetup', '-getautoproxyurl', 'Wi-Fi'], text=True)
                pac_match = re.search(r'URL:\s*(http\S+)', pac_url)
                if pac_match:
                    pac_content = urllib.request.urlopen(pac_match.group(1), timeout=3).read().decode()
                    proxy_match = re.search(r'PROXY\s+([\w.-]+):(\d+)', pac_content)
                    if proxy_match:
                        corp_proxy = (proxy_match.group(1), int(proxy_match.group(2)))
            except Exception:
                pass
        # 保留基础配置的 DNS 策略，不能因切换模式恢复本地解析。
        route_final = 'direct'
        if corp_proxy:
            config['outbounds'].append({
                'type': 'http', 'tag': 'corp-proxy',
                'server': corp_proxy[0], 'server_port': corp_proxy[1]
            })
            route_final = 'corp-proxy'
        route_iface = (
            {'default_interface': default_iface_val}
            if default_iface_val else {'auto_detect_interface': True}
        )
        config['route'] = {
            **route_iface,
            **({'default_domain_resolver': dns_resolver} if dns_resolver else {}),
            # DNS 策略沿用基础配置时，也要保留它引用的 rule-set。
            'rule_set': config.get('route', {}).get('rule_set', []),
            'rules': [
                {'inbound': ['dns-in'], 'action': 'hijack-dns'},
                {'port': 53, 'action': 'hijack-dns'},
                {'action': 'sniff'},
                {'protocol': 'dns', 'action': 'hijack-dns'},
            ] + encrypted_dns_rules + ([dict(direct_match, outbound='direct')] if direct_match else []) + ([proxy_rule] if proxy_rule else []) + claude_rules + [
                {'action': 'resolve', 'strategy': resolve_strategy},
                {'outbound': 'direct', 'ip_is_private': True}
            ],
            'final': route_final
        }

    _add_google_proxy_policy(config, dir_path)
    apply_corp_network(config, dir_path, default_iface)
    _add_dns_domain_resolvers(config)

    _write_config(config, run_config, check_dir=dir_path)


# ──────────────────────────── export ────────────────────────────

GEOSITE_BASE = 'https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set'
GEOIP_BASE = 'https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set'


def cmd_export_ios(base: str, out: str, dir_path: str, sub_url: str) -> None:
    if sub_url:
        with open(base) as f:
            config = json.load(f)
    else:
        config = _load_synced_config(base, check_dir=dir_path)

    # 移除 mixed 入站（iPhone 不需要）
    config['inbounds'] = [ib for ib in config['inbounds'] if ib['type'] != 'mixed']

    # 移除 tun 的 route_exclude_address（SFI 不需要防环路）
    for ib in config['inbounds']:
        if ib['type'] == 'tun':
            ib.pop('route_exclude_address', None)

    # urltest → selector（允许手动切换代理节点），并加入 proxy-cdn
    for ob in config['outbounds']:
        if ob.get('type') == 'urltest':
            ob['type'] = 'selector'
            for key in ['url', 'interval', 'tolerance', 'interrupt_exist_connections']:
                ob.pop(key, None)
            if any(o.get('tag') == 'proxy-cdn' for o in config['outbounds']):
                if 'proxy-cdn' not in ob.get('outbounds', []):
                    ob['outbounds'].append('proxy-cdn')

    # 合并订阅节点（仅在 --sub 时）
    sub_file = os.path.join(dir_path, 'sub.json')
    if sub_url and os.path.isfile(sub_file):
        with open(sub_file) as f:
            sub_nodes = json.load(f)
        if sub_nodes:
            sub_tags = [n['tag'] for n in sub_nodes]
            config['outbounds'] = [
                ob for ob in config['outbounds']
                if ob.get('type') in ('selector', 'direct') or ob.get('tag') in sub_tags
            ] + [n for n in sub_nodes if n['tag'] not in {ob.get('tag') for ob in config['outbounds']}]
            for ob in config['outbounds']:
                if ob.get('type') == 'selector':
                    ob['outbounds'] = sub_tags

    proxy_match = _read_domain_matchers(dir_path, 'proxy-domains.txt')
    direct_match = _read_domain_matchers(dir_path, 'direct-domains.txt')
    rules = config.get('route', {}).get('rules', [])
    if proxy_match:
        idx = next((i for i, r in enumerate(rules) if 'geoip-cn' in r.get('rule_set', [])), len(rules))
        rules.insert(idx, dict(proxy_match, outbound='proxy'))
    if direct_match:
        idx = next((i for i, r in enumerate(rules) if 'geosite-cn' in r.get('rule_set', [])), len(rules) - 1)
        rules.insert(idx + 1, dict(direct_match, outbound='direct'))

    _add_google_proxy_policy(config, dir_path)

    # 移除 1.12+ 字段（SFI 1.11 不支持）
    config.get('route', {}).pop('default_domain_resolver', None)

    # DNS servers: 新版格式(1.12+) → 旧版格式（SFI 兼容）
    # type+server → address (如 type:tcp + server:8.8.8.8 → address:tcp://8.8.8.8)
    for s in list(config.get('dns', {}).get('servers', [])):
        srv_type = s.pop('type', 'udp')
        server = s.pop('server', '')
        server_port = s.pop('server_port', None)
        tls = s.pop('tls', {})
        tls_name = tls.get('server_name', server)
        if srv_type == 'tls' and tls_name != server:
            # 旧版 DNS 没有 tls.server_name；用域名地址并经代理解析它，避免本地 bootstrap。
            bootstrap_tag = s['tag'] + '-bootstrap'
            config['dns']['servers'].append({
                'tag': bootstrap_tag, 'address': f'tcp://{server}',
                'detour': s.get('detour', 'proxy'),
            })
            s['address_resolver'] = bootstrap_tag
            server = tls_name
        if server_port:
            server = f'{server}:{server_port}'
        s['address'] = server if srv_type == 'udp' else f'{srv_type}://{server}'

    # DNS rules: action:reject → server:block
    dns_rules = config.get('dns', {}).get('rules', [])
    need_block = False
    for r in dns_rules:
        if r.get('action') == 'reject':
            r.pop('action')
            r['server'] = 'block'
            need_block = True
    if need_block:
        config['dns']['servers'].append({'tag': 'block', 'address': 'rcode://success'})

    # rule_set: local → remote（iPhone 没有本地 .srs 文件）
    for rs in config.get('route', {}).get('rule_set', []):
        if rs.get('type') == 'local':
            tag = rs['tag']
            rs['type'] = 'remote'
            rs['url'] = (GEOIP_BASE if tag.startswith('geoip') else GEOSITE_BASE) + '/' + tag + '.srs'
            rs.pop('path', None)

    with open(out, 'w') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


# ──────────────────────────── sub-parse ────────────────────────────

def _parse_ss(uri: str) -> dict:
    """ss://base64(method:password)@host:port#name 或 SIP002"""
    uri = uri[5:]
    tag = ''
    if '#' in uri:
        uri, tag = uri.rsplit('#', 1)
        tag = urllib.parse.unquote(tag)
    if '@' in uri:
        userinfo, hostport = uri.rsplit('@', 1)
        try:
            userinfo = base64.b64decode(userinfo + '==').decode()
        except Exception:
            pass
        method, password = userinfo.split(':', 1)
        host, port = hostport.rsplit(':', 1)
    else:
        decoded = base64.b64decode(uri + '==').decode()
        userinfo, hostport = decoded.rsplit('@', 1)
        method, password = userinfo.split(':', 1)
        host, port = hostport.rsplit(':', 1)
    return {'type': 'shadowsocks', 'tag': tag or f'ss-{host}',
            'server': host, 'server_port': int(port),
            'method': method, 'password': password}


def _parse_vmess(uri: str) -> dict:
    """vmess://base64(json)"""
    data = json.loads(base64.b64decode(uri[8:] + '==').decode())
    ob = {'type': 'vmess', 'tag': data.get('ps', f"vmess-{data['add']}"),
          'server': data['add'], 'server_port': int(data['port']),
          'uuid': data['id'], 'security': data.get('scy', 'auto'),
          'alter_id': int(data.get('aid', 0))}
    if data.get('tls') == 'tls':
        ob['tls'] = {'enabled': True, 'server_name': data.get('sni', data.get('host', ''))}
    net = data.get('net', 'tcp')
    if net == 'ws':
        ob['transport'] = {'type': 'ws', 'path': data.get('path', '/'),
                           'headers': {'Host': data.get('host', '')}}
    elif net == 'grpc':
        ob['transport'] = {'type': 'grpc', 'service_name': data.get('path', '')}
    elif net == 'h2':
        ob['transport'] = {'type': 'http', 'host': [data.get('host', '')],
                           'path': data.get('path', '/')}
    return ob


def _parse_vless(uri: str) -> dict:
    """vless://uuid@host:port?params#name"""
    parsed = urllib.parse.urlparse(uri)
    params = dict(urllib.parse.parse_qsl(parsed.query))
    tag = urllib.parse.unquote(parsed.fragment) or f'vless-{parsed.hostname}'
    ob = {'type': 'vless', 'tag': tag,
          'server': parsed.hostname, 'server_port': int(parsed.port),
          'uuid': parsed.username}
    if params.get('flow'):
        ob['flow'] = params['flow']
    security = params.get('security', '')
    if security in ('tls', 'reality'):
        tls = {'enabled': True, 'server_name': params.get('sni', parsed.hostname)}
        if params.get('fp'):
            tls['utls'] = {'enabled': True, 'fingerprint': params['fp']}
        if security == 'reality':
            tls['reality'] = {'enabled': True,
                              'public_key': params.get('pbk', ''),
                              'short_id': params.get('sid', '')}
        ob['tls'] = tls
    net = params.get('type', 'tcp')
    if net == 'ws':
        ob['transport'] = {'type': 'ws', 'path': params.get('path', '/'),
                           'headers': {'Host': params.get('host', parsed.hostname)}}
    elif net == 'grpc':
        ob['transport'] = {'type': 'grpc', 'service_name': params.get('serviceName', '')}
    return ob


def _parse_trojan(uri: str) -> dict:
    """trojan://password@host:port?params#name"""
    parsed = urllib.parse.urlparse(uri)
    params = dict(urllib.parse.parse_qsl(parsed.query))
    tag = urllib.parse.unquote(parsed.fragment) or f'trojan-{parsed.hostname}'
    ob = {'type': 'trojan', 'tag': tag,
          'server': parsed.hostname, 'server_port': int(parsed.port),
          'password': urllib.parse.unquote(parsed.username)}
    tls = {'enabled': True, 'server_name': params.get('sni', parsed.hostname)}
    if params.get('fp'):
        tls['utls'] = {'enabled': True, 'fingerprint': params['fp']}
    ob['tls'] = tls
    net = params.get('type', 'tcp')
    if net == 'ws':
        ob['transport'] = {'type': 'ws', 'path': params.get('path', '/'),
                           'headers': {'Host': params.get('host', parsed.hostname)}}
    elif net == 'grpc':
        ob['transport'] = {'type': 'grpc', 'service_name': params.get('serviceName', '')}
    return ob


def _parse_clash_proxy(p: dict) -> dict | None:
    """Clash YAML proxy → sing-box outbound"""
    ptype = p.get('type', '')
    base = {'tag': p.get('name', ''), 'server': p.get('server', ''),
            'server_port': int(p.get('port', 0))}
    if ptype == 'ss':
        return {**base, 'type': 'shadowsocks',
                'method': p.get('cipher', ''), 'password': str(p.get('password', ''))}
    elif ptype == 'vmess':
        ob = {**base, 'type': 'vmess', 'uuid': p.get('uuid', ''),
              'security': p.get('cipher', 'auto'), 'alter_id': int(p.get('alterId', 0))}
        if p.get('tls'):
            ob['tls'] = {'enabled': True, 'server_name': p.get('servername', p.get('sni', ''))}
        net = p.get('network', 'tcp')
        if net == 'ws':
            ws_opts = p.get('ws-opts', {})
            ob['transport'] = {'type': 'ws', 'path': ws_opts.get('path', '/'),
                               'headers': ws_opts.get('headers', {})}
        elif net == 'grpc':
            grpc_opts = p.get('grpc-opts', {})
            ob['transport'] = {'type': 'grpc', 'service_name': grpc_opts.get('grpc-service-name', '')}
        return ob
    elif ptype == 'vless':
        ob = {**base, 'type': 'vless', 'uuid': p.get('uuid', '')}
        if p.get('flow'):
            ob['flow'] = p['flow']
        if p.get('tls'):
            tls = {'enabled': True, 'server_name': p.get('servername', p.get('sni', ''))}
            if p.get('client-fingerprint'):
                tls['utls'] = {'enabled': True, 'fingerprint': p['client-fingerprint']}
            reality_opts = p.get('reality-opts', {})
            if reality_opts:
                tls['reality'] = {'enabled': True,
                                  'public_key': reality_opts.get('public-key', ''),
                                  'short_id': reality_opts.get('short-id', '')}
            ob['tls'] = tls
        net = p.get('network', 'tcp')
        if net == 'ws':
            ws_opts = p.get('ws-opts', {})
            ob['transport'] = {'type': 'ws', 'path': ws_opts.get('path', '/'),
                               'headers': ws_opts.get('headers', {})}
        elif net == 'grpc':
            grpc_opts = p.get('grpc-opts', {})
            ob['transport'] = {'type': 'grpc', 'service_name': grpc_opts.get('grpc-service-name', '')}
        return ob
    elif ptype == 'trojan':
        ob = {**base, 'type': 'trojan', 'password': str(p.get('password', ''))}
        tls = {'enabled': True, 'server_name': p.get('sni', p.get('server', ''))}
        if p.get('client-fingerprint'):
            tls['utls'] = {'enabled': True, 'fingerprint': p['client-fingerprint']}
        ob['tls'] = tls
        net = p.get('network', 'tcp')
        if net == 'ws':
            ws_opts = p.get('ws-opts', {})
            ob['transport'] = {'type': 'ws', 'path': ws_opts.get('path', '/'),
                               'headers': ws_opts.get('headers', {})}
        return ob
    return None


def _is_fake_node(ob: dict) -> bool:
    server = ob.get('server', '')
    if ob.get('server_port', 0) <= 0:
        return True
    if not server.isascii():
        return True
    if server in ('127.0.0.1', 'localhost', '0.0.0.0'):
        return True
    server_lower = server.lower()
    if any(kw in server_lower for kw in ['telegram', 'channel', 'join.my', 'unlock', 't.me']):
        return True
    tag = ob.get('tag', '')
    if tag and not any(c.isascii() and c.isalpha() for c in tag):
        return True
    return False


def cmd_sub_parse(sub_url: str, curl_proxy: str, dir_path: str, sub_name: str) -> None:
    if curl_proxy:
        proxy_host = curl_proxy.split('/')[-1]
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({'http': f'http://{proxy_host}', 'https': f'http://{proxy_host}'}))
    else:
        opener = urllib.request.build_opener()
    opener.addheaders = [('User-Agent', 'sing-box')]
    raw = opener.open(sub_url, timeout=15).read()

    outbounds: list[dict] = []
    text = raw.decode('utf-8', errors='ignore').lstrip()

    if text.startswith('{'):
        try:
            data = json.loads(text)
            sb_obs = data.get('outbounds', [])
            skip_types = {'direct', 'block', 'dns', 'selector', 'urltest'}
            for ob in sb_obs:
                if ob.get('type') not in skip_types:
                    outbounds.append(ob)
        except Exception as e:
            print(f'  sing-box JSON 解析失败: {e}', file=sys.stderr)
    elif 'proxies:' in text:
        import yaml
        data = yaml.safe_load(text)
        proxies = data.get('proxies', [])
        for p in proxies:
            try:
                ob = _parse_clash_proxy(p)
                if ob:
                    outbounds.append(ob)
            except Exception as e:
                print(f'  跳过 {p.get("name","?")}: {e}', file=sys.stderr)
    else:
        try:
            decoded = base64.b64decode(raw + b'==').decode('utf-8', errors='ignore')
            lines = [l.strip() for l in decoded.splitlines() if l.strip()]
        except Exception:
            lines = [l.strip() for l in text.splitlines() if l.strip()]
        for line in lines:
            try:
                if line.startswith('ss://'):
                    outbounds.append(_parse_ss(line))
                elif line.startswith('vmess://'):
                    outbounds.append(_parse_vmess(line))
                elif line.startswith('vless://'):
                    outbounds.append(_parse_vless(line))
                elif line.startswith('trojan://'):
                    outbounds.append(_parse_trojan(line))
            except Exception as e:
                print(f'  跳过: {line[:30]}... ({e})', file=sys.stderr)

    outbounds = [ob for ob in outbounds if not _is_fake_node(ob)]

    if not outbounds:
        print('Error: 未解析到任何节点', file=sys.stderr)
        sys.exit(1)

    out_file = os.path.join(dir_path, 'sub.json')
    with open(out_file, 'w') as f:
        json.dump(outbounds, f, indent=2, ensure_ascii=False)

    print(f'转换完成: {len(outbounds)} 个节点 → sub.json')
    print('')
    types: dict[str, int] = {}
    for ob in outbounds:
        t = ob['type']
        types[t] = types.get(t, 0) + 1
    print('协议统计:', ', '.join(f'{t}:{n}' for t, n in types.items()))
    print('')
    for i, ob in enumerate(outbounds):
        print(f'  {i+1:2d}. [{ob["type"]:12s}] {ob["tag"]}')

    if sub_name:
        tpl_file = os.path.join(dir_path, 'config.template.json')
        if not os.path.isfile(tpl_file):
            print(f'\nError: 模板 {tpl_file} 不存在', file=sys.stderr)
            sys.exit(1)
        with open(tpl_file) as f:
            config = json.load(f)

        tags = [ob['tag'] for ob in outbounds]
        config['outbounds'] = [
            {'type': 'selector', 'tag': 'proxy', 'outbounds': tags, 'default': tags[0]},
            *outbounds,
            {'type': 'direct', 'tag': 'direct'},
        ]

        # 收集节点 IP（IPv4/IPv6），填入 tun 的 route_exclude_address 防环路
        node_ips: set[str] = set()
        for ob in outbounds:
            server = ob.get('server', '')
            if re.match(r'^\d+\.\d+\.\d+\.\d+$', server):
                node_ips.add(f'{server}/32')
            elif ':' in server and not server.replace(':', '').replace('.', '').strip('abcdef0123456789'):
                node_ips.add(f'{server}/128')
        for ib in config.get('inbounds', []):
            if ib.get('type') == 'tun':
                ib['route_exclude_address'] = sorted(node_ips) if node_ips else []

        out_cfg = os.path.join(dir_path, f'config-{sub_name}.json')
        _write_generated_config(config, out_cfg, {'source': 'subscription'}, dir_path)
        print(f'\n完整配置已生成: config-{sub_name}.json ({len(node_ips)} 个节点 IP 加入 route_exclude_address)')
        print(f'  运行: sb -c config-{sub_name}.json mixed')
        print(f'  切换节点: sb -c config-{sub_name}.json select <tag>')


# ──────────────────────────── select ────────────────────────────

def cmd_select_node(base_config: str, target: str) -> None:
    with open(base_config) as f:
        config = json.load(f)
    proxy = next((ob for ob in config.get('outbounds', [])
                  if ob.get('tag') == 'proxy' and ob.get('type') in ('selector', 'urltest')), None)
    if not proxy:
        print('Error: 配置中没有 selector/urltest 类型的 proxy outbound', file=sys.stderr)
        sys.exit(1)

    cur_type = proxy['type']
    if not target:
        if cur_type == 'urltest':
            current = '(auto - urltest 自动选最快)'
        else:
            current = proxy.get('default', '(未设置)')
        print(f'当前模式: {cur_type}')
        print(f'当前节点: {current}\n')
        print(f'可选节点 ({len(proxy["outbounds"])}):')
        for i, tag in enumerate(proxy['outbounds']):
            mark = ' *' if cur_type == 'selector' and tag == current else '  '
            print(f'{mark}{i+1:3d}. {tag}')
        print('\n  sb select auto         # 切换到自动选最快 (urltest)')
        print('  sb select <tag|序号>   # 手动选择节点')
        sys.exit(0)

    if target == 'auto':
        if cur_type == 'urltest':
            print('已是 auto 模式，无需切换')
            sys.exit(0)
        proxy['type'] = 'urltest'
        proxy.pop('default', None)
        proxy['url'] = 'https://www.gstatic.com/generate_204'
        proxy['interval'] = '3m'
        proxy['tolerance'] = 100
        proxy['interrupt_exist_connections'] = True
        with open(base_config, 'w') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        print('已切换: selector → urltest (auto)')
        print('重启生效: sb stop && sb mixed  (或 tun)')
        sys.exit(0)

    if target.isdigit():
        idx = int(target) - 1
        if idx < 0 or idx >= len(proxy['outbounds']):
            print(f'Error: 序号 {target} 超出范围 (1-{len(proxy["outbounds"])})', file=sys.stderr)
            sys.exit(1)
        target = proxy['outbounds'][idx]
    elif target not in proxy['outbounds']:
        print(f'Error: 节点 "{target}" 不存在', file=sys.stderr)
        print('使用 sb select 查看可选节点', file=sys.stderr)
        sys.exit(1)

    if cur_type == 'urltest':
        proxy['type'] = 'selector'
        for key in ['url', 'interval', 'tolerance', 'interrupt_exist_connections']:
            proxy.pop(key, None)
        print(f'已切换: urltest → selector, default={target}')
    else:
        old = proxy.get('default', '(未设置)')
        proxy['default'] = target
        print(f'已切换: {old} → {target}')

    proxy['default'] = target
    with open(base_config, 'w') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    print('重启生效: sb stop && sb mixed  (或 tun)')


# ─────────────────────────── dispatcher ───────────────────────────

def main() -> None:
    p = argparse.ArgumentParser(prog='lib.py', description='sb 的 Python 工具库')
    sub = p.add_subparsers(dest='verb', required=True)

    # init
    s = sub.add_parser('init-config')
    s.add_argument('env_file')
    s.add_argument('tpl_file')
    s.add_argument('out_file')

    s = sub.add_parser('env-get')
    s.add_argument('env_file')
    s.add_argument('key')
    s = sub.add_parser('sync-config')
    s.add_argument('base_config')
    s = sub.add_parser('sync-template')
    s.add_argument('base_config')
    s.add_argument('tpl_file')

    sub.add_parser('remote-import-script')

    # log
    s = sub.add_parser('log-get'); s.add_argument('base_config')
    s = sub.add_parser('log-set'); s.add_argument('base_config'); s.add_argument('level')

    # cdn
    s = sub.add_parser('cdn-current'); s.add_argument('base_config')
    s = sub.add_parser('cdn-set-ip'); s.add_argument('base_config'); s.add_argument('ip')
    sub.add_parser('cdn-fetch-ips')
    s = sub.add_parser('cdn-ms'); s.add_argument('seconds')

    # check
    s = sub.add_parser('check-vps-ips'); s.add_argument('base_config')
    s = sub.add_parser('check-ports'); s.add_argument('ip')

    # update
    sub.add_parser('update-ruleset-list')
    s = sub.add_parser('count-rules'); s.add_argument('tmp_json')

    # build-run-config
    s = sub.add_parser('build-run-config')
    s.add_argument('base_config')
    s.add_argument('run_config')
    s.add_argument('dir_path')
    s.add_argument('cmd')
    s.add_argument('default_iface')

    for name in ['system-dns-save', 'system-dns-enable', 'system-dns-restore']:
        s = sub.add_parser(name); s.add_argument('dir_path')
    s = sub.add_parser('local-dns-enabled'); s.add_argument('run_config')

    # export
    s = sub.add_parser('export-ios')
    s.add_argument('base')
    s.add_argument('out')
    s.add_argument('dir_path')
    s.add_argument('sub_url', nargs='?', default='')

    # sub-parse
    s = sub.add_parser('sub-parse')
    s.add_argument('sub_url')
    s.add_argument('curl_proxy')
    s.add_argument('dir_path')
    s.add_argument('sub_name', nargs='?', default='')

    # select-node
    s = sub.add_parser('select-node')
    s.add_argument('base_config')
    s.add_argument('target', nargs='?', default='')

    args = p.parse_args()
    verb = args.verb.replace('-', '_')
    func = globals().get(f'cmd_{verb}')
    if func is None:
        print(f'未知 verb: {args.verb}', file=sys.stderr)
        sys.exit(2)

    kwargs = {k: v for k, v in vars(args).items() if k != 'verb'}
    try:
        func(**kwargs)
    except (ValueError, OSError) as e:
        p.exit(1, f'Error: {e}\n')


if __name__ == '__main__':
    main()
