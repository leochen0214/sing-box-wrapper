"""Run with: python3 -m unittest discover -s tests -p 'test_env_sync.py' -v

Uses temporary configs and isolated local listeners; never changes system settings.
"""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import lib


OLD_IP = '192.0.2.10'
NEW_IP = '198.51.100.20'


def sample_config():
    return {
        'log': {'level': 'warn'},
        'dns': {'servers': [{'tag': 'local', 'type': 'udp', 'server': '223.5.5.5'}]},
        'inbounds': [
            {'type': 'mixed', 'listen': '127.0.0.1', 'listen_port': 10887},
            {'type': 'tun', 'address': ['172.18.0.1/30'],
             'route_exclude_address': [f'{OLD_IP}/32', '10.0.0.0/8', '203.0.113.1/32']},
        ],
        'outbounds': [
            {'type': 'selector', 'tag': 'proxy',
             'outbounds': ['proxy-reality', 'proxy-cdn'], 'default': 'proxy-cdn'},
            {'type': 'vless', 'tag': 'proxy-reality', 'server': OLD_IP,
             'server_port': 443, 'uuid': '00000000-0000-4000-8000-000000000001'},
            {'type': 'shadowtls', 'tag': 'shadowtls-out', 'server': OLD_IP,
             'server_port': 443, 'version': 3, 'password': 'test-only',
             'tls': {'enabled': True, 'server_name': 'example.com'}},
            {'type': 'vless', 'tag': 'proxy-cdn', 'server': '203.0.113.1',
             'server_port': 443, 'uuid': '00000000-0000-4000-8000-000000000002'},
            {'type': 'direct', 'tag': 'direct'},
        ],
        'route': {'final': 'proxy', 'rules': [
            {'domain_suffix': ['example.org'], 'outbound': 'direct'},
        ]},
    }


