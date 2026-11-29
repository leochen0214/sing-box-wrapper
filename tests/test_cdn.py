import base64
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cdn


def config(ip='192.0.2.1'):
    return {'log': {'level': 'warn'}, 'inbounds': [
        {'type': 'mixed', 'tag': 'mixed-in', 'listen': '127.0.0.1', 'listen_port': 18087}],
        'outbounds': [
            {'type': 'selector', 'tag': 'proxy', 'outbounds': ['proxy-cdn'], 'default': 'proxy-cdn'},
            {'type': 'vless', 'tag': 'proxy-cdn', 'server': ip, 'server_port': 443,
             'uuid': 'private-credential', 'tls': {'enabled': True, 'server_name': 'edge.example'},
             'transport': {'type': 'ws', 'path': '/custom', 'headers': {'Host': 'edge.example'}}}],
        'dns': {'servers': [{'tag': 'remote', 'type': 'tls', 'server': '8.8.8.8', 'detour': 'proxy',
                             'tls': {'enabled': True, 'server_name': 'dns.google'}}], 'final': 'remote'},
        'route': {'rules': [], 'final': 'proxy'}}


def good(ip='192.0.2.2', ms=100):
    return {'ip': ip, 'status': 'ok', 'time': cdn.stamp(), 'successes': 3,
            'rounds': [{'ok': True, 'ms': ms}] * 3, 'median_ms': ms}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.base = self.root / 'config.json'
        self.run = self.root / '.config-run.json'
        cdn.write_json(self.base, config())
        cdn.write_json(self.run, config())
        (self.root / '.last-config').write_text(str(self.base))
        (self.root / '.current-mode').write_text('mixed\n')
        (self.root / '.sing-box.pid').write_text('123\n')
        self.settings = cdn.Settings()

    def switcher(self):
        return cdn.Switcher(self.root, self.base, 'sing-box', 'en0', self.settings)


