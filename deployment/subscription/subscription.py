#!/usr/bin/env python3
"""Loopback-only CDN subscription adapter; Python standard library only."""
import argparse
import base64
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID


MAX_BODY = 1024 * 1024
DEVICES = {'iphone', 'openwrt', 'default'}


class Unavailable(Exception):
    pass


def read_pool(path):
    obj = json.loads(Path(path).read_text())
    addresses = obj['addresses']
    if not isinstance(addresses, list) or not 2 <= len(addresses) <= 32:
        raise ValueError('Pool requires 2 to 32 public IPs')
    values = []
    for value in addresses:
        address = ipaddress.ip_address(value)
        if not address.is_global:
            raise ValueError('Pool contains a non-public IP')
        values.append(str(address))
    if len(set(values)) != len(values):
        raise ValueError('Duplicate pool IPs')
    return values


def extract_uuid(body):
    try:
        text = body.decode('utf-8').strip()
        if not text.startswith('vless://'):
            text = base64.b64decode(text + '=' * (-len(text) % 4), validate=True).decode('utf-8')
        for line in text.splitlines():
            uri = urlsplit(line.strip())
            if uri.scheme == 'vless' and uri.username:
                return str(UUID(uri.username))
    except (ValueError, UnicodeError):
        pass
    raise Unavailable('No usable VLESS identity in upstream subscription')


def make_subscription(identity, addresses, offset, domain, ws_path):
    rotated = addresses[offset % len(addresses):] + addresses[:offset % len(addresses)]
    query = urlencode({'encryption': 'none', 'security': 'tls', 'sni': domain,
                       'fp': 'chrome', 'type': 'ws', 'host': domain, 'path': ws_path})
    lines = []
    for index, address in enumerate(rotated):
        name = 'proxy-cdn' if index == 0 else f'proxy-cdn-backup-{index:02d}'
        authority = '[' + address + ']' if ':' in address else address
        lines.append(f'vless://{identity}@{authority}:443?{query}#{name}')
    return base64.b64encode(('\n'.join(lines) + '\n').encode())


class Adapter:
    def __init__(self, config, fetch=None):
        self.config = config
        if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?', config['domain']) or not config['ws_path'].startswith('/'):
            raise ValueError('Unexpected CDN domain/path')
        if not isinstance(config.get('token'), str) or len(config['token']) < 16:
            raise ValueError('Missing subscription token')
        if not config['clients'] or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', x)
                                        for x in config['clients']):
            raise ValueError('Invalid client allowlist')
        upstream = urlsplit(config['upstream'])
        if upstream.scheme != 'http' or upstream.hostname != '127.0.0.1' or upstream.path not in ('', '/'):
            raise ValueError('Upstream must be a loopback HTTP service')
        read_pool(config['pool_path'])
        self.fetch = fetch or self.fetch_identity
        Path(config['state_path']).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with sqlite3.connect(config['state_path']) as db:
            db.execute('CREATE TABLE IF NOT EXISTS rotations (client TEXT, device TEXT, next INTEGER NOT NULL, PRIMARY KEY(client, device))')
        os.chmod(config['state_path'], 0o600)

    def fetch_identity(self, client):
        # Preserve S-UI's live subscription access control; never cache identities.
        url = self.config['upstream'].rstrip('/') + '/sub/' + quote(client, safe='')
        try:
            opener = build_opener(ProxyHandler({}))
            with opener.open(Request(url, headers={'User-Agent': 'nongli-cdn-subscription/1'}), timeout=5) as response:
                body = response.read(MAX_BODY + 1)
                if len(body) > MAX_BODY:
                    raise Unavailable('Upstream response too large')
                return extract_uuid(body)
        except (HTTPError, OSError, ValueError) as error:
            raise Unavailable('Upstream unavailable') from error

    def response(self, target):
        parsed = urlsplit(target)
        match = re.fullmatch(r'/sub-cdn/([A-Za-z0-9_-]{1,64})', parsed.path)
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=8)
        token = query.get('token', [])
        if not match or len(token) != 1 or not hmac.compare_digest(token[0].encode(), self.config['token'].encode()):
            return 403, b'Forbidden\n'
        client = match[1]
        device = query.get('device', ['default'])
        if client not in self.config['clients']:
            return 403, b'Forbidden\n'
        if len(device) != 1 or device[0] not in DEVICES:
            return 400, b'Invalid device\n'
        identity = self.fetch(client)
        addresses = read_pool(self.config['pool_path'])
        # Each device advances independently. Failed authentication/upstream does not rotate.
        with sqlite3.connect(self.config['state_path'], timeout=5) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT next FROM rotations WHERE client=? AND device=?', (client, device[0])).fetchone()
            offset = row[0] if row else 0
            body = make_subscription(identity, addresses, offset, self.config['domain'], self.config['ws_path'])
            db.execute('INSERT INTO rotations VALUES (?, ?, ?) ON CONFLICT(client,device) DO UPDATE SET next=excluded.next',
                       (client, device[0], (offset + 1) % len(addresses)))
        return 200, body


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Request URLs contain credentials.

    def do_GET(self):
        try:
            status, body = self.server.adapter.response(self.path)
        except Unavailable:
            status, body = 502, b'Subscription upstream unavailable\n'
        except ValueError:
            status, body = 400, b'Invalid request or pool\n'
        except Exception:
            status, body = 503, b'Subscription unavailable\n'
        self.send_response(status)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        for header in ('Cache-Control', 'CDN-Cache-Control', 'Cloudflare-CDN-Cache-Control'):
            self.send_header(header, 'private, no-store, max-age=0')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--port', type=int, default=2097)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    adapter = Adapter(json.loads(args.config.read_text()))
    if args.check:
        print('CDN subscription configuration valid')
        return
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.adapter = adapter
    server.serve_forever()


if __name__ == '__main__':
    main()