@unittest.skipUnless(shutil.which('sing-box'), 'sing-box is required for config validation')
class EnvSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sb-env-sync-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / 'config.json'
        self.original = sample_config()
        self.base.write_text(json.dumps(self.original))
        (self.root / '.env').write_text(f'VPS_IP={NEW_IP}\nCDN_IP=203.0.113.99\n')
        (self.root / 'proxy-domains.txt').write_text('example.net\n')
        self.register_vps()

    def register_vps(self, path=None, env_file='.env', bindings=None):
        lib._register_profile(str(path or self.base), {
            'source': 'vps', 'env': env_file,
            'ip_outbounds': bindings or {'proxy-reality': 'vless', 'shadowtls-out': 'shadowtls'},
        })

    def sync(self, path=None):
        with contextlib.redirect_stderr(io.StringIO()):
            return lib._load_synced_config(str(path or self.base))

    def test_ip_change_preserves_settings_and_cdn_and_is_idempotent(self):
        result = self.sync()
        expected = copy.deepcopy(self.original)
        for ob in expected['outbounds']:
            if ob['tag'] in ('proxy-reality', 'shadowtls-out'):
                ob['server'] = NEW_IP
        expected['inbounds'][1]['route_exclude_address'] = [
            '10.0.0.0/8', '203.0.113.1/32', f'{NEW_IP}/32',
        ]
        self.assertEqual(result, expected)
        self.assertEqual(json.loads(self.base.read_text()), expected)
        modified = self.base.stat().st_mtime_ns
        self.sync()
        self.assertEqual(self.base.stat().st_mtime_ns, modified)

    def test_profile_inherits_ip_but_can_override_other_settings(self):
        profile = self.root / 'config-dmit.json'
        profile.write_text(self.base.read_text())
        (self.root / '.env.dmit').write_text('CDN_IP=203.0.113.77\n')
        self.register_vps(profile, '.env.dmit')
        result = self.sync(profile)
        self.assertEqual(result['outbounds'][1]['server'], NEW_IP)
        self.assertEqual(lib._read_env(str(self.root / '.env.dmit'))['CDN_IP'], '203.0.113.77')
        (self.root / '.env').write_text('VPS_IP=198.51.100.21\n')
        self.assertEqual(self.sync(profile)['outbounds'][1]['server'], '198.51.100.21')

    def test_other_vps_keeps_explicit_ip(self):
        profile = self.root / 'config-vps.json'
        profile.write_text(self.base.read_text())
        (self.root / '.env.vps').write_text(f'VPS_IP={OLD_IP}\n')
        self.register_vps(profile, '.env.vps')
        self.assertEqual(self.sync(profile)['outbounds'][1]['server'], OLD_IP)

    def test_subscription_is_unchanged_even_if_tag_matches_self_hosted(self):
        backup = self.root / 'config-backup.json'
        backup.write_text(self.base.read_text())
        lib._register_profile(str(backup), {'source': 'subscription'})
        original_bytes = backup.read_bytes()
        (self.root / '.env').write_text('VPS_IP=invalid\n')
        self.assertEqual(self.sync(backup), self.original)
        self.assertEqual(backup.read_bytes(), original_bytes)
        (self.root / '.env.backup').write_text(f'VPS_IP={NEW_IP}\n')
        self.assertEqual(self.sync(backup), self.original)
        self.assertEqual(backup.read_bytes(), original_bytes)

    def test_unregistered_external_config_is_unchanged(self):
        external = self.root / 'config-external.json'
        external.write_text(self.base.read_text())
        (self.root / '.env.external').write_text(f'VPS_IP={NEW_IP}\n')
        self.assertEqual(self.sync(external), self.original)

    def test_registered_profile_missing_env_is_an_error(self):
        profile = self.root / 'config-dmit.json'
        profile.write_text(self.base.read_text())
        self.register_vps(profile, '.env.dmit')
        with self.assertRaises(FileNotFoundError):
            self.sync(profile)
        self.assertEqual(json.loads(profile.read_text()), self.original)

    def test_missing_duplicate_or_changed_binding_is_an_error(self):
        for change in ('missing', 'duplicate', 'type'):
            with self.subTest(change=change):
                config = copy.deepcopy(self.original)
                if change == 'missing':
                    config['outbounds'][1]['tag'] = 'renamed'
                elif change == 'duplicate':
                    config['outbounds'].append(copy.deepcopy(config['outbounds'][1]))
                else:
                    config['outbounds'][1]['type'] = 'trojan'
                self.base.write_text(json.dumps(config))
                with self.assertRaisesRegex(ValueError, '出站 proxy-reality'):
                    self.sync()
                self.assertEqual(json.loads(self.base.read_text()), config)

    def test_invalid_or_missing_ip_leaves_config_untouched(self):
        before = self.base.read_bytes()
        for value in ('invalid', '', '999.1.2.3'):
            with self.subTest(value=value):
                (self.root / '.env').write_text(f'VPS_IP={value}\n')
                with self.assertRaisesRegex(ValueError, 'VPS_IP'):
                    self.sync()
                self.assertEqual(self.base.read_bytes(), before)
        (self.root / '.env').unlink()
        with self.assertRaises(FileNotFoundError):
            self.sync()
        self.assertEqual(self.base.read_bytes(), before)

    def test_failed_singbox_check_preserves_existing_config(self):
        invalid = copy.deepcopy(self.original)
        invalid['log']['level'] = 'invalid-level'
        self.base.write_text(json.dumps(invalid))
        before = self.base.read_bytes()
        with self.assertRaisesRegex(ValueError, '配置校验失败'):
            self.sync()
        self.assertEqual(self.base.read_bytes(), before)
        self.assertEqual(list(self.root.glob('.sb-config-*')), [])

    def test_ipv6_replaces_only_old_host_routes(self):
        (self.root / '.env').write_text('VPS_IP=2001:db8::20\n')
        result = self.sync()
        self.assertEqual(result['outbounds'][1]['server'], '2001:db8::20')
        self.assertIn('2001:db8::20/128', result['inbounds'][1]['route_exclude_address'])
        self.assertNotIn(f'{OLD_IP}/32', result['inbounds'][1]['route_exclude_address'])

    def test_init_uses_inherited_ip_and_rejects_bad_ip_without_overwriting(self):
        template = self.root / 'config.template.json'
        content = json.dumps(self.original).replace(OLD_IP, '${VPS_IP}')
        template.write_text(content)
        env = self.root / '.env.dmit'
        env.write_text('SS_CLIENT_PASSWORD=test-only\n')
        out = self.root / 'config-dmit.json'
        lib.cmd_init_config(str(env), str(template), str(out))
        self.assertEqual(json.loads(out.read_text())['outbounds'][1]['server'], NEW_IP)
        _, registry = lib._read_profiles(str(out))
        self.assertEqual(registry['profiles'][out.name], {
            'source': 'vps', 'env': '.env.dmit',
            'ip_outbounds': {'proxy-reality': 'vless', 'shadowtls-out': 'shadowtls'},
            'template': {'path': 'config.template.json', 'defaults': json.loads(out.read_text())},
        })
        before = out.read_bytes()
        env.write_text('VPS_IP=invalid\n')
        with self.assertRaisesRegex(ValueError, 'VPS_IP'):
            lib.cmd_init_config(str(env), str(template), str(out))
        self.assertEqual(out.read_bytes(), before)

    def test_init_binds_template_variables_with_arbitrary_outbound_names(self):
        template = self.root / 'custom.template.json'
        template.write_text(json.dumps(self.original).replace(OLD_IP, '${VPS_IP}').replace('proxy-reality', 'my-vps'))
        env = self.root / '.env.custom'
        env.write_text('SS_CLIENT_PASSWORD=test-only\n')
        out = self.root / 'arbitrary-name.json'
        lib.cmd_init_config(str(env), str(template), str(out))
        (self.root / '.env').write_text('VPS_IP=198.51.100.21\n')
        self.assertEqual(self.sync(out)['outbounds'][1]['server'], '198.51.100.21')
        _, registry = lib._read_profiles(str(out))
        self.assertIn('my-vps', registry['profiles'][out.name]['ip_outbounds'])

    def test_simplified_init_registers_renamed_proxy_binding(self):
        template = self.root / 'config.template.json'
        template.write_text(json.dumps(self.original).replace(OLD_IP, '${VPS_IP}'))
        lib.cmd_init_config(str(self.root / '.env'), str(template), str(self.base))
        _, registry = lib._read_profiles(str(self.base))
        self.assertEqual(registry['profiles'][self.base.name]['ip_outbounds'], {'proxy': 'vless'})
        (self.root / '.env').write_text('VPS_IP=198.51.100.21\n')
        result = self.sync()
        proxy = next(ob for ob in result['outbounds'] if ob['tag'] == 'proxy')
        self.assertEqual(proxy['server'], '198.51.100.21')

    def test_init_does_not_invent_binding_from_a_familiar_node_name(self):
        template = self.root / 'config.template.json'
        template.write_text(json.dumps(self.original))  # 没有 ${VPS_IP} 字段
        before = self.base.read_bytes()
        with self.assertRaisesRegex(ValueError, '没有有效的 VPS_IP 出站绑定'):
            lib.cmd_init_config(str(self.root / '.env'), str(template), str(self.base))
        self.assertEqual(self.base.read_bytes(), before)

    def test_sub_overwrites_old_vps_registration_even_with_same_node_tag(self):
        (self.root / 'config.template.json').write_text(json.dumps(self.original))
        profile = self.root / 'config-backup.json'
        profile.write_text(self.base.read_text())
        (self.root / '.env.backup').write_text(f'VPS_IP={NEW_IP}\n')
        self.register_vps(profile, '.env.backup')
        source = self.root / 'source.json'
        source.write_text(json.dumps({'outbounds': [self.original['outbounds'][1]]}))
        with contextlib.redirect_stdout(io.StringIO()):
            lib.cmd_sub_parse(source.as_uri(), '', str(self.root), 'backup')
        before = profile.read_bytes()
        self.assertEqual(self.sync(profile)['outbounds'][1]['server'], OLD_IP)
        self.assertEqual(profile.read_bytes(), before)
        _, registry = lib._read_profiles(str(profile))
        self.assertEqual(registry['profiles'][profile.name], {'source': 'subscription'})
        self.assertEqual(registry['profiles'][self.base.name]['source'], 'vps')

    def test_failed_generation_restores_old_config_and_registration(self):
        invalid = copy.deepcopy(self.original)
        invalid['log']['level'] = 'invalid-level'
        before = self.base.read_bytes()
        _, registry = lib._read_profiles(str(self.base))
        with self.assertRaisesRegex(ValueError, '配置校验失败'):
            lib._write_generated_config(invalid, str(self.base), {'source': 'subscription'}, str(self.root))
        self.assertEqual(self.base.read_bytes(), before)
        self.assertEqual(lib._read_profiles(str(self.base))[1], registry)

    def test_interrupted_registration_blocks_sync_instead_of_using_stale_source(self):
        original_register = lib._register_profile
        def fail_final_registration(path, profile):
            if profile == {'source': 'subscription'}:
                raise OSError('simulated registry write failure')
            original_register(path, profile)
        with patch.object(lib, '_register_profile', side_effect=fail_final_registration):
            with self.assertRaisesRegex(OSError, 'registry write failure'):
                lib._write_generated_config(self.original, str(self.base), {'source': 'subscription'}, str(self.root))
        before = self.base.read_bytes()
        with self.assertRaisesRegex(ValueError, '配置生成尚未完成'):
            self.sync()
        self.assertEqual(self.base.read_bytes(), before)

    def test_invalid_registry_never_falls_back_to_node_name_inference(self):
        for content in ('broken JSON', '{"version": 2, "profiles": {}}',
                        '{"version": 1, "profiles": {"config.json": {"source": "unknown"}}}'):
            with self.subTest(content=content):
                (self.root / '.sb-profiles.json').write_text(content)
                before = self.base.read_bytes()
                with self.assertRaises(ValueError):
                    self.sync()
                self.assertEqual(self.base.read_bytes(), before)

    def test_external_config_validates_rulesets_from_runtime_directory(self):
        runtime = self.root / 'runtime'
        (runtime / 'ruleset').mkdir(parents=True)
        (runtime / 'proxy-domains.txt').write_text('example.net\n')
        (runtime / 'ruleset' / 'custom.json').write_text(json.dumps({
            'version': 1, 'rules': [{'domain_suffix': ['example.org']}],
        }))
        config = copy.deepcopy(self.original)
        config['route']['rule_set'] = [{
            'tag': 'custom', 'type': 'local', 'format': 'source', 'path': 'ruleset/custom.json',
        }]
        self.base.write_text(json.dumps(config))
        run = runtime / 'run.json'
        with patch.object(lib, '_detect_sys_dns', return_value=None), \
             contextlib.redirect_stderr(io.StringIO()):
            lib.cmd_build_run_config(str(self.base), str(run), str(runtime), 'mixed', '')
        self.assertEqual(json.loads(run.read_text())['outbounds'][1]['server'], NEW_IP)

    def test_check_and_export_use_updated_ip(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            lib.cmd_check_vps_ips(str(self.base))
        self.assertEqual(output.getvalue().strip(), NEW_IP)
        (self.root / '.env').write_text('VPS_IP=198.51.100.21\n')
        exported = self.root / 'export.json'
        with contextlib.redirect_stderr(io.StringIO()):
            lib.cmd_export_ios(str(self.base), str(exported), str(self.root), '')
        self.assertEqual(json.loads(exported.read_text())['outbounds'][1]['server'], '198.51.100.21')

    def test_all_runtime_modes_use_updated_ip(self):
        for mode in ('mixed', 'tun', 'claude'):
            with self.subTest(mode=mode):
                run = self.root / f'run-{mode}.json'
                with patch.object(lib, '_detect_sys_dns', return_value=None), \
                     patch.object(lib.sys, 'platform', 'linux'), \
                     contextlib.redirect_stderr(io.StringIO()):
                    lib.cmd_build_run_config(str(self.base), str(run), str(self.root), mode, '')
                self.assertEqual(json.loads(run.read_text())['outbounds'][1]['server'], NEW_IP)

    def test_domain_wildcards_cover_changed_service_ids_and_regions_only(self):
        (self.root / 'proxy-domains.txt').write_text(
            '# suffix and wildcard\nexample.net\nantigravity-cli-auto-updater-*.run.app\n')
        match = lib._read_domain_matchers(str(self.root), 'proxy-domains.txt')
        self.assertEqual(match['domain_suffix'], ['example.net'])
        patterns = [re.compile(p) for p in match['domain_regex']]
        for host in (
            'antigravity-cli-auto-updater-974169037036.us-central1.run.app',
            'antigravity-cli-auto-updater-123.europe-west1.run.app',
            'antigravity-cli-auto-updater-new-service.asia-east1.run.app',
            'ANTIGRAVITY-CLI-AUTO-UPDATER-123.US-WEST1.RUN.APP.',
        ):
            self.assertTrue(any(p.search(host) for p in patterns), host)
        for host in (
            'run.app', 'other-service-123.us-central1.run.app',
            'x-antigravity-cli-auto-updater-123.us-central1.run.app',
            'antigravity-cli-auto-updater-123.us-central1.run.app.evil.example',
            'antigravity-cli-auto-updater-123.us-central1.not-run.app',
        ):
            self.assertFalse(any(p.search(host) for p in patterns), host)

    def test_wildcard_only_and_empty_lists_select_the_correct_dns_upstream(self):
        names = (
            'antigravity-cli-auto-updater-974169037036.us-central1.run.app',
            'antigravity-cli-auto-updater-123.europe-west1.run.app',
            'other-service-123.us-central1.run.app',
        )
        source = copy.deepcopy(self.original)
        source['dns'] = {
            'servers': [
                {'tag': tag, 'type': 'hosts', 'predefined': {host: [ip] for host in names}}
                for tag, ip in (('remote', '192.0.2.123'), ('local', '198.51.100.123'))
            ], 'final': 'local', 'strategy': 'ipv4_only',
        }
        source['route']['default_domain_resolver'] = 'local'
        for contents in ('antigravity-cli-auto-updater-*.run.app\n', '# empty\n'):
            (self.root / 'proxy-domains.txt').write_text(contents)
            for mode in ('mixed', 'claude'):
                with self.subTest(mode=mode, contents=contents):
                    run = self.root / 'run.json'
                    with patch.object(lib, '_load_synced_config', return_value=copy.deepcopy(source)), \
                         patch.object(lib.sys, 'platform', 'linux'):
                        lib.cmd_build_run_config(str(self.base), str(run), str(self.root), mode, '')
                    runtime = json.loads(run.read_text())
                    runtime['log'] = {'level': 'error'}
                    with self.running_config(runtime) as ports:
                        for index, host in enumerate(names):
                            question = b''.join(bytes([len(label)]) + label.encode()
                                                for label in host.split('.')) + b'\0' + struct.pack('!HH', 1, 1)
                            packet = struct.pack('!HHHHHH', 1234, 0x100, 1, 0, 0, 0) + question
                            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                                client.settimeout(2)
                                client.sendto(packet, ('127.0.0.1', ports['direct']))
                                response = client.recv(4096)
                            self.assertEqual(response[:2], packet[:2])
                            self.assertEqual(struct.unpack('!H', response[2:4])[0] & 15, 0)
                            expected = '192.0.2.123' if contents.startswith('antigravity') and index < 2 else '198.51.100.123'
                            self.assertIn(socket.inet_aton(expected), response[12 + len(question):])

    def test_ios_export_keeps_wildcard_and_suffix_routes(self):
        (self.root / 'proxy-domains.txt').write_text('example.net\nantigravity-cli-auto-updater-*.run.app\n')
        exported = self.root / 'export.json'
        with contextlib.redirect_stderr(io.StringIO()):
            lib.cmd_export_ios(str(self.base), str(exported), str(self.root), '')
        rules = json.loads(exported.read_text())['route']['rules']
        custom = next(r for r in rules if r.get('outbound') == 'proxy' and 'domain_regex' in r)
        self.assertEqual(custom['domain_suffix'], ['example.net'])
        self.assertTrue(any(re.search(p, 'antigravity-cli-auto-updater-123.eu.run.app')
                            for p in custom['domain_regex']))

    def test_claude_starts_and_enforces_preserved_dns_ruleset(self):
        source = copy.deepcopy(self.original)
        source['route']['rule_set'] = [{
            'tag': 'dns-ads', 'type': 'local', 'format': 'source', 'path': 'dns-ads.json',
        }]
        source['dns']['rules'] = [{'rule_set': ['dns-ads'], 'action': 'reject'}]
        (self.root / 'dns-ads.json').write_text(json.dumps({
            'version': 1, 'rules': [{'domain': ['blocked.example']}],
        }))
        self.base.write_text(json.dumps(source))
        run = self.root / 'run.json'
        with patch.object(lib.sys, 'platform', 'linux'), contextlib.redirect_stderr(io.StringIO()):
            lib.cmd_build_run_config(str(self.base), str(run), str(self.root), 'claude', '')
        runtime = json.loads(run.read_text())
        runtime['log'] = {'level': 'error'}
        with self.running_config(runtime) as ports:
            question = b'\x07blocked\x07example\x00' + struct.pack('!HH', 1, 1)
            packet = struct.pack('!HHHHHH', 1234, 0x100, 1, 0, 0, 0) + question
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(3)
                client.sendto(packet, ('127.0.0.1', ports['direct']))
                response = client.recv(4096)
            self.assertGreaterEqual(len(response), 12)
            self.assertEqual(response[:2], packet[:2])
            self.assertNotEqual(struct.unpack('!H', response[2:4])[0] & 15, 0)

    def test_google_services_and_encrypted_dns_use_proxy_before_cn_rules(self):
        events = queue.Queue()

        class Upstream(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                data = b''
                while b'\r\n\r\n' not in data and len(data) < 8192:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                authority = data.split(b'\r\n', 1)[0].decode().split()[1]
                events.put((self.server.label, authority))
                self.request.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')

        with socketserver.ThreadingTCPServer(('127.0.0.1', 0), Upstream) as proxy, \
             socketserver.ThreadingTCPServer(('127.0.0.1', 0), Upstream) as direct:
            threads = []
            for server, label in ((proxy, 'proxy'), (direct, 'direct')):
                server.label = label
                server.daemon_threads = True
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                threads.append(thread)
            try:
                source = copy.deepcopy(self.original)
                source['outbounds'] = [
                    {'type': 'http', 'tag': label, 'server': '127.0.0.1',
                     'server_port': server.server_address[1]}
                    for server, label in ((proxy, 'proxy'), (direct, 'direct'))
                ]
                # 模拟 Google 域名同时命中国内直连；mixed 的默认出口也设成 direct，
                # 防止仅凭默认代理掩盖 Google 规则未命中的问题。
                source['route']['final'] = 'direct'
                source['route']['rules'].insert(0, {
                    'domain_suffix': ['gstatic.com', 'google.com.hk', 'run.app'],
                    'outbound': 'direct',
                })
                (self.root / 'ruleset').mkdir()
                shutil.copy2(REPO / 'ruleset/geosite-google.srs', self.root / 'ruleset/geosite-google.srs')
                (self.root / 'proxy-domains.txt').write_text('dns.google\nantigravity-cli-auto-updater-*.run.app\n')
                run = self.root / 'run.json'
                for mode in ('mixed', 'tun', 'claude'):
                    with patch.object(lib, '_load_synced_config', return_value=copy.deepcopy(source)), \
                         patch.object(lib.sys, 'platform', 'linux'):
                        lib.cmd_build_run_config(str(self.base), str(run), str(self.root), mode, '')
                    runtime = json.loads(run.read_text())
                    runtime['inbounds'] = [i for i in runtime['inbounds'] if i['type'] != 'tun']
                    runtime['log'] = {'level': 'error'}
                    cases = [
                        ('8.8.8.8', 443, 'proxy'), ('8.8.4.4', 853, 'proxy'),
                        ('[2001:4860:4860::8888]', 443, 'proxy'),
                        ('[2001:4860:4860::8844]', 853, 'proxy'),
                        ('dns.google', 443, 'proxy'),
                        ('antigravity-cli-auto-updater-974169037036.us-central1.run.app', 443, 'proxy'),
                        ('antigravity-cli-auto-updater-123.europe-west1.run.app', 443, 'proxy'),
                        ('antigravity-ide-auto-updater-974169037036.us-central1.run.app', 443, 'proxy'),
                        ('fonts.gstatic.com', 443, 'proxy'), ('google.com.hk', 443, 'proxy'),
                        ('youtube.com', 443, 'proxy'),
                        ('8.8.8.8', 80, 'direct'), ('1.1.1.1', 443, 'direct'),
                    ]
                    with self.running_config(runtime) as ports:
                        for host, port, expected in cases:
                            with self.subTest(mode=mode, host=host, port=port):
                                authority = f'{host}:{port}'
                                with socket.create_connection(('127.0.0.1', ports['mixed']), timeout=2) as client:
                                    client.sendall((f'GET http://{authority}/ HTTP/1.1\r\n'
                                                    f'Host: {authority}\r\nConnection: close\r\n\r\n').encode())
                                    self.assertEqual(events.get(timeout=3), (expected, authority))
            finally:
                for server in (proxy, direct):
                    server.shutdown()
                for thread in threads:
                    thread.join(timeout=2)

    def test_google_ruleset_selects_remote_dns_before_local_policy(self):
        names = ('fonts.gstatic.com', 'google.com.hk',
                 'antigravity-ide-auto-updater-123.europe-west1.run.app', 'example.org')
        (self.root / 'ruleset').mkdir()
        shutil.copy2(REPO / 'ruleset/geosite-google.srs', self.root / 'ruleset/geosite-google.srs')
        (self.root / 'proxy-domains.txt').write_text('# no manual Google entries\n')
        source = copy.deepcopy(self.original)
        source['dns'] = {
            'servers': [
                {'tag': tag, 'type': 'hosts', 'predefined': {host: [ip] for host in names}}
                for tag, ip in (('remote', '192.0.2.123'), ('local', '198.51.100.123'))
            ],
            'rules': [{'domain_suffix': list(names), 'server': 'local'}],
            'final': 'local', 'strategy': 'ipv4_only',
        }
        source['route']['default_domain_resolver'] = 'local'
        for mode in ('mixed', 'tun', 'claude'):
            with self.subTest(mode=mode):
                run = self.root / 'run.json'
                with patch.object(lib, '_load_synced_config', return_value=copy.deepcopy(source)), \
                     patch.object(lib.sys, 'platform', 'linux'):
                    lib.cmd_build_run_config(str(self.base), str(run), str(self.root), mode, '')
                runtime = json.loads(run.read_text())
                runtime['inbounds'] = [i for i in runtime['inbounds'] if i['type'] != 'tun']
                with self.running_config(runtime) as ports:
                    for host in names:
                        question = b''.join(bytes([len(label)]) + label.encode()
                                            for label in host.split('.')) + b'\0' + struct.pack('!HH', 1, 1)
                        packet = struct.pack('!HHHHHH', 1234, 0x100, 1, 0, 0, 0) + question
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                            client.settimeout(2)
                            client.sendto(packet, ('127.0.0.1', ports['direct']))
                            response = client.recv(4096)
                        self.assertEqual(response[:2], packet[:2])
                        self.assertEqual(struct.unpack('!H', response[2:4])[0] & 15, 0)
                        expected = '198.51.100.123' if host == 'example.org' else '192.0.2.123'
                        self.assertIn(socket.inet_aton(expected), response[12 + len(question):], host)

    def test_ios_export_includes_google_policy_and_remote_ruleset(self):
        (self.root / 'ruleset').mkdir()
        shutil.copy2(REPO / 'ruleset/geosite-google.srs', self.root / 'ruleset/geosite-google.srs')
        source = copy.deepcopy(self.original)
        source['dns']['servers'].append({'tag': 'remote', 'type': 'tcp', 'server': '8.8.8.8', 'detour': 'proxy'})
        exported = self.root / 'export.json'
        with patch.object(lib, '_load_synced_config', return_value=source):
            lib.cmd_export_ios(str(self.base), str(exported), str(self.root), '')
        result = json.loads(exported.read_text())
        google = next(rs for rs in result['route']['rule_set'] if rs['tag'] == 'geosite-google')
        self.assertEqual(google['type'], 'remote')
        self.assertEqual(google['url'], lib.GEOSITE_BASE + '/geosite-google.srs')
        rules = result['route']['rules']
        self.assertLess(rules.index({'rule_set': ['geosite-google'], 'outbound': 'proxy'}),
                        next(i for i, r in enumerate(rules) if r.get('outbound') == 'direct'))
        self.assertIn({'rule_set': ['geosite-google'], 'server': 'remote'}, result['dns']['rules'])

    @contextlib.contextmanager
    def running_config(self, runtime):
        run = self.root / 'isolated-run.json'
        reservations = []
        ports = {}
        try:
            for inbound in runtime['inbounds']:
                listener = socket.socket()
                reservations.append(listener)
                listener.bind(('127.0.0.1', 0))
                inbound['listen_port'] = listener.getsockname()[1]
                ports[inbound['type']] = inbound['listen_port']
            run.write_text(json.dumps(runtime))
        finally:
            for listener in reservations:
                listener.close()
        process = subprocess.Popen(
            ['sing-box', 'run', '-c', str(run), '-D', str(self.root)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 5
            while True:
                if process.poll() is not None:
                    self.fail(process.communicate(timeout=1)[0].decode(errors='replace'))
                try:
                    with socket.create_connection(('127.0.0.1', ports['mixed']), timeout=.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        self.fail('Isolated listener did not start')
                    time.sleep(.05)
            yield ports
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            process.stdout.close()

    def shell_fixture(self):
        for name in ('sb', 'lib.py', 'cdn.py', 'template_sync.py', 'corp_network.py'):
            shutil.copy2(REPO / name, self.root / name)
        commands = self.root / 'bin'
        commands.mkdir()
        scripts = {
            'uname': 'echo Linux',
            'ip': 'echo "default via 192.0.2.1 dev en0"',
            'ps': 'if [ "$1" = "-ww" ]; then exec /bin/ps "$@"; fi; echo ps >> "$GUARD_MARKER"; exit 1',
            'pgrep': 'echo pgrep >> "$GUARD_MARKER"; exit 1',
            'networksetup': 'echo networksetup >> "$GUARD_MARKER"; exit 1',
        }
        for name, script in scripts.items():
            command = commands / name
            command.write_text('#!/bin/sh\n' + script + '\n')
            command.chmod(0o755)
        env = dict(os.environ, PATH=str(commands) + os.pathsep + os.environ['PATH'],
                   GUARD_MARKER=str(self.root / 'guard'))
        return commands, env

    def test_shell_preflight_failure_never_reaches_stop_or_system_proxy(self):
        _, env = self.shell_fixture()
        (self.root / '.sing-box.pid').write_text('999999')
        (self.root / '.current-mode').write_text('mixed')
        run = self.root / '.config-run.json'
        run.write_text('existing runtime')
        for failure in ('env', 'runtime'):
            with self.subTest(failure=failure):
                config = copy.deepcopy(self.original)
                if failure == 'runtime':
                    config['log']['level'] = 'invalid-level'
                self.base.write_text(json.dumps(config))
                (self.root / '.env').write_text(
                    'VPS_IP=invalid\n' if failure == 'env' else f'VPS_IP={OLD_IP}\n')
                result = subprocess.run(
                    ['bash', str(self.root / 'sb'), 'mixed'], cwd=self.root,
                    env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Error:', result.stderr)
                self.assertFalse((self.root / 'guard').exists(), result.stdout + result.stderr)
                self.assertEqual(run.read_text(), 'existing runtime')
                self.assertEqual((self.root / '.sing-box.pid').read_text(), '999999')

    def test_sync_template_cli_adopts_then_merges_without_restarting(self):
        _, env = self.shell_fixture()
        (self.root / '.env').write_text(f'VPS_IP={NEW_IP}\nSS_CLIENT_PASSWORD=test-only\n')
        template = self.root / 'config.template.json'
        source = json.dumps(self.original).replace(OLD_IP, '${VPS_IP}')
        template.write_text(source)
        command = ['bash', str(self.root / 'sb'), 'sync-template', str(template)]
        result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.base.read_text()), self.original)
        updated = json.loads(source)
        updated['log']['level'] = 'info'
        template.write_text(json.dumps(updated))
        result = subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.base.read_text())['log']['level'], 'info')
        self.assertFalse((self.root / 'guard').exists(), result.stdout + result.stderr)
        self.assertFalse((self.root / '.config-run.json').exists())

    def test_import_preserves_profile_ip_inheritance(self):
        commands, env = self.shell_fixture()
        ssh = commands / 'ssh'
        ssh.write_text('#!/bin/sh\ncat >/dev/null\nprintf "VLESS_UUID=test-only\\nCDN_DOMAIN=example.com\\n"\n')
        ssh.chmod(0o755)
        profile = self.root / '.env.dmit'
        profile.write_text('CDN_IP=203.0.113.77\n')
        result = subprocess.run(
            ['bash', str(self.root / 'sb'), 'import', 'dmit', '--ssh', 'dmit'],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('\nVPS_IP=', '\n' + profile.read_text())
        self.assertEqual(lib._read_env(str(profile))['VPS_IP'], NEW_IP)

    def test_import_without_default_env_saves_ssh_ip(self):
        commands, env = self.shell_fixture()
        (self.root / '.env').unlink()
        profile = self.root / '.env.dmit'
        profile.write_text('CDN_IP=203.0.113.77\n')
        ssh = commands / 'ssh'
        ssh.write_text(
            '#!/bin/sh\nif [ "$1" = "-G" ]; then\n'
            'echo "hostname 203.0.113.50"\nelse\ncat >/dev/null\n'
            'printf "VLESS_UUID=test-only\\nCDN_DOMAIN=example.com\\n"\nfi\n')
        ssh.chmod(0o755)
        result = subprocess.run(
            ['bash', str(self.root / 'sb'), 'import', 'dmit', '--ssh', 'dmit'],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('VPS_IP=203.0.113.50', profile.read_text())


if __name__ == '__main__':
    unittest.main()