class Decisions(Fixture):
    def test_plaintext_dns_rejected_before_scan_without_overwriting_results(self):
        source = config()
        source['dns']['servers'][0]['type'] = 'tcp'
        cdn.write_json(self.base, source)
        cached = self.root / 'cdn-ips.txt'
        cached.write_text('192.0.2.99 100\n')
        history = self.root / '.cdn-results.json'
        history.write_text('{"previous": true}\n')
        with patch('cdn.physical_interface', return_value='en0'), \
             patch('cdn.discover') as discover, patch('cdn.Tester') as tester:
            with self.assertRaisesRegex(cdn.Incomplete, "dns.final='remote'.*type='tcp'"):
                cdn.main(['--root', str(self.root), '--binary', 'sing-box', 'ip'])
        discover.assert_not_called()
        tester.assert_not_called()
        self.assertEqual(cached.read_text(), '192.0.2.99 100\n')
        self.assertEqual(history.read_text(), '{"previous": true}\n')
        self.assertEqual(cdn.read_json(self.base), source)

    def test_missing_or_local_dns_rejected_during_preflight(self):
        source = config()
        source['dns']['final'] = 'missing'
        with self.assertRaisesRegex(cdn.Incomplete, '没有对应上游'):
            cdn.probe_dns_servers(source)
        source = config()
        source['dns']['servers'].append({'type': 'local', 'tag': 'system'})
        with self.assertRaisesRegex(cdn.Incomplete, '本地解析器'):
            cdn.probe_dns_servers(source)

    def test_scan_keeps_healthy_current_even_above_300ms(self):
        with patch('cdn.physical_interface', return_value='en0'), patch('cdn.find_main', return_value=None), \
             patch('cdn.discover', return_value=['192.0.2.1', '192.0.2.2']), patch('cdn.Tester') as tester, \
             patch.object(cdn.Switcher, 'apply') as apply:
            tester.return_value.test.side_effect = lambda ip: good(ip, 1000 if ip.endswith('.1') else 100)
            self.assertEqual(cdn.main(['--root', str(self.root), '--binary', 'sing-box', 'ip', '--apply']), 0)
            apply.assert_not_called()
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.base))['server'], '192.0.2.1')

    def test_unverified_remainder_cannot_become_fallback_when_all_tests_fail(self):
        cdn.write_json(self.root / 'cdn-settings.json', {'limit': 1})
        with patch('cdn.physical_interface', return_value='en0'), patch('cdn.find_main', return_value=None), \
             patch('cdn.discover', return_value=['192.0.2.1', '192.0.2.2', '192.0.2.3']), \
             patch('cdn.Tester') as tester, patch.object(cdn.Switcher, 'apply') as apply:
            tester.return_value.test.side_effect = lambda ip: {'ip': ip, 'status': 'fail', 'rounds': []}
            self.assertEqual(cdn.main(['--root', str(self.root), '--binary', 'sing-box', 'ip', '--apply']), 1)
            apply.assert_not_called()
            self.assertEqual(tester.return_value.test.call_count, 2)
        saved = cdn.read_json(self.root / '.cdn-results.json')['results']
        self.assertEqual(next(r for r in saved if r['ip'] == '192.0.2.3')['status'], 'untested')
        self.assertEqual((self.root / 'cdn-ips.txt').read_text(), '')

    def test_historical_list_does_not_skip_fresh_validation(self):
        (self.root / 'cdn-ips.txt').write_text('192.0.2.2 1\n')
        before = self.base.read_bytes()
        with patch('cdn.physical_interface', return_value='en0'), patch('cdn.find_main', return_value=None), \
             patch('cdn.Tester') as tester:
            tester.return_value.test.return_value = {'ip': '192.0.2.2', 'status': 'fail', 'rounds': []}
            with self.assertRaises(cdn.Incomplete):
                cdn.main(['--root', str(self.root), '--binary', 'sing-box', 'set', '1'])
            tester.return_value.test.assert_called_once_with('192.0.2.2')
        self.assertEqual(self.base.read_bytes(), before)

    def test_tun_scan_binds_physical_interface_instead_of_using_cfst(self):
        source = config()
        source['inbounds'].append({'type': 'tun'})
        cdn.write_json(self.run, source)
        (self.root / 'ip.txt').write_text('192.0.2.0/24\n')
        (self.root / 'cfst').write_text('fake')
        (self.root / 'cfst').chmod(0o700)
        with patch('cdn.connect_node', return_value=contextlib.nullcontext()) as connect, \
             patch('cdn.subprocess.run') as run:
            result = cdn.discover(self.root, cdn.cdn_node(source), 'en0')
        run.assert_not_called()
        self.assertGreater(len(result), 1)
        self.assertTrue(all(call.args[2] == 'en0' for call in connect.call_args_list))

    def test_last_round_and_success_count_required(self):
        self.assertTrue(cdn.passed([{'ok': True}, {'ok': False}, {'ok': True}]))
        self.assertFalse(cdn.passed([{'ok': True}, {'ok': True}, {'ok': False}]))
        self.assertFalse(cdn.passed([{'ok': False}, {'ok': False}, {'ok': True}]))
        self.assertFalse(cdn.passed([{'ok': True}]))

    def test_rank_excludes_unverified_and_failed(self):
        rows = [good(ms=150), good('192.0.2.3', 200),
                {'status': 'untested', 'ip': '192.0.2.4'}, {'status': 'fail', 'ip': '192.0.2.5'}]
        rows[0]['successes'] = 2
        self.assertEqual([r['ip'] for r in cdn.rank(rows)], ['192.0.2.3', '192.0.2.2'])

    def test_failed_scan_cannot_leave_old_list_as_usable(self):
        (self.root / 'cdn-ips.txt').write_text('192.0.2.99 1\n')
        cdn.save_results(self.root, self.base, cdn.digest(self.base),
                         [{'ip': '192.0.2.2', 'status': 'fail', 'rounds': []}], scan=True)
        self.assertEqual((self.root / 'cdn-ips.txt').read_text(), '')
        self.assertEqual(cdn.read_json(self.root / '.cdn-results.json')['results'][0]['status'], 'fail')

    def test_one_https_target_and_dns_are_required(self):
        with patch('cdn.dns_query', return_value={'ok': True}), \
             patch('cdn.https_query', side_effect=[{'ok': False}, {'ok': True, 'ms': 100}]):
            self.assertTrue(cdn.check_round(1, 2, self.settings)['ok'])
        with patch('cdn.dns_query', side_effect=TimeoutError), \
             patch('cdn.https_query', return_value={'ok': True, 'ms': 100}):
            self.assertFalse(cdn.check_round(1, 2, self.settings)['ok'])
        with patch('cdn.dns_query', return_value={'ok': True}), \
             patch('cdn.https_query', return_value={'ok': False}):
            self.assertFalse(cdn.check_round(1, 2, self.settings)['ok'])

    def test_https_403_redirect_challenge_and_curl_failure_rejected(self):
        target = {'url': 'https://example.com/', 'status': 200, 'contains': '\nip='}
        for code, body, exit_code, expected in [(403, 'ip=1.2.3.4', 0, False),
                                               (302, 'ip=1.2.3.4', 0, False),
                                               (200, '<html>challenge</html>', 0, False),
                                               (200, 'ip=1.2.3.4', 28, False),
                                               (200, 'ip=1.2.3.4', 0, True)]:
            with self.subTest(code=code, body=body, exit=exit_code):
                response = subprocess.CompletedProcess([], exit_code, f'{body}\n{code} 0.1'.encode(), b'')
                with patch('cdn.subprocess.run', return_value=response) as run:
                    self.assertEqual(cdn.https_query(12345, target, self.settings)['ok'], expected)
                    command = run.call_args.args[0]
                    self.assertEqual(command[:2], ['curl', '-q'])
                    self.assertIn('socks5h://127.0.0.1:12345', command)
                    self.assertEqual(command[command.index('--noproxy') + 1], '')
                    self.assertNotIn('-k', command)
                    self.assertNotIn('-L', command)

    def test_probe_has_only_candidate_and_encrypted_dns(self):
        source = config()
        result = cdn.make_probe_config(source, '192.0.2.2', 'en0', 10001, 10002)
        self.assertEqual(len(result['outbounds']), 1)
        self.assertEqual(result['outbounds'][0]['server'], '192.0.2.2')
        self.assertEqual(result['outbounds'][0]['uuid'], 'private-credential')
        self.assertEqual(result['outbounds'][0]['transport']['path'], '/custom')
        self.assertEqual(result['dns']['servers'][0]['detour'], 'proxy-cdn')
        self.assertTrue(result['dns']['disable_cache'])
        self.assertEqual(result['route']['default_interface'], 'en0')
        self.assertNotIn('experimental', result)
        self.assertFalse(any(i['type'] == 'tun' for i in result['inbounds']))
        self.assertEqual(source, config())

    def test_insecure_tls_and_plaintext_dns_are_not_silently_accepted(self):
        source = config()
        source['outbounds'][1]['tls']['insecure'] = True
        with self.assertRaises(cdn.Incomplete):
            cdn.cdn_node(source)
        source = config()
        source['dns']['servers'][0]['type'] = 'udp'
        with self.assertRaises(cdn.Incomplete):
            cdn.make_probe_config(source, '192.0.2.2', 'en0', 1, 2)

    def test_live_checks_force_cdn_without_changing_selector(self):
        source = config()
        source['outbounds'][0]['default'] = 'other-protocol'
        result = cdn.add_live_checks(source, 10001, 10002)
        self.assertEqual(result['route']['rules'][1]['outbound'], 'proxy-cdn')
        self.assertEqual(result['dns']['rules'][0]['server'], 'cdn-check-remote')
        self.assertEqual(result['outbounds'][0]['default'], 'other-protocol')
        self.assertNotIn('cdn-check-http', [i['tag'] for i in source['inbounds']])


