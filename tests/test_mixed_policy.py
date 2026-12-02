"""Exercise DNS separation and proxy failure with isolated real sing-box listeners."""
import copy
import json
from pathlib import Path
import queue
import shutil
import socket
import socketserver
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cdn
import lib
from tests import test_env_sync


@unittest.skipUnless(shutil.which('sing-box'), 'sing-box required')
class MixedPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.events = queue.Queue()
        self.dns_events = queue.Queue()
        self.fail_dns = False
        owner = self

        class DNS(socketserver.BaseRequestHandler):
            def handle(self):
                packet, transport = self.request
                labels, index = [], 12
                while packet[index]:
                    size = packet[index]
                    labels.append(packet[index + 1:index + 1 + size].decode())
                    index += size + 1
                name = '.'.join(labels)
                owner.dns_events.put((self.server.label, name))
                failure = owner.fail_dns and self.server.label == 'remote'
                header = struct.pack('!HHHHH', 0x8182 if failure else 0x8180, 1, 0 if failure else 1, 0, 0)
                response = packet[:2] + header + packet[12:]
                if not failure:
                    response += b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 0, 4) + socket.inet_aton('192.0.2.123')
                transport.sendto(response, self.client_address)

        class Upstream(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                data = b''
                while b'\r\n\r\n' not in data and len(data) < 8192:
                    chunk = self.request.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                owner.events.put(self.server.label)
                # A rejected/failed proxy request must never fall back to direct.
                self.request.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')

        self.servers = []
        for handler, label in ((DNS, 'remote'), (DNS, 'local'), (Upstream, 'proxy'), (Upstream, 'direct')):
            server_type = socketserver.ThreadingUDPServer if handler is DNS else socketserver.ThreadingTCPServer
            server = server_type(('127.0.0.1', 0), handler)
            server.daemon_threads = True
            server.label = label
            self.servers.append(server)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.source = {
            'dns': {'servers': [
                {'tag': s.label, 'type': 'udp', 'server': '127.0.0.1', 'server_port': s.server_address[1]}
                for s in self.servers[:2]], 'strategy': 'ipv4_only', 'final': 'remote',
                'rules': [{'rule_set': ['geosite-google'], 'server': 'remote'},
                          {'rule_set': ['domestic'], 'server': 'local'}]},
            'inbounds': [{'type': 'mixed', 'tag': 'mixed-in', 'listen': '127.0.0.1', 'listen_port': 10887}],
            'outbounds': [{'type': 'http', 'tag': s.label, 'server': '127.0.0.1', 'server_port': s.server_address[1]}
                          for s in self.servers[2:]],
            'route': {'final': 'proxy', 'default_domain_resolver': 'remote',
                      'auto_detect_interface': True,
                      'rules': [{'rule_set': ['domestic'], 'outbound': 'direct'}],
                      'rule_set': [
                          {'tag': 'domestic', 'type': 'local', 'format': 'source', 'path': 'domestic.json'},
                          {'tag': 'geosite-google', 'type': 'local', 'format': 'binary', 'path': 'google.srs'}]}}
        (self.root / 'domestic.json').write_text(json.dumps({
            'version': 1, 'rules': [{'domain_suffix': ['domestic.example.com']}]}))
        shutil.copy2(Path(__file__).resolve().parents[1] / 'ruleset/geosite-google.srs', self.root / 'google.srs')
        # Google and explicit proxy rules must win over an overlapping whitelist.
        (self.root / 'direct-domains.txt').write_text('whitelist.example.com\nfonts.gstatic.com\nclaude.ai\n')
        (self.root / 'proxy-domains.txt').write_text('claude.ai\nchatgpt.com\n')

    def generate(self, mode='mixed'):
        destination = self.root / 'run.json'
        with patch('lib._load_synced_config', return_value=copy.deepcopy(self.source)):
            lib.cmd_build_run_config(str(self.root / 'base.json'), str(destination), str(self.root), mode, 'en0')
        return json.loads(destination.read_text())

    def test_real_dns_and_http_requests_obey_domestic_whitelist_and_default_proxy(self):
        config = self.generate()
        self.assertTrue(config['route']['auto_detect_interface'])
        self.assertNotIn('default_interface', config['route'])
        cases = [('unknown.example.net', 'remote', 'proxy'),
                 ('ip.net.coffee', 'remote', 'proxy'),
                 ('claude.ai', 'remote', 'proxy'),
                 ('chatgpt.com', 'remote', 'proxy'),
                 ('fonts.gstatic.com', 'remote', 'proxy'),
                 ('whitelist.example.com', 'local', 'direct'),
                 ('domestic.example.com', 'local', 'direct')]
        with test_env_sync.EnvSyncTests.running_config(self, config) as ports:
            for name, resolver, outbound in cases:
                with self.subTest(name=name):
                    while not self.dns_events.empty():
                        self.dns_events.get_nowait()
                    self.assertTrue(cdn.dns_query(ports['direct'], name, 3)['ok'])
                    observed = []
                    while not self.dns_events.empty():
                        observed.append(self.dns_events.get_nowait())
                    self.assertTrue(observed)
                    self.assertTrue(all(kind == resolver and host == name for kind, host in observed), observed)
                    with socket.create_connection(('127.0.0.1', ports['mixed']), timeout=2) as client:
                        client.settimeout(3)
                        client.sendall((f'GET http://{name}/ HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n').encode())
                        response = client.recv(4096)
                    self.assertIn(b'502', response)
                    self.assertEqual(self.events.get(timeout=2), outbound)
                    self.assertTrue(self.events.empty(), 'Proxy failure must not trigger another outbound')

    def test_remote_dns_failure_does_not_fall_back_to_local_dns(self):
        self.fail_dns = True
        with test_env_sync.EnvSyncTests.running_config(self, self.generate()) as ports:
            with self.assertRaises(ValueError):
                cdn.dns_query(ports['direct'], 'unknown.example.net', 3)
        observed = []
        while not self.dns_events.empty():
            observed.append(self.dns_events.get_nowait())
        self.assertTrue(observed)
        self.assertTrue(all(kind == 'remote' for kind, _ in observed), observed)

    def test_unreachable_proxy_does_not_fall_back_to_direct(self):
        config = self.generate()
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            unavailable = reservation.getsockname()[1]
        config['outbounds'][0]['server_port'] = unavailable
        with test_env_sync.EnvSyncTests.running_config(self, config) as ports:
            with socket.create_connection(('127.0.0.1', ports['mixed']), timeout=2) as client:
                client.settimeout(3)
                client.sendall(b'GET http://claude.ai/ HTTP/1.1\r\nHost: claude.ai\r\nConnection: close\r\n\r\n')
                response = client.recv(4096)
        self.assertTrue(not response or b'502' in response, response)
        self.assertTrue(self.events.empty(), 'Unreachable proxy must not try the direct upstream')

    def test_removed_claude_mode_is_rejected_before_loading_or_writing_config(self):
        with patch('lib._load_synced_config') as load:
            with self.assertRaisesRegex(ValueError, 'mixed'):
                lib.cmd_build_run_config('unused.json', str(self.root / 'run.json'),
                                         str(self.root), 'claude', 'en0')
            load.assert_not_called()
        self.assertFalse((self.root / 'run.json').exists())


if __name__ == '__main__':
    unittest.main()
