#!/usr/bin/env python3
"""Prepare, probe and deploy an HTTPS CDN subscription without changing sb's active node."""
import argparse
import concurrent.futures
from datetime import datetime, timezone, timedelta
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ASSETS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import cdn
import lib
from deployment.subscription import subscription


def probe_pool(args):
    config = cdn.read_json(args.client_config)
    node = cdn.cdn_node(config)
    # Probe DNS is deliberately encrypted and forced through each candidate.
    # A user's existing split DNS config may include local/unencrypted upstreams.
    config['dns'] = {'servers': [{'tag': 'remote', 'type': 'tls', 'server': '8.8.8.8',
                                'server_port': 853, 'tls': {'enabled': True, 'server_name': 'dns.google'}}],
                     'final': 'remote', 'strategy': 'ipv4_only'}
    interface = cdn.physical_interface(args.interface)
    addresses = [node['server'], *args.ip]
    if args.scan:
        addresses.extend(cdn.discover(ROOT, node, interface))
    else:
        addresses.extend(x[4][0] for x in socket.getaddrinfo(node['tls']['server_name'], 443, socket.AF_INET))
    addresses = list(dict.fromkeys(addresses))[:args.limit]
    with tempfile.TemporaryDirectory(prefix='sb-subscription-probe-') as folder:
        tester = cdn.Tester(Path(folder), config, shutil.which('sing-box'), interface, cdn.Settings())
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                results = []
                for result in executor.map(tester.test, addresses):
                    cdn.print_result(result)
                    results.append(result)
        finally:
            tester.stop()
    good = cdn.rank(results)
    if len(good) < 2:
        raise ValueError('至少需要两个完整验证通过的 IP；保留原订阅池')
    pool = {'addresses': [r['ip'] for r in good], 'checked_at': datetime.now(timezone.utc).isoformat(),
            'domain': node['tls']['server_name'], 'ws_path': node['transport']['path'],
            'checked_from': 'This host WAN; home broadband and cellular require their own tests',
            'verification': 'TLS + WS + VLESS HTTPS + encrypted DNS; 3 rounds'}
    cdn.write_json(args.output, pool)
    print('已生成订阅 IP 池：', args.output)


def prepare(args):
    env = lib._read_env(str(args.env_file))
    domain, token = env.get('DOMAIN', ''), env.get('SUB_TOKEN', '')
    if domain != 'nongliba.cc' or env.get('SNI_ROUTING') != 'true':
        raise ValueError('本部署模板需要 DOMAIN=nongliba.cc 且 SNI_ROUTING=true')
    if len(token) < 16:
        raise ValueError('环境文件缺少有效 SUB_TOKEN')
    pool = json.loads(args.pool.read_text())
    subscription.read_pool(args.pool)
    checked = datetime.fromisoformat(pool['checked_at'].replace('Z', '+00:00'))
    if checked.tzinfo is None:
        raise ValueError('IP 池时间缺少时区')
    age = datetime.now(timezone.utc) - checked
    if age < timedelta(minutes=-5) or age > timedelta(days=1):
        raise ValueError('IP 池验证时间无效或超过 24 小时，请重新 probe-pool')
    if pool.get('domain') != domain or pool.get('ws_path') != env.get('CDN_WS_PATH', '/ws'):
        raise ValueError('IP 池验证的域名或 WS 路径与部署目标不同，请重新 probe-pool')
    nginx_dir = env.get('NGINX_CONF_DIR', '/etc/nginx/conf.d')
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', nginx_dir) or '..' in Path(nginx_dir).parts:
        raise ValueError('无效的 NGINX_CONF_DIR')
    runtime = {'domain': domain, 'ws_path': env.get('CDN_WS_PATH', '/ws'), 'token': token,
               'clients': args.client, 'upstream': 'http://127.0.0.1:2096',
               'pool_path': '/etc/cdn-subscription/pool.json',
               'state_path': '/var/lib/cdn-subscription/rotation.sqlite3'}
    files = {'subscription.py': (ASSETS / 'subscription.py').read_bytes(),
             'cdn-subscription.location': (ASSETS / 'cdn-subscription.location').read_bytes(),
             'cdn-subscription.service': (ASSETS / 'cdn-subscription.service').read_bytes(),
             'install.py': (ASSETS / 'install.py').read_bytes(),
             'config.json': (json.dumps(runtime, indent=2)+'\n').encode(),
             'pool.json': (json.dumps(pool, indent=2)+'\n').encode(),
             'plan.json': json.dumps({'nginx_config': nginx_dir+'/nongli.conf'}).encode()}
    # Validate the generated config without touching the production state path.
    with tempfile.TemporaryDirectory() as temp:
        candidate = dict(runtime, pool_path=str(args.pool.resolve()), state_path=temp+'/state.sqlite3')
        subscription.Adapter(candidate)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with io.BytesIO() as buffer:
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), 0o600
                archive.addfile(info, io.BytesIO(data))
        cdn.atomic_write(args.output, buffer.getvalue(), mode=0o600)
        os.chmod(args.output, 0o600)
    print('私有部署包：', args.output)
    print('目标：https://nongliba.cc/sub-cdn/<client>；保留 /sub/ 和现有 S-UI 入站')
    print('新服务仅监听 127.0.0.1:2097；修改 nginx 前备份，验证失败自动恢复')
    print('尚未修改 VPS；部署包含 token，请保持私有')