class HandshakeTests(Fixture):
    def test_cancelled_probe_cleans_owned_child_and_private_files(self):
        tester = cdn.Tester(self.root, config(), 'sing-box', 'en0', self.settings)
        child = Mock()
        child.poll.return_value = None
        with patch('cdn.handshake', return_value={'tcp': 'ok', 'tls': 'ok', 'ws': 'ok'}), \
             patch('cdn.check_config'), patch('cdn.subprocess.Popen', return_value=child) as start, \
             patch.object(tester, 'wait_ready', side_effect=cdn.Incomplete('cancelled')):
            result = tester.test('192.0.2.2')
        self.assertEqual(result['status'], 'incomplete')
        child.terminate.assert_called_once()
        self.assertEqual(tester.children, set())
        path = Path(start.call_args.args[0][3])
        self.assertFalse(path.exists())

    def response(self, status=101, accept=True):
        key = base64.b64encode(b'x' * 16).decode()
        expected = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        raw = Mock()
        conn = Mock()
        conn.__enter__ = Mock(return_value=conn)
        conn.__exit__ = Mock(return_value=False)
        conn.recv.return_value = (f'HTTP/1.1 {status} Test\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                                  f'Sec-WebSocket-Accept: {expected if accept else "wrong"}\r\n\r\n').encode()
        ctx = Mock()
        ctx.wrap_socket.return_value = conn
        with patch('cdn.connect_node', return_value=raw), patch('cdn.ssl.create_default_context', return_value=ctx), \
             patch('cdn.secrets.token_bytes', return_value=b'x' * 16), \
             patch('cdn.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'test-root', '')):
            result = cdn.handshake(cdn.cdn_node(config()), '192.0.2.1', 'en0', self.settings)
        self.assertIn(b'GET /custom HTTP/1.1', conn.sendall.call_args.args[0])
        return result

    def test_403_or_forged_upgrade_is_failure(self):
        self.assertEqual(self.response(403)['ws'], 'fail')
        self.assertEqual(self.response(101, False)['ws'], 'fail')
        self.assertEqual(self.response()['ws'], 'ok')

    def test_tcp_timeout_never_starts_instance(self):
        tester = cdn.Tester(self.root, config(), 'sing-box', 'en0', self.settings)
        with patch('cdn.connect_node', side_effect=TimeoutError('timed out')), patch('cdn.subprocess.Popen') as start:
            self.assertEqual(tester.test('192.0.2.1')['status'], 'fail')
            start.assert_not_called()


class TransactionTests(Fixture):
    def expected(self, pid=None):
        with patch('cdn.find_main', return_value=pid), patch('cdn.process_info', return_value={'start': 'start'}):
            return cdn.snapshot(self.root, self.base)

    @contextlib.contextmanager
    def operation(self, pid=None):
        with patch('cdn.find_main', return_value=pid), \
             patch('cdn.process_info', return_value={'start': 'start', 'uid': os.geteuid()}), \
             patch('cdn.check_config'):
            yield

    def test_failed_candidate_cannot_write_any_config(self):
        before = self.base.read_bytes()
        with self.assertRaises(cdn.Incomplete):
            self.switcher().apply('192.0.2.2', self.expected(), {'ip': '192.0.2.2', 'status': 'fail'})
        self.assertEqual(self.base.read_bytes(), before)

    def test_changed_configuration_is_not_overwritten(self):
        expected = self.expected()
        original = config('192.0.2.99')
        cdn.write_json(self.base, original)
        with self.operation(), self.assertRaises(cdn.Changed):
            self.switcher().apply('192.0.2.2', expected, good())
        self.assertEqual(cdn.read_json(self.base), original)

    def test_stopped_service_only_saves_base(self):
        expected = self.expected()
        before = self.run.read_bytes()
        switch = self.switcher()
        with self.operation(), patch.object(switch, '_reload') as reload:
            switch.apply('192.0.2.2', expected, good())
            reload.assert_not_called()
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.base))['server'], '192.0.2.2')
        self.assertEqual(self.run.read_bytes(), before)
        self.assertFalse(switch.journal.exists())

    def test_wrong_active_config_cannot_be_reloaded(self):
        expected = self.expected(123)
        (self.root / '.last-config').write_text(str(self.root / 'other.json'))
        expected = self.expected(123)
        with self.operation(123), self.assertRaises(cdn.Incomplete):
            self.switcher().apply('192.0.2.2', expected, good())
        self.assertEqual(cdn.read_json(self.base), config())

    def test_config_check_failure_does_not_touch_live_files(self):
        expected = self.expected(123)
        with self.operation(123), patch('cdn.check_config', side_effect=cdn.Incomplete('invalid')):
            with self.assertRaises(cdn.Incomplete):
                self.switcher().apply('192.0.2.2', expected, good())
        self.assertEqual(cdn.read_json(self.base), config())
        self.assertFalse((self.root / '.cdn-switch.json').exists())

    def test_live_failure_rolls_back_and_verifies_original(self):
        expected = self.expected(123)
        switch = self.switcher()
        with self.operation(123), patch.object(switch, '_verify_live', side_effect=[cdn.Incomplete('failed'), None]) as verify:
            with self.assertRaisesRegex(cdn.Incomplete, '已恢复原配置'):
                switch.apply('192.0.2.2', expected, good())
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(cdn.read_json(self.base), config())
        self.assertEqual(cdn.read_json(self.run), config())
        self.assertEqual((self.root / '.sing-box.pid').read_text().strip(), '123')
        self.assertFalse(switch.journal.exists())

    def test_recovery_failure_keeps_journal_and_dns_snapshot(self):
        dns = self.root / '.system-dns-before-sb.json'
        dns.write_text('{"Wi-Fi": ["192.0.2.53"]}')
        expected = self.expected(123)
        switch = self.switcher()
        with self.operation(123), patch.object(switch, '_verify_live', side_effect=cdn.Incomplete('failed')):
            with self.assertRaisesRegex(cdn.Incomplete, '自动恢复未完成'):
                switch.apply('192.0.2.2', expected, good())
        self.assertEqual(cdn.read_json(switch.journal)['phase'], 'recovery-needed')
        self.assertTrue(dns.exists())
        self.assertEqual((self.root / '.sing-box.pid').read_text().strip(), 'switching:123')
        with self.operation(123), patch.object(switch, '_verify_live'):
            switch.recover()
        self.assertFalse(switch.journal.exists())

    def test_process_exit_invokes_recovery_supervisor(self):
        expected = self.expected(123)
        switch = self.switcher()
        with self.operation(123), patch.object(switch, '_verify_live', side_effect=[cdn.Incomplete('exited'), None]), \
             patch('cdn.find_main', side_effect=[123, 123, None]), \
             patch.object(switch, '_recover_process', return_value=456) as restart:
            with self.assertRaisesRegex(cdn.Incomplete, '已恢复原配置'):
                switch.apply('192.0.2.2', expected, good())
        restart.assert_called_once()
        self.assertEqual((self.root / '.sing-box.pid').read_text().strip(), '456')

    def test_interrupt_also_rolls_back(self):
        expected = self.expected(123)
        switch = self.switcher()
        with self.operation(123), patch.object(switch, '_verify_live', side_effect=[KeyboardInterrupt(), None]):
            with self.assertRaisesRegex(cdn.Incomplete, '已恢复原配置'):
                switch.apply('192.0.2.2', expected, good())
        self.assertFalse(switch.journal.exists())
        self.assertEqual(cdn.read_json(self.base), config())

    def test_external_runtime_edits_are_not_overwritten(self):
        expected = self.expected(123)
        switch = self.switcher()
        edited = config('192.0.2.88')
        def fail(pid, cfg):
            cdn.write_json(self.run, edited)
            raise cdn.Incomplete('failed')
        with self.operation(123), patch.object(switch, '_verify_live', side_effect=fail):
            with self.assertRaisesRegex(cdn.Incomplete, '自动恢复未完成'):
                switch.apply('192.0.2.2', expected, good())
        self.assertEqual(cdn.read_json(self.run), edited)
        self.assertTrue(switch.journal.exists())

    def test_explicit_stop_archives_pending_recovery_without_restart(self):
        expected = self.expected(123)
        switch = self.switcher()
        with self.operation(123), patch.object(switch, '_verify_live', side_effect=cdn.Incomplete('failed')):
            with self.assertRaises(cdn.Incomplete):
                switch.apply('192.0.2.2', expected, good())
        cdn.internal(['cancel-switch', str(self.root)])
        self.assertFalse(switch.journal.exists())
        self.assertEqual(cdn.read_json(self.base), config())


