"""Explicit live tests using isolated configs/ports; never change system proxy/DNS.

Run: python3 tests/integration_cdn.py
TUN fixture additionally requires root. Its auto_route=false keeps host routes intact.
"""
import copy
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import cdn


class LiveVerification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = cdn.read_json(ROOT / 'config.json')
        cls.binary = shutil.which('sing-box')
        cls.iface = cdn.physical_interface()
        cls.settings = cdn.Settings(request_timeout=5)
        cls.current = cdn.cdn_node(cls.source)['server']
        # Candidate order comes from the previous local TCP cache, not a hard-coded claim of health.
        candidates = []
        for line in (ROOT / 'cdn-ips.txt').read_text().splitlines():
            ip = line.split()[0]
            if ip != cls.current:
                candidates.append(ip)
        tester = cdn.Tester(ROOT, cls.source, cls.binary, cls.iface, cls.settings)
        cls.alt = None
        try:
            for ip in candidates[:4]:
                result = tester.test(ip)
                cdn.print_result(result)
                if result['status'] == 'ok':
                    cls.alt = ip
                    break
        finally:
            tester.stop()
        if not cls.alt:
            raise RuntimeError('没有可用的第二个 CDN 地址，不能声称切换集成测试完成')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sb-cdn-live-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.base = self.root / 'config.json'
        self.run = self.root / '.config-run.json'
        self.main = None
        self.log = (self.root / 'main.log').open('wb')
        self.addCleanup(self.log.close)

    def tearDown(self):
        pid = cdn.find_main(self.root)
        if pid:
            os.kill(pid, signal.SIGTERM)
            end = time.monotonic() + 5
            while cdn.is_main(pid, self.run) and time.monotonic() < end:
                time.sleep(.05)
        if self.main:
            self.main.wait(timeout=5)

    def start(self, mode='mixed'):
        handles, http_port, dns_port = cdn.reserve_ports()
        cfg = copy.deepcopy(self.source)
        cfg['log'] = {'level': 'warn'}
        cfg['inbounds'] = [
            {'type': 'mixed', 'tag': 'mixed-in', 'listen': '127.0.0.1', 'listen_port': http_port},
            {'type': 'direct', 'tag': 'dns-in', 'listen': '127.0.0.1', 'listen_port': dns_port},
        ]
        if mode == 'tun':
            cfg['inbounds'].append({'type': 'tun', 'tag': 'tun-in', 'address': ['198.18.253.1/30'],
                                    'auto_route': False, 'stack': 'gvisor', 'mtu': 1400})
        cfg['route'] = {'default_interface': self.iface, 'default_domain_resolver': 'remote',
                        'rules': [{'inbound': ['dns-in'], 'action': 'hijack-dns'}], 'final': 'proxy-cdn'}
        cfg['dns']['rules'] = []
        cfg.pop('experimental', None)
        cdn.write_json(self.base, cfg)
        cdn.write_json(self.run, cfg)
        (self.root / '.current-mode').write_text(mode)
        (self.root / '.last-config').write_text(str(self.base))
        cdn.check_config(self.binary, self.run, ROOT)
        for h in handles:
            h.close()
        self.main = subprocess.Popen([self.binary, 'run', '-c', str(self.run), '-D', str(ROOT)],
                                     env=cdn.clean_env(), stdin=subprocess.DEVNULL,
                                     stdout=self.log, stderr=self.log)
        (self.root / '.sing-box.pid').write_text(str(self.main.pid))
        tester = cdn.Tester(self.root, cfg, self.binary, self.iface, self.settings)
        tester.wait_ready(self.main, http_port)
        self.switch = cdn.Switcher(self.root, self.base, self.binary, self.iface, self.settings)

    def validate_alt(self):
        tester = cdn.Tester(self.root, cdn.read_json(self.base), self.binary, self.iface, self.settings)
        try:
            result = tester.test(self.alt)
        finally:
            tester.stop()
        self.assertEqual(result['status'], 'ok', result)
        return result

    def exercise_switch(self, mode):
        self.start(mode)
        result = self.validate_alt()
        self.switch.apply(self.alt, cdn.snapshot(self.root, self.base), result)
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.run))['server'], self.alt)
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.base))['server'], self.alt)
        self.assertFalse(self.switch.journal.exists())
        self.assertFalse(any(i['tag'].startswith('cdn-check-') for i in cdn.read_json(self.run)['inbounds']))
        self.assertEqual((self.root / '.current-mode').read_text(), mode)
        self.assertTrue(cdn.is_main(self.main.pid, self.run))
        # Inject failure only after a real reload and successful new-node transfer.
        original_verify = self.switch._verify_live
        calls = []
        def fail_after_real_verification(pid, config):
            calls.append(config)
            original_verify(pid, config)
            if len(calls) == 1:
                raise cdn.Incomplete('injected post-reload failure')
        current_result = dict(result, ip=self.current)
        with patch.object(self.switch, '_verify_live', side_effect=fail_after_real_verification):
            with self.assertRaisesRegex(cdn.Incomplete, '已恢复原配置'):
                self.switch.apply(self.current, cdn.snapshot(self.root, self.base), current_result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.base))['server'], self.alt)
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.run))['server'], self.alt)
        self.assertFalse(self.switch.journal.exists())

    def test_mixed_switch_and_rollback(self):
        self.exercise_switch('mixed')

    @unittest.skipUnless(os.geteuid() == 0, 'root is required for an isolated TUN interface')
    def test_tun_config_switch_and_rollback(self):
        self.exercise_switch('tun')

    def test_bad_credentials_rejected_after_successful_websocket(self):
        cfg = copy.deepcopy(self.source)
        cdn.cdn_node(cfg)['uuid'] = '00000000-0000-4000-8000-000000000000'
        tester = cdn.Tester(self.root, cfg, self.binary, self.iface, cdn.Settings(request_timeout=3))
        try:
            result = tester.test(self.current)
        finally:
            tester.stop()
        self.assertEqual(result['stages']['ws'], 'ok')
        self.assertEqual(result['status'], 'fail')
        self.assertEqual(result['successes'], 0)
        self.assertEqual(tester.children, set())

    def test_interrupt_cleans_actual_probe_process_and_files(self):
        cfg = copy.deepcopy(self.source)
        cdn.cdn_node(cfg)['uuid'] = '00000000-0000-4000-8000-000000000000'
        cdn.write_json(self.base, cfg)
        cdn.write_json(self.root / 'cdn-settings.json', {'request_timeout': 3})
        before = self.base.read_bytes()
        process = subprocess.Popen([sys.executable, str(ROOT / 'cdn.py'), '--root', str(self.root),
                                    '--interface', self.iface, '--binary', self.binary, 'test'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=cdn.clean_env())
        captured = None
        try:
            end = time.monotonic() + 6
            while time.monotonic() < end:
                children = subprocess.run(['pgrep', '-P', str(process.pid), '-x', 'sing-box'],
                                          capture_output=True, text=True)
                for child in children.stdout.split():
                    info = cdn.process_info(int(child))
                    if info and len(info['argv']) > 3 and info['argv'][1] == 'run':
                        captured = (int(child), Path(info['argv'][3]))
                        break
                if captured:
                    break
                time.sleep(.05)
            self.assertIsNotNone(captured, 'actual probe child did not start')
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 130, (stdout, stderr))
            self.assertFalse(cdn.pid_exists(captured[0]))
            self.assertFalse(captured[1].exists())
            self.assertEqual(self.base.read_bytes(), before)
            self.assertFalse((self.root / '.sing-box.pid').exists())
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_reload_process_exit_is_restarted_and_rolled_back(self):
        self.start()
        result = self.validate_alt()
        reload_main = self.switch._reload
        calls = []
        def die_once(pid):
            calls.append(pid)
            if len(calls) == 1:
                os.kill(pid, signal.SIGTERM)
                self.main.wait(timeout=5)
            else:
                reload_main(pid)
        with patch.object(self.switch, '_reload', side_effect=die_once):
            with self.assertRaisesRegex(cdn.Incomplete, '已恢复原配置'):
                self.switch.apply(self.alt, cdn.snapshot(self.root, self.base), result)
        recovered = cdn.find_main(self.root)
        self.assertIsNotNone(recovered)
        self.assertNotEqual(recovered, self.main.pid)
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.run))['server'], self.current)
        self.assertEqual(cdn.cdn_node(cdn.read_json(self.base))['server'], self.current)
        self.assertFalse(self.switch.journal.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