def deploy(args):
    if not re.fullmatch(r'[A-Za-z0-9_@.:-]+', args.ssh):
        raise ValueError('无效的 SSH 目标')
    data = args.bundle.read_bytes()
    # Extract a fixed set of regular files into a private temporary directory.
    bootstrap = """import io, pathlib, subprocess, sys, tarfile, tempfile
data = sys.stdin.buffer.read(10485761)
if len(data) > 10485760: raise SystemExit('Bundle too large')
allowed = {'subscription.py','cdn-subscription.location','cdn-subscription.service','install.py','config.json','pool.json','plan.json'}
with tempfile.TemporaryDirectory(prefix='sb-cdn-install-') as folder:
    root = pathlib.Path(folder)
    with tarfile.open(fileobj=io.BytesIO(data),mode='r:gz') as archive:
        members = archive.getmembers()
        if len(members) != len(allowed) or {m.name for m in members} != allowed or any(not m.isfile() or m.size > 1048576 for m in members):
            raise SystemExit('Invalid deployment bundle')
        for member in members:
            target = root/member.name
            target.write_bytes(archive.extractfile(member).read())
            target.chmod(0o600)
    subprocess.run(['python3',str(root/'install.py'),str(root)],check=True)
"""
    result = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', args.ssh,
                             'python3 -c ' + __import__('shlex').quote(bootstrap)], input=data)
    if result.returncode:
        raise ValueError('部署未完成；请查看上面的回滚结果')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client-config', type=Path, default=ROOT/'config.json')
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('probe-pool', help='复用 CDN 完整探测生成订阅池，不切换本机代理')
    p.add_argument('--ip', action='append', default=[])
    p.add_argument('--scan', action='store_true')
    p.add_argument('--interface', default='')
    p.add_argument('--limit', type=int, default=8, choices=range(2,33))
    p.add_argument('--output', type=Path, default=ROOT/'.subscription-pool.json')
    p = sub.add_parser('prepare', help='生成私有部署包，不连接或修改服务器')
    p.add_argument('--env-file', type=Path, required=True)
    p.add_argument('--pool', type=Path, default=ROOT/'.subscription-pool.json')
    p.add_argument('--client', action='append', required=True)
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('deploy', help='通过 SSH 部署准备好的包，失败回滚')
    p.add_argument('--ssh', required=True)
    p.add_argument('--bundle', type=Path, required=True)
    args = parser.parse_args()
    try:
        {'probe-pool': probe_pool, 'prepare': prepare, 'deploy': deploy}[args.action](args)
    except (ValueError, OSError, KeyError, cdn.Incomplete):
        # Do not print config contents or upstream exception URLs containing credentials.
        parser.exit(1, '订阅操作未完成：请检查候选池、配置或部署输出；未覆盖现有订阅池。\n')


if __name__ == '__main__':
    main()
