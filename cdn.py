#!/usr/bin/env python3
"""CDN verification and recoverable switching. No third-party Python packages."""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as futures
import contextlib
import copy
import csv
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field


class Incomplete(RuntimeError):
    """An environmental/configuration failure, not evidence against a node."""


class Changed(RuntimeError):
    pass


def stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def read_json(path):
    return json.loads(Path(path).read_text())


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode()


def atomic_write(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.stat() if path.exists() else None
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), old.st_mode & 0o777 if old else mode)
            if os.geteuid() == 0:
                owner = old or path.parent.stat()
                os.fchown(f.fileno(), owner.st_uid, owner.st_gid)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def write_json(path, data):
    atomic_write(path, encoded(data))


def digest(path):
    p = Path(path)
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def process_info(pid):
    try:
        p = subprocess.run(['ps', '-ww', '-p', str(int(pid)), '-o', 'uid=',
                            '-o', 'lstart=', '-o', 'command='], capture_output=True,
                           text=True, timeout=3, env={**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC'})
        parts = p.stdout.strip().split(None, 6)
        if p.returncode or len(parts) != 7:
            return None
        return {'uid': int(parts[0]), 'start': ' '.join(parts[1:6]),
                'argv': shlex.split(parts[6]), 'command': parts[6]}
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None


def is_main(pid, run_config):
    info = process_info(pid)
    if not info:
        return False
    args = info['argv']
    if len(args) < 4 or Path(args[0]).name != 'sing-box' or args[1] != 'run':
        return False
    configs = [args[i + 1] for i, v in enumerate(args[:-1]) if v in ('-c', '--config')]
    if len(configs) != 1:
        return False
    if len(configs) == 1 and Path(configs[0]).resolve() == Path(run_config).resolve():
        return True
    # ps renders argv without shell quoting, including paths containing spaces.
    command = info.get('command', '')
    path = re.escape(str(Path(run_config).resolve()))
    return bool(re.search(r'(?:^|\s)(?:-c|--config)\s+[\"\']?' + path +
                          r'[\"\']?(?=\s+(?:-D|--directory|--disable-color)|$)', command))


def pid_exists(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def find_main(root):
    root = Path(root)
    try:
        pid = int((root / '.sing-box.pid').read_text().strip())
        if is_main(pid, root / '.config-run.json'):
            return pid
        if process_info(pid) is None and pid_exists(pid):
            raise Incomplete('无法读取正式进程身份，拒绝将其误判为已停止')
    except (OSError, ValueError):
        pass
    p = subprocess.run(['pgrep', '-x', 'sing-box'], capture_output=True, text=True)
    if p.returncode not in (0, 1) or p.stderr.strip():
        raise Incomplete('无法枚举进程，检测未完成')
    matches = [int(pid) for pid in p.stdout.split() if is_main(pid, root / '.config-run.json')]
    if len(matches) > 1:
        raise Incomplete('检测到多个正式实例，请先处理重复进程')
    return matches[0] if matches else None


@contextlib.contextmanager
def lock_registry(root):
    fd = os.open(Path(root) / '.sb-state.guard', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.geteuid() == 0:
            owner = Path(root).stat()
            os.fchown(fd, owner.st_uid, owner.st_gid)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def lock_acquire(root, owner):
    """mkdir lock also shared with the bash launcher's short mutation section."""
    lock = Path(root) / '.sb-state.lock'
    with lock_registry(root):
        if lock.exists():
            try:
                previous = read_json(lock / 'owner.json')
            except (OSError, ValueError):
                raise Incomplete('另一个 sb 操作正在获取锁，请稍后重试')
            info = process_info(previous['pid'])
            if not info and pid_exists(previous['pid']):
                raise Incomplete('无法校验锁持有进程，拒绝夺取仍在使用的锁')
            if info and info['start'] == previous['start']:
                if previous['pid'] == owner:
                    return
                raise Incomplete('另一个 sb 操作正在修改状态，请稍后重试')
            # An exited owner cannot commit again. Never recursively remove a lock.
            (lock / 'owner.json').unlink()
            lock.rmdir()
        info = process_info(owner)
        if not info:
            raise Incomplete('无法确认锁持有进程')
        # Publish owner+directory together so interruption cannot leave an ownerless lock.
        prepared = Path(tempfile.mkdtemp(prefix='.sb-lock-build-', dir=root))
        try:
            write_json(prepared / 'owner.json', {'pid': owner, 'start': info['start']})
            os.rename(prepared, lock)
        finally:
            if prepared.exists():
                shutil.rmtree(prepared)


def lock_release(root, owner):
    lock = Path(root) / '.sb-state.lock'
    with lock_registry(root):
        try:
            if read_json(lock / 'owner.json')['pid'] == owner:
                (lock / 'owner.json').unlink()
                lock.rmdir()
        except (FileNotFoundError, ValueError):
            pass


@contextlib.contextmanager
def state_lock(root):
    lock_acquire(root, os.getpid())
    try:
        yield
    finally:
        lock_release(root, os.getpid())


def clean_env():
    return {k: v for k, v in os.environ.items()
            if k.lower() not in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy') and k != 'TZ'}


@dataclass
class Settings:
    connect_timeout: float = 3
    request_timeout: float = 8
    rounds: int = 3
    parallel: int = 3
    limit: int = 8
    dns_name: str = 'www.apple.com'
    targets: list = field(default_factory=lambda: [
        {'url': 'https://www.gstatic.com/generate_204', 'status': 204},
        {'url': 'https://www.cloudflare.com/cdn-cgi/trace', 'status': 200, 'contains': '\nip='},
    ])

    @classmethod
    def load(cls, root):
        path = Path(root) / 'cdn-settings.json'
        try:
            obj = cls(**read_json(path)) if path.exists() else cls()
        except TypeError as e:
            raise Incomplete('cdn-settings.json 含未知或无效参数') from e
        for name in ('connect_timeout', 'request_timeout', 'rounds', 'parallel', 'limit'):
            value = getattr(obj, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise Incomplete('cdn-settings.json 参数类型无效')
        if any(not isinstance(getattr(obj, name), int) for name in ('rounds', 'parallel', 'limit')):
            raise Incomplete('轮数、并发和候选数量必须是整数')
        if not (0 < obj.connect_timeout <= 30 and 0 < obj.request_timeout <= 60
                and 2 <= obj.rounds <= 10 and 1 <= obj.parallel <= 3 and 1 <= obj.limit <= 32):
            raise Incomplete('cdn-settings.json 超时、轮数或并发设置无效')
        if not isinstance(obj.targets, list) or not 1 <= len(obj.targets) <= 4 or any(
                not isinstance(t, dict) or not isinstance(t.get('url'), str) or not t['url'].startswith('https://')
                or not isinstance(t.get('status'), int) or not 200 <= t['status'] < 300
                or not isinstance(t.get('contains', ''), str) for t in obj.targets):
            raise Incomplete('探测目标必须是 HTTPS 并配置预期状态码')
        if not isinstance(obj.dns_name, str) or len(obj.dns_name) > 253 or not all(
                re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                for label in obj.dns_name.rstrip('.').split('.')):
            raise Incomplete('dns_name 必须是有效主机名')
        return obj


def cdn_node(config):
    node = next((o for o in config.get('outbounds', []) if o.get('tag') == 'proxy-cdn'), None)
    if not node or node.get('type') != 'vless' or node.get('transport', {}).get('type') != 'ws':
        raise Incomplete('完整检测目前需要 VLESS / WebSocket 类型的 proxy-cdn 出站')
    if not node.get('tls', {}).get('enabled') or node['tls'].get('insecure'):
        raise Incomplete('proxy-cdn 必须启用 TLS 和证书校验')
    if node.get('detour'):
        raise Incomplete('proxy-cdn 存在额外 detour，无法保证探测直接经过候选 IP')
    return node


def physical_interface(requested=''):
    names = {name for _, name in socket.if_nameindex()}
    if requested and requested in names and not re.match(r'^(?:utun|tun|tap|wg|lo)', requested):
        return requested
    if sys.platform == 'darwin':
        p = subprocess.run(['scutil', '--nwi'], capture_output=True, text=True, timeout=3)
        choices = re.findall(r'^\s+(en\d+)\s+:', p.stdout, re.M)
    else:
        p = subprocess.run(['ip', '-j', 'route', 'show', 'default'], capture_output=True, text=True, timeout=3)
        choices = [r.get('dev', '') for r in json.loads(p.stdout or '[]')]
    for name in choices:
        if name in names and not re.match(r'^(?:utun|tun|tap|wg|lo)', name):
            return name
    raise Incomplete('没有可用物理出口，检测未完成；未修改节点')


def connect_node(ip, port, iface, timeout):
    family = socket.AF_INET6 if ipaddress.ip_address(ip).version == 6 else socket.AF_INET
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        if sys.platform == 'darwin':
            s.setsockopt(socket.IPPROTO_IPV6 if family == socket.AF_INET6 else socket.IPPROTO_IP,
                         125 if family == socket.AF_INET6 else 25, socket.if_nametoindex(iface))
        elif iface:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, (iface + '\0').encode())
        s.connect((ip, port))
        return s
    except BaseException:
        s.close()
        raise


def handshake(node, ip, iface, settings):
    started = time.monotonic()
    try:
        raw = connect_node(ip, node.get('server_port', 443), iface, settings.connect_timeout)
    except PermissionError:
        raise Incomplete('无法绑定物理接口，检测未完成')
    except OSError as e:
        return {'tcp': 'fail', 'tls': 'untested', 'ws': 'untested', 'reason': str(e)}
    result = {'tcp': 'ok', 'tcp_ms': round((time.monotonic() - started) * 1000),
              'tls': 'fail', 'ws': 'untested'}
    try:
        context = ssl.create_default_context()
        if sys.platform == 'darwin':
            # python.org builds may not have a CA bundle installed. Use macOS public roots,
            # never CERT_NONE, so diagnostics retain certificate verification.
            roots = subprocess.run(['/usr/bin/security', 'find-certificate', '-a', '-p',
                                    '/System/Library/Keychains/SystemRootCertificates.keychain'],
                                   capture_output=True, text=True, timeout=5)
            if roots.returncode or not roots.stdout:
                raw.close()
                raise Incomplete('无法读取系统可信根证书')
            context.load_verify_locations(cadata=roots.stdout)
        tls = node['tls']
        cert = tls.get('certificate')
        if cert:
            context.load_verify_locations(cadata='\n'.join(cert) if isinstance(cert, list) else cert)
        if tls.get('certificate_path'):
            context.load_verify_locations(cafile=tls['certificate_path'])
        context.set_alpn_protocols(['http/1.1'])
    except BaseException:
        raw.close()
        raise
    try:
        raw.settimeout(settings.request_timeout)
        with context.wrap_socket(raw, server_hostname=tls.get('server_name') or node['server']) as conn:
            result['tls'] = 'ok'
            transport = node['transport']
            headers = {k.lower(): v for k, v in transport.get('headers', {}).items()}
            host = headers.pop('host', tls.get('server_name') or node['server'])
            key = base64.b64encode(secrets.token_bytes(16)).decode()
            request = [f"GET {transport.get('path') or '/'} HTTP/1.1", f'Host: {host}',
                       'Upgrade: websocket', 'Connection: Upgrade', f'Sec-WebSocket-Key: {key}',
                       'Sec-WebSocket-Version: 13']
            for name, value in headers.items():
                if name not in ('upgrade', 'connection', 'sec-websocket-key', 'sec-websocket-version'):
                    for item in value if isinstance(value, list) else [value]:
                        request.append(f'{name}: {item}')
            if any('\r' in line or '\n' in line for line in request):
                raise Incomplete('WebSocket 配置含非法换行')
            conn.sendall(('\r\n'.join(request) + '\r\n\r\n').encode())
            buf = b''
            while b'\r\n\r\n' not in buf and len(buf) < 16384:
                block = conn.recv(4096)
                if not block:
                    break
                buf += block
            lines = buf.decode('iso-8859-1').split('\r\n')
            code = int(lines[0].split()[1]) if len(lines[0].split()) > 1 else 0
            response = {k.lower(): v.strip() for line in lines[1:] if ':' in line
                        for k, v in [line.split(':', 1)]}
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            result.update(ws='ok' if code == 101 and response.get('sec-websocket-accept', '').strip() == accept
                          and response.get('upgrade', '').lower() == 'websocket'
                          and 'upgrade' in response.get('connection', '').lower().replace(' ', '').split(',')
                          else 'fail', http=code)
            if result['ws'] != 'ok':
                result['reason'] = f'WebSocket 握手失败 HTTP {code}'
    except (OSError, ValueError) as e:
        raw.close()
        result['reason'] = str(e)
    return result


def reserve_ports():
    """Keep TCP and UDP bound until immediately before starting the instance."""
    handles = []
    try:
        for _ in range(2):
            tcp = socket.socket()
            tcp.bind(('127.0.0.1', 0))
            handles.append(tcp)
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            udp.bind(tcp.getsockname())
            handles.append(udp)
        return handles, handles[0].getsockname()[1], handles[2].getsockname()[1]
    except BaseException:
        for handle in handles:
            handle.close()
        raise


def probe_dns_servers(config):
    servers = copy.deepcopy(config.get('dns', {}).get('servers', []))
    final = config.get('dns', {}).get('final', 'remote')
    upstream = next((s for s in servers if s.get('tag') == final), None)
    if not upstream:
        raise Incomplete(f'CDN 检测未启动：dns.final={final!r} 没有对应上游；'
                         '请配置明确的加密 DNS 上游（tls/https/quic/h3）')
    if upstream.get('type') not in ('tls', 'https', 'quic', 'h3'):
        raise Incomplete(f'CDN 检测未启动：dns.final={final!r} 的 type={upstream.get("type")!r} '
                         '不是受支持的加密 DNS；请将该上游配置为 tls/https/quic/h3。'
                         '旧 config.json 不会随 git pull 自动更新；详见 README 的 CDN 完整验证说明')
    if any(server.get('type') in ('local', 'hosts', 'fakeip', 'dhcp') for server in servers):
        raise Incomplete('探测 DNS 配置含本地解析器，无法保证仅使用候选出口')
    return servers, final


def probe_parts(config, proxy_port, dns_port):
    servers, final = probe_dns_servers(config)
    mapping = {s['tag']: 'cdn-check-' + s['tag'] for s in servers}
    for server in servers:
        server['tag'] = mapping[server['tag']]
        server['detour'] = 'proxy-cdn'
        resolver = server.get('domain_resolver')
        if isinstance(resolver, str):
            server['domain_resolver'] = mapping.get(resolver, resolver)
        elif isinstance(resolver, dict):
            resolver['server'] = mapping.get(resolver.get('server'), resolver.get('server'))
    inbounds = [
        {'type': 'mixed', 'tag': 'cdn-check-http', 'listen': '127.0.0.1', 'listen_port': proxy_port},
        {'type': 'direct', 'tag': 'cdn-check-dns', 'listen': '127.0.0.1', 'listen_port': dns_port},
    ]
    rules = [{'inbound': ['cdn-check-dns'], 'action': 'hijack-dns'},
             {'inbound': ['cdn-check-http'], 'outbound': 'proxy-cdn'}]
    dns_rule = {'inbound': ['cdn-check-dns'], 'server': mapping[final], 'disable_cache': True}
    return inbounds, rules, servers, dns_rule


def make_probe_config(config, ip, iface, proxy_port, dns_port):
    node = copy.deepcopy(cdn_node(config))
    node['server'] = ip
    node.pop('bind_interface', None)
    node.pop('inet4_bind_address', None)
    node.pop('inet6_bind_address', None)
    inbound, rules, servers, dns_rule = probe_parts(config, proxy_port, dns_port)
    final = config.get('dns', {}).get('final', 'remote')
    return {'log': {'level': 'warn'}, 'inbounds': inbound, 'outbounds': [node],
            'route': {'default_interface': iface, 'rules': rules,
                      'default_domain_resolver': 'cdn-check-' + final, 'final': 'proxy-cdn'},
            'dns': {'servers': servers, 'rules': [dns_rule], 'final': 'cdn-check-' + final,
                    'strategy': config.get('dns', {}).get('strategy', 'ipv4_only'), 'disable_cache': True}}


def dns_query(port, name, timeout):
    ident = secrets.randbelow(65536)
    qname = b''.join(bytes([len(label)]) + label.encode('ascii') for label in name.rstrip('.').split('.')) + b'\0'
    question = qname + struct.pack('!HH', 1, 1)
    packet = struct.pack('!HHHHHH', ident, 0x100, 1, 0, 0, 0) + question
    started = time.monotonic()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.connect(('127.0.0.1', port))
        s.send(packet)
        data = s.recv(65535)
    if len(data) < 12:
        raise ValueError('DNS 应答过短')
    got, flags, qd, an, _, _ = struct.unpack('!HHHHHH', data[:12])
    if got != ident or qd != 1 or data[12:12 + len(question)] != question or not flags & 0x8000 or flags & 0xF or flags & 0x200 or not an:
        raise ValueError('DNS 应答 ID / 状态 / 答案无效')
    def skip_name(pos):
        for _ in range(128):
            if pos >= len(data):
                raise ValueError('DNS 名称越界')
            size = data[pos]
            if size & 0xC0 == 0xC0:
                return pos + 2
            pos += 1
            if not size:
                return pos
            if size > 63:
                raise ValueError('DNS 名称无效')
            pos += size
        raise ValueError('DNS 名称过长')
    pos = 12
    for _ in range(qd):
        pos = skip_name(pos) + 4
    addresses = []
    for _ in range(an):
        pos = skip_name(pos)
        typ, cls, _, length = struct.unpack('!HHIH', data[pos:pos + 10])
        pos += 10
        if typ == 1 and cls == 1 and length == 4:
            addresses.append(socket.inet_ntoa(data[pos:pos + length]))
        pos += length
    if not addresses:
        raise ValueError('DNS 没有有效 A 记录')
    return {'ok': True, 'ms': round((time.monotonic() - started) * 1000)}


def https_query(port, target, settings):
    command = ['curl', '-q', '--silent', '--show-error', '--noproxy', '',
               '--proxy', f'socks5h://127.0.0.1:{port}', '--proto', '=https',
               '--connect-timeout', str(settings.connect_timeout), '--max-time', str(settings.request_timeout),
               '--max-filesize', '65536', '--write-out', '\n%{http_code} %{time_total}', target['url']]
    p = subprocess.run(command, capture_output=True, env=clean_env(), timeout=settings.request_timeout + 2)
    body, _, metrics = p.stdout.rpartition(b'\n')
    parts = metrics.decode(errors='replace').split()
    code = int(parts[0]) if len(parts) == 2 and parts[0].isdigit() else 0
    ms = round(float(parts[1]) * 1000) if len(parts) == 2 else None
    contains = target.get('contains', '')
    ok = p.returncode == 0 and code == target['status'] and (not contains or contains.encode() in b'\n' + body)
    return {'ok': ok, 'url': target['url'], 'http': code, 'ms': ms, 'exit': p.returncode}


def check_round(proxy_port, dns_port, settings):
    def safe(call):
        try:
            return call()
        except (OSError, ValueError, struct.error, subprocess.TimeoutExpired) as e:
            return {'ok': False, 'error': type(e).__name__}
    with futures.ThreadPoolExecutor(max_workers=len(settings.targets) + 1) as pool:
        dns = pool.submit(safe, lambda: dns_query(dns_port, settings.dns_name, settings.request_timeout))
        http = [pool.submit(safe, lambda t=t: https_query(proxy_port, t, settings)) for t in settings.targets]
        results, dns_result = [r.result() for r in http], dns.result()
    successes = [r['ms'] for r in results if r['ok']]
    return {'ok': dns_result['ok'] and bool(successes), 'dns': dns_result, 'https': results,
            'ms': min(successes) if successes else None}


def passed(rounds):
    return len(rounds) >= 2 and sum(bool(r['ok']) for r in rounds) >= max(2, (len(rounds) + 1) // 2) and rounds[-1]['ok']


def rank(results):
    return sorted((r for r in results if r['status'] == 'ok'),
                  key=lambda r: (-r['successes'] / len(r['rounds']), r['median_ms']))


def check_config(binary, path, root):
    p = subprocess.run([binary, 'check', '-c', str(path), '-D', str(root)], capture_output=True,
                       env=clean_env(), timeout=10)
    if p.returncode:
        # Config diagnostics can contain credentials. Keep them out of output/results.
        raise Incomplete('sing-box check 失败，请检查配置及版本兼容性')


class Tester:
    def __init__(self, root, config, binary, iface, settings):
        self.root, self.config, self.binary, self.iface, self.settings = Path(root), config, binary, iface, settings
        self.node = cdn_node(config)
        self.cancel = threading.Event()
        self.children = set()
        self.mutex = threading.Lock()

    def stop(self):
        self.cancel.set()
        with self.mutex:
            for child in list(self.children):
                if child.poll() is None:
                    child.terminate()

    def test(self, ip):
        ip = str(ipaddress.ip_address(ip))
        result = {'ip': ip, 'time': stamp(), 'status': 'incomplete', 'rounds': []}
        try:
            if self.cancel.is_set():
                raise Incomplete('检测已取消')
            result['stages'] = handshake(self.node, ip, self.iface, self.settings)
            if any(result['stages'].get(k) != 'ok' for k in ('tcp', 'tls', 'ws')):
                result.update(status='fail', reason=result['stages'].get('reason', '握手失败'))
                return result
            with tempfile.TemporaryDirectory(prefix='sb-cdn-probe-') as tmp:
                folder = Path(tmp)
                handles, proxy_port, dns_port = reserve_ports()
                try:
                    config = make_probe_config(self.config, ip, self.iface, proxy_port, dns_port)
                    path = folder / 'config.json'
                    write_json(path, config)
                    check_config(self.binary, path, self.root)
                finally:
                    for handle in handles:
                        handle.close()
                with (folder / 'probe.log').open('wb') as log:
                    child = subprocess.Popen([self.binary, 'run', '-c', str(path), '-D', str(self.root)],
                                             env=clean_env(), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                             start_new_session=True)
                    with self.mutex:
                        self.children.add(child)
                    try:
                        self.wait_ready(child, proxy_port)
                        for _ in range(self.settings.rounds):
                            if self.cancel.is_set():
                                raise Incomplete('检测已取消')
                            result['rounds'].append(check_round(proxy_port, dns_port, self.settings))
                    finally:
                        if child.poll() is None:
                            child.terminate()
                        try:
                            child.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
                        with self.mutex:
                            self.children.discard(child)
            result['successes'] = sum(r['ok'] for r in result['rounds'])
            result['status'] = 'ok' if passed(result['rounds']) else 'fail'
            times = [r['ms'] for r in result['rounds'] if r['ok']]
            result['median_ms'] = round(statistics.median(times)) if times else None
            if result['status'] != 'ok':
                result['reason'] = '完整 HTTPS / 加密 DNS 验证未达到通过条件'
        except (Incomplete, OSError, ValueError, subprocess.TimeoutExpired) as e:
            result.update(status='incomplete', reason=str(e))
        return result

    def wait_ready(self, child, port):
        end = time.monotonic() + 4
        while time.monotonic() < end:
            if child.poll() is not None or self.cancel.is_set():
                raise Incomplete('探测实例启动失败或已取消')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.1):
                    return
            except OSError:
                time.sleep(.05)
        raise Incomplete('探测入口未就绪')


def print_result(r):
    labels = {'ok': '可用', 'fail': '失败', 'incomplete': '检测未完成', 'untested': '未验证'}
    stages = r.get('stages', {})
    detail = ' '.join(f'{k.upper()}={stages.get(k, "未验证")}' for k in ('tcp', 'tls', 'ws')) if stages else ''
    rounds = r.get('rounds', [])
    score = f' 完整请求={sum(x["ok"] for x in rounds)}/{len(rounds)}' if rounds else ''
    if rounds and all('dns' in x and 'https' in x for x in rounds):
        score += f' DNS={sum(x["dns"]["ok"] for x in rounds)}/{len(rounds)}'
        score += f' HTTPS={sum(any(t["ok"] for t in x["https"]) for x in rounds)}/{len(rounds)}'
    elapsed = f' 中位数={r["median_ms"]}ms' if r.get('median_ms') is not None else ''
    print(f'{r["ip"]:<40} {labels[r["status"]]} {detail}{score}{elapsed} {r.get("reason", "")}', flush=True)


def save_results(root, config_path, config_hash, results, scan=False):
    record = {'time': stamp(), 'config': str(config_path), 'config_hash': config_hash, 'results': results}
    # The same lock protects index files from two scans finishing concurrently.
    with state_lock(root):
        write_json(Path(root) / '.cdn-results.json', record)
        if scan:
            rows = ''.join(f'{r["ip"]} {r["median_ms"]}\n' for r in rank(results))
            atomic_write(Path(root) / 'cdn-ips.txt', rows.encode())


def discover(root, node, iface):
    """cfst is only a candidate source; no result here grants eligibility."""
    cfst = Path(root) / 'cfst'
    ips = []
    run_path = Path(root) / '.config-run.json'
    tun_active = run_path.exists() and any(i.get('type') == 'tun' for i in read_json(run_path).get('inbounds', []))
    if cfst.is_file() and os.access(cfst, os.X_OK) and not tun_active:
        with tempfile.TemporaryDirectory(prefix='sb-cdn-scan-') as tmp:
            output = Path(tmp) / 'tcp.csv'
            command = [str(cfst), '-n', '200', '-t', '4', '-tl', '300', '-tp', str(node.get('server_port', 443)),
                       '-dd', '-p', '0', '-o', str(output)]
            try:
                p = subprocess.run(command, cwd=root, capture_output=True, env=clean_env(), timeout=120)
            except subprocess.TimeoutExpired:
                p = None
            if p and p.returncode == 0 and output.exists():
                rows = list(csv.reader(output.read_text().splitlines()))
                candidates = []
                for row in rows:
                    try:
                        address = str(ipaddress.ip_address(row[0]))
                        candidates.append((float(row[4]), address))
                    except (ValueError, IndexError):
                        continue
                ips = [ip for _, ip in sorted(candidates)]
    if tun_active:
        # cfst 2.3.4 cannot bind an interface. Screen sampled addresses with bound sockets.
        source = Path(root) / 'ip.txt'
        samples = []
        if source.exists():
            for line in source.read_text().splitlines():
                try:
                    net = ipaddress.ip_network(line.strip())
                    if net.version == 4:
                        samples.extend(str(net.network_address + secrets.randbelow(net.num_addresses)) for _ in range(12))
                except ValueError:
                    continue
        def tcp_sample(ip):
            started = time.monotonic()
            try:
                with connect_node(ip, node.get('server_port', 443), iface, 1):
                    return (time.monotonic() - started, ip)
            except OSError:
                return None
        with futures.ThreadPoolExecutor(max_workers=16) as pool:
            ips = [ip for _, ip in sorted(x for x in pool.map(tcp_sample, samples[:200]) if x)]
    if not ips:
        # Offline fallback; these are unverified candidates, never labelled usable.
        import lib
        ips = lib.CDN_FALLBACK_IPS.split()
    cached = Path(root) / 'cdn-ips.txt'
    known = []
    if cached.exists():
        for line in cached.read_text().splitlines():
            try:
                known.append(str(ipaddress.ip_address(line.split()[0])))
            except (ValueError, IndexError):
                continue
    return list(dict.fromkeys([node['server'], *ips, *known]))


def snapshot(root, config_path):
    root = Path(root)
    files = [Path(config_path), root / '.config-run.json', root / '.current-mode', root / '.last-config',
             root / '.sing-box.pid', root / 'proxy-domains.txt', root / 'direct-domains.txt']
    pid = find_main(root)
    return {'files': {str(p): digest(p) for p in files}, 'pid': pid,
            'start': process_info(pid)['start'] if pid else None}


def ensure_same(root, config_path, expected):
    if snapshot(root, config_path) != expected:
        raise Changed('检测期间配置或运行实例已变化，已中止切换；请重新测试')


def privileged(command):
    return command if os.geteuid() == 0 else ['sudo', '-n', *command]


def reload_main(pid, root):
    if not is_main(pid, Path(root) / '.config-run.json'):
        raise Incomplete('正式实例身份已变化，拒绝发送信号')
    info = process_info(pid)
    command = ['/bin/kill', '-HUP', str(pid)]
    if info['uid'] != os.geteuid():
        command = privileged(command)
    subprocess.run(command, check=True, capture_output=True, timeout=5)


def add_live_checks(config, proxy_port, dns_port):
    staged = copy.deepcopy(config)
    inbound, rules, servers, dns_rule = probe_parts(config, proxy_port, dns_port)
    tags = {x['tag'] for x in staged.get('inbounds', [])}
    if tags & {x['tag'] for x in inbound} or any(s['tag'].startswith('cdn-check-') for s in staged['dns']['servers']):
        raise Incomplete('正式配置中存在冲突的 cdn-check 标签')
    staged['inbounds'].extend(inbound)
    staged['route']['rules'][0:0] = rules
    staged['dns']['servers'].extend(servers)
    staged['dns'].setdefault('rules', []).insert(0, dns_rule)
    return staged


class Switcher:
    def __init__(self, root, config_path, binary, iface, settings):
        self.root, self.config_path = Path(root).resolve(), Path(config_path).resolve()
        self.binary, self.iface, self.settings = binary, iface, settings
        self.run_path = self.root / '.config-run.json'
        self.journal = self.root / '.cdn-switch.json'

    def _active_config(self):
        return Path((self.root / '.last-config').read_text().strip()).resolve()

    def _authorize(self, pid):
        info = process_info(pid)
        if not info:
            raise Incomplete('正式实例已退出，检测未完成')
        if info['uid'] != os.geteuid():
            command = ['sudo', '-v'] if sys.stdin.isatty() else ['sudo', '-n', '-v']
            p = subprocess.run(command, timeout=60)
            if p.returncode:
                raise Incomplete('重载需要 sudo 权限；请在终端执行 sudo -v 后重试。配置未修改')

    def _reload(self, pid):
        reload_main(pid, self.root)

    def _write_run(self, config):
        journal = read_json(self.journal)
        allowed = journal['run_hashes']
        if digest(self.run_path) not in allowed:
            raise Changed('运行配置在事务外被修改，拒绝覆盖')
        content = encoded(config)
        desired = hashlib.sha256(content).hexdigest()
        if desired not in allowed:
            allowed.append(desired)
            write_json(self.journal, journal)
        atomic_write(self.run_path, content)

    def _recover_process(self, backup):
        # A narrowly scoped root supervisor restores DNS when a recovered process ends.
        command = [sys.executable, str(Path(__file__).resolve()), 'internal', 'supervise', str(self.root),
                   self.binary, str(backup / 'recovered.log')]
        if any(i.get('type') == 'tun' or i.get('listen_port', 65535) < 1024
               for i in read_json(self.run_path)['inbounds']):
            command = privileged(command)
        with (backup / 'supervisor.log').open('ab') as log:
            # Double fork gives the recovery supervisor its own lifetime without an
            # unreaped Popen or an orphan warning in the switching CLI.
            child = os.fork()
            if child == 0:
                try:
                    os.setsid()
                    if os.fork() != 0:
                        os._exit(0)
                    null = os.open(os.devnull, os.O_RDONLY)
                    os.dup2(null, 0)
                    os.dup2(log.fileno(), 1)
                    os.dup2(log.fileno(), 2)
                    os.execvpe(command[0], command, clean_env())
                except BaseException:
                    os._exit(127)
            os.waitpid(child, 0)
        end = time.monotonic() + 8
        while time.monotonic() < end:
            pid = find_main(self.root)
            if pid:
                return pid
            time.sleep(.1)
        raise Incomplete('恢复进程未能启动，保留事务和备份；请运行 sb cdn recover 或 sb stop')

    def _verify_live(self, pid, config):
        handles, proxy_port, dns_port = reserve_ports()
        try:
            staged = add_live_checks(config, proxy_port, dns_port)
            # Readiness is proven by new private listeners, never an old cached answer.
            with tempfile.TemporaryDirectory(prefix='sb-cdn-check-') as tmp:
                path = Path(tmp) / 'run.json'
                write_json(path, staged)
                check_config(self.binary, path, self.root)
        finally:
            for h in handles:
                h.close()
        self._write_run(staged)
        self._reload(pid)
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if not is_main(pid, self.run_path):
                raise Incomplete('正式实例在重载时退出')
            try:
                with socket.create_connection(('127.0.0.1', proxy_port), timeout=.1):
                    break
            except OSError:
                time.sleep(.1)
        else:
            raise Incomplete('正式实例的新验证入口未就绪')
        rounds = [check_round(proxy_port, dns_port, self.settings) for _ in range(self.settings.rounds)]
        if not passed(rounds):
            raise Incomplete('正式实例的 CDN / 加密 DNS 复测失败')
        self._write_run(config)
        self._reload(pid)
        # The disappearance of the temporary listener confirms the final reload occurred.
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if not is_main(pid, self.run_path):
                raise Incomplete('正式实例在最终重载时退出')
            try:
                with socket.create_connection(('127.0.0.1', proxy_port), timeout=.1):
                    time.sleep(.1)
                    continue
            except OSError:
                break
        else:
            raise Incomplete('正式实例未移除临时验证入口')
        dns_in = next((i for i in config['inbounds'] if i.get('tag') == 'dns-in'), None)
        if dns_in:
            # Retry readiness only; an unusable restored service must still fail verification.
            for _ in range(3):
                try:
                    dns_query(dns_in['listen_port'], self.settings.dns_name, self.settings.request_timeout)
                    return
                except (OSError, ValueError, struct.error):
                    time.sleep(.15)
            raise Incomplete('最终运行配置 DNS 验证失败')

    def _restore(self, journal):
        backup = Path(journal['backup'])
        base_path = Path(journal['config'])
        # Do not overwrite changes made outside sb while the transaction was pending.
        allowed = {journal.get('new_base_hash'), journal['old_base_hash']}
        if digest(base_path) not in allowed:
            raise Changed('配置在事务外被修改，拒绝覆盖；备份位于 ' + str(backup))
        if journal['pid'] and digest(self.run_path) not in read_json(self.journal)['run_hashes']:
            raise Changed('运行配置在事务外被修改，拒绝覆盖；备份位于 ' + str(backup))
        atomic_write(base_path, (backup / 'base.json').read_bytes())
        if journal['pid']:
            atomic_write(self.run_path, (backup / 'run.json').read_bytes())
            pid = find_main(self.root)
            if not pid:
                pid = self._recover_process(backup)
            self._authorize(pid)
            self._verify_live(pid, read_json(backup / 'run.json'))
            atomic_write(self.root / '.sing-box.pid', (str(pid) + '\n').encode())
        self.journal.unlink()

    def recover(self):
        with state_lock(self.root):
            if not self.journal.exists():
                print('没有待恢复的 CDN 切换事务')
                return
            journal = read_json(self.journal)
            if Path(journal['config']).resolve() != self.config_path:
                raise Incomplete('待恢复事务属于其他配置，请使用 sb -c 对应文件 cdn recover')
            self._restore(journal)
            print('已恢复原配置，并验证服务恢复')

    def apply(self, ip, expected, validated):
        if validated['status'] != 'ok' or validated['ip'] != ip:
            raise Incomplete('候选未通过完整验证，拒绝切换')
        with state_lock(self.root):
            if self.journal.exists():
                raise Incomplete('存在未完成事务，请先运行 sb cdn recover')
            ensure_same(self.root, self.config_path, expected)
            base = read_json(self.config_path)
            old_ip = cdn_node(base)['server']
            if ip == old_ip:
                print('当前 IP 已通过完整验证，无需切换')
                return
            pid = expected['pid']
            if pid and self._active_config() != self.config_path:
                raise Incomplete('当前运行的是其他配置，拒绝修改或重载；请使用正确的 -c 文件')
            if pid:
                self._authorize(pid)
            backup = self.root / 'backups' / ('cdn-switch-' + time.strftime('%Y%m%dT%H%M%S') + '-' + secrets.token_hex(3))
            backup.mkdir(parents=True, mode=0o700)
            if os.geteuid() == 0:
                owner = self.root.stat()
                os.chown(backup, owner.st_uid, owner.st_gid)
            atomic_write(backup / 'base.json', self.config_path.read_bytes())
            updated = copy.deepcopy(base)
            cdn_node(updated)['server'] = ip
            candidate_base = backup / 'base.new.json'
            write_json(candidate_base, updated)
            if pid:
                atomic_write(backup / 'run.json', self.run_path.read_bytes())
                run = read_json(self.run_path)
                cdn_node(run)['server'] = ip
                write_json(backup / 'run.new.json', run)
                check_config(self.binary, backup / 'run.new.json', self.root)
            else:
                check_config(self.binary, candidate_base, self.root)
            ensure_same(self.root, self.config_path, expected)
            journal = {'config': str(self.config_path), 'backup': str(backup), 'pid': pid, 'time': stamp(),
                       'old_base_hash': digest(self.config_path), 'new_base_hash': digest(candidate_base), 'phase': 'prepared',
                       'run_hashes': [digest(self.run_path)] if pid else []}
            write_json(self.journal, journal)
            try:
                if pid:
                    # Old launchers also compare this file before restoring DNS on exit.
                    atomic_write(self.root / '.sing-box.pid', f'switching:{pid}\n'.encode())
                atomic_write(self.config_path, candidate_base.read_bytes())
                journal['phase'] = 'applying'
                write_json(self.journal, journal)
                if pid:
                    self._verify_live(pid, run)
                    atomic_write(self.root / '.sing-box.pid', (str(pid) + '\n').encode())
                self.journal.unlink()
            except BaseException:
                print('应用未成功，正在恢复原配置…', file=sys.stderr, flush=True)
                try:
                    self._restore(journal)
                except BaseException as rollback_error:
                    journal = read_json(self.journal)
                    journal['phase'] = 'recovery-needed'
                    write_json(self.journal, journal)
                    raise Incomplete('自动恢复未完成；保留本机 DNS 和备份，请运行 sb cdn recover 或 sb stop。' +
                                     str(rollback_error)) from None
                raise Incomplete('切换失败，已恢复原配置并验证恢复') from None
            if pid:
                print(f'已切换 {old_ip} → {ip}；正式实例 CDN 出站和 DNS 复测通过（未改变协议选择）')
            else:
                print(f'已验证并保存 {old_ip} → {ip}；正式实例未运行，未启动服务')


def supervise(root, binary, log_path):
    """Only used when a reload killed the original instance during rollback."""
    root = Path(root)
    import lib
    with open(log_path, 'ab') as log:
        child = subprocess.Popen([binary, 'run', '-c', str(root / '.config-run.json'), '-D', str(root)],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=clean_env())
        atomic_write(root / '.sing-box.pid', (str(child.pid) + '\n').encode())
        child.wait()
    while (root / '.cdn-switch.json').exists():
        text = (root / '.sing-box.pid').read_text().strip() if (root / '.sing-box.pid').exists() else ''
        if text not in (str(child.pid), f'switching:{child.pid}'):
            return
        time.sleep(1)
    if (root / '.sing-box.pid').exists() and (root / '.sing-box.pid').read_text().strip() == str(child.pid):
        lib.cmd_system_dns_restore(str(root))


def resolve_target(root, target):
    if target.isdigit():
        rows = (Path(root) / 'cdn-ips.txt').read_text().splitlines()
        idx = int(target) - 1
        if not 0 <= idx < len(rows):
            raise Incomplete('CDN 序号超出范围')
        target = rows[idx].split()[0]
    return str(ipaddress.ip_address(target))


def internal(args):
    action, root, *rest = args
    if action == 'pid':
        pid = find_main(root)
        if pid:
            print(pid)
    elif action == 'valid-pid':
        return 0 if is_main(rest[0], Path(root) / '.config-run.json') else 1
    elif action == 'lock':
        lock_acquire(root, int(rest[0]))
    elif action == 'unlock':
        lock_release(root, int(rest[0]))
    elif action == 'supervise':
        supervise(root, *rest)
    elif action == 'cancel-switch':
        journal_path = Path(root) / '.cdn-switch.json'
        if journal_path.exists():
            journal = read_json(journal_path)
            backup = Path(journal['backup'])
            base = Path(journal['config'])
            if digest(base) not in (journal['old_base_hash'], journal['new_base_hash']):
                raise Changed('基础配置已被其他操作修改，保留恢复记录')
            if journal['pid'] and digest(Path(root) / '.config-run.json') not in journal['run_hashes']:
                raise Changed('运行配置已被其他操作修改，保留恢复记录')
            atomic_write(base, (backup / 'base.json').read_bytes())
            if journal['pid']:
                atomic_write(Path(root) / '.config-run.json', (backup / 'run.json').read_bytes())
            atomic_write(backup / 'stopped.json', journal_path.read_bytes())
            journal_path.unlink()
            print('已恢复原配置；服务保持停止')
    else:
        raise Incomplete('未知内部操作')
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == 'internal':
        return internal(argv[1:])
    parser = argparse.ArgumentParser(description='CDN 完整验证；检测默认不切换')
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--interface', default='')
    parser.add_argument('--binary', default=shutil.which('sing-box'))
    sub = parser.add_subparsers(dest='action', required=True)
    for name in ('test', 'set'):
        p = sub.add_parser(name)
        p.add_argument('target', nargs='?' if name == 'test' else None)
    p = sub.add_parser('ip')
    p.add_argument('--apply', action='store_true')
    sub.add_parser('list')
    sub.add_parser('recover')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    path = (args.config or root / 'config.json').resolve()
    config = read_json(path)
    if args.action == 'list':
        saved = root / '.cdn-results.json'
        if not saved.exists():
            print('没有完整验证记录，请先运行 sb cdn ip；旧列表不视为可用证明')
            return 1
        record = read_json(saved)
        print(f'验证时间: {record["time"]}（历史结果，切换前会重新验证）')
        if record['config_hash'] != digest(path) or record['config'] != str(path):
            print('注意：配置已变化或结果属于其他配置，历史结果已过期')
        for r in record['results']:
            if r['status'] == 'untested':
                continue
            print_result(r)
        untested = sum(r['status'] == 'untested' for r in record['results'])
        if untested:
            print(f'另有 {untested} 个未验证候选，不参与选择')
        ranked = rank(record['results'])
        rows = (root / 'cdn-ips.txt').read_text().splitlines() if (root / 'cdn-ips.txt').exists() else []
        if ranked and rows == [f'{r["ip"]} {r["median_ms"]}' for r in ranked]:
            print('cdn set 序号: ' + ', '.join(f'{i + 1}={r["ip"]}' for i, r in enumerate(ranked)))
        return 0
    if not args.binary:
        raise Incomplete('未找到 sing-box')
    settings = Settings.load(root)
    iface = physical_interface(args.interface)
    switch = Switcher(root, path, args.binary, iface, settings)
    mutating = args.action in ('set', 'recover') or (args.action == 'ip' and args.apply)
    if mutating and switch.journal.exists():
        switch.recover()
        if args.action == 'recover':
            return 0
        config = read_json(path)
    elif args.action == 'recover':
        switch.recover()
        return 0
    node = cdn_node(config)
    # A configuration error is shared by every candidate. Report it once before
    # scanning, and leave the previous results/cache untouched.
    probe_dns_servers(config)
    expected = snapshot(root, path)
    tester = Tester(root, config, args.binary, iface, settings)
    def cancel(signum, frame):
        tester.stop()
        raise KeyboardInterrupt
    previous = {sig: signal.signal(sig, cancel) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        if args.action in ('test', 'set'):
            ip = resolve_target(root, args.target or node['server'])
            result = tester.test(ip)
            print_result(result)
            save_results(root, path, expected['files'][str(path)], [result])
            if args.action == 'set':
                switch.apply(ip, expected, result)
            return 0 if result['status'] == 'ok' else 2 if result['status'] == 'incomplete' else 1
        print('TCP 粗筛仅产生候选；开始完整验证（不切换）…', flush=True)
        ips = discover(root, node, iface)
        selected = [node['server'], *[ip for ip in ips if ip != node['server']][:settings.limit]]
        results = []
        with futures.ThreadPoolExecutor(max_workers=settings.parallel) as pool:
            jobs = [pool.submit(tester.test, ip) for ip in selected]
            for job in futures.as_completed(jobs):
                result = job.result()
                results.append(result)
                print_result(result)
        results.extend({'ip': ip, 'time': stamp(), 'status': 'untested', 'rounds': []}
                       for ip in ips if ip not in selected)
        save_results(root, path, expected['files'][str(path)], results, scan=True)
        good = rank(results)
        if not good:
            print('本次未找到可用候选；原配置保留，历史地址不会被自动选中')
            return 1
        print(f'推荐: {good[0]["ip"]}；完整请求中位数 {good[0]["median_ms"]}ms')
        if args.apply:
            current = next(r for r in results if r['ip'] == node['server'])
            if current['status'] == 'ok':
                print('当前节点健康，保留原节点')
            elif current['status'] == 'incomplete':
                raise Incomplete('当前节点检测未完成，不自动切换')
            else:
                # A fresh validation is mandatory even after a successful scan.
                fresh = tester.test(good[0]['ip'])
                print_result(fresh)
                switch.apply(fresh['ip'], expected, fresh)
        else:
            print('仅检测，配置未修改；使用 sb cdn set <IP或序号> 切换')
        return 0
    finally:
        tester.stop()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('检测已取消，临时实例已清理；如存在未完成切换，请运行 sb cdn recover', file=sys.stderr)
        sys.exit(130)
    except (Incomplete, Changed, OSError, ValueError, subprocess.SubprocessError) as error:
        print('Error: ' + str(error), file=sys.stderr)
        sys.exit(2)