class IdentityAndLock(Fixture):
    def test_probe_process_cannot_be_main(self):
        with patch('cdn.process_info', return_value={'argv': ['sing-box', 'run', '-c', '/tmp/probe.json']}):
            self.assertFalse(cdn.is_main(123, self.run))
        with patch('cdn.process_info', return_value={'argv': ['sudo', 'sing-box', 'run', '-c', str(self.run)]}):
            self.assertFalse(cdn.is_main(123, self.run))
        with patch('cdn.process_info', return_value={'argv': ['/usr/bin/sing-box', 'run', '-c', str(self.run)]}):
            self.assertTrue(cdn.is_main(123, self.run))
        spaced = self.root / 'folder with spaces' / '.config-run.json'
        command = f'/usr/bin/sing-box run -c {spaced} -D {self.root}'
        with patch('cdn.process_info', return_value={'argv': command.split(), 'command': command}):
            self.assertTrue(cdn.is_main(123, spaced))

    def test_unknown_live_lock_owner_is_not_treated_as_stale(self):
        with patch('cdn.process_info', return_value={'start': 'start'}):
            cdn.lock_acquire(self.root, 123)
        with patch('cdn.process_info', return_value=None), patch('cdn.pid_exists', return_value=True):
            with self.assertRaises(cdn.Incomplete):
                cdn.lock_acquire(self.root, 456)
        self.assertEqual(cdn.read_json(self.root / '.sb-state.lock/owner.json')['pid'], 123)

    def test_other_live_owner_blocks_commit_and_same_owner_is_reentrant(self):
        with patch('cdn.process_info', return_value={'start': 'start'}):
            cdn.lock_acquire(self.root, 123)
            cdn.lock_acquire(self.root, 123)
            with self.assertRaises(cdn.Incomplete):
                cdn.lock_acquire(self.root, 456)
            cdn.lock_release(self.root, 456)
            self.assertTrue((self.root / '.sb-state.lock').exists())
            cdn.lock_release(self.root, 123)
            self.assertFalse((self.root / '.sb-state.lock').exists())

    def test_stale_lock_can_be_recovered(self):
        with patch('cdn.process_info', return_value={'start': 'old'}):
            cdn.lock_acquire(self.root, 123)
        with patch('cdn.process_info', side_effect=[None, {'start': 'new'}]), patch('cdn.pid_exists', return_value=False):
            cdn.lock_acquire(self.root, 456)
        self.assertEqual(cdn.read_json(self.root / '.sb-state.lock/owner.json')['pid'], 456)

    def test_atomic_write_preserves_private_permissions(self):
        self.base.chmod(0o600)
        cdn.write_json(self.base, config('192.0.2.2'))
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.root.glob('.config.json-*')))


class DnsValidation(unittest.TestCase):
    def dns_server(self, transform):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(('127.0.0.1', 0))
        self.addCleanup(s.close)
        def respond():
            packet, peer = s.recvfrom(4096)
            response = packet[:2] + struct.pack('!HHHHH', 0x8180, 1, 1, 0, 0) + packet[12:]
            response += b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 30, 4) + socket.inet_aton('192.0.2.10')
            s.sendto(transform(response), peer)
        thread = threading.Thread(target=respond, daemon=True)
        thread.start()
        return s.getsockname()[1]

    def test_valid_answer_and_bad_transaction_id(self):
        port = self.dns_server(lambda r: r)
        self.assertTrue(cdn.dns_query(port, 'example.com', 1)['ok'])
        port = self.dns_server(lambda r: bytes([r[0] ^ 1]) + r[1:])
        with self.assertRaises(ValueError):
            cdn.dns_query(port, 'example.com', 1)


if __name__ == '__main__':
    unittest.main()
