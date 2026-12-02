import copy
import io
import json
from pathlib import Path
import shutil
import subprocess
import socket
import socketserver
import struct
import threading
import urllib.request
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lib
from corp_network import apply_corp_network, dhcp_dns, discover_pac_proxy, DNS_TAG, OUTBOUND_TAG


class CorporateNetworkTests(unittest.TestCase):
    def setUp(self):
        pac = patch('corp_network.discover_pac_proxy', return_value=None)
        self.addCleanup(pac.stop)
        pac.start()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = {
            'dns': {'servers': [{'tag': 'remote', 'type': 'tls', 'server': '8.8.8.8'}],
                    'rules': [], 'final': 'remote'},
            'outbounds': [{'tag': 'direct', 'type': 'direct'}],
            'route': {'default_domain_resolver': 'remote', 'rules': [
                {'action': 'sniff'}, {'action': 'resolve'}, {'ip_is_private': True, 'outbound': 'direct'}]}}

    def settings(self, **values):
        config = {'domain_suffix': ['internal.example.com'], 'dns_server': '192.0.2.53'}
        config.update(values)
        (self.root/'corp-network.json').write_text(json.dumps(config))

    def test_missing_file_leaves_public_dns_policy_unchanged(self):
        config = copy.deepcopy(self.base)
        apply_corp_network(config, self.root, 'en0')
        self.assertEqual(config, self.base)

    def test_corporate_dns_and_route_match_before_public_resolution(self):
        self.settings()
        config = copy.deepcopy(self.base)
        apply_corp_network(config, self.root, 'en0')
        self.assertEqual(config['dns']['final'], 'remote')
        self.assertEqual(config['dns']['rules'][0], {'domain_suffix': ['internal.example.com'], 'server': DNS_TAG})
        self.assertNotIn('detour', config['dns']['servers'][-1])
        self.assertEqual(config['dns']['servers'][-1]['bind_interface'], 'en0')
        self.assertEqual(config['outbounds'][-1]['domain_resolver'], DNS_TAG)
        route = config['route']['rules']
        self.assertLess(next(i for i, r in enumerate(route) if r.get('outbound') == OUTBOUND_TAG),
                        next(i for i, r in enumerate(route) if r.get('action') == 'resolve'))

    def test_dhcp_uses_real_interface_dns_and_skips_loopback(self):
        result = subprocess.CompletedProcess([], 0, 'domain_name_server (ip_mult): {127.0.0.1, 192.0.2.53, 192.0.2.54}', '')
        with patch('corp_network.sys.platform', 'darwin'), patch('corp_network.subprocess.run', return_value=result) as run:
            self.assertEqual(dhcp_dns('en0'), '192.0.2.53')
            self.assertEqual(run.call_args.args[0], ['ipconfig', 'getpacket', 'en0'])
        with patch('corp_network.sys.platform', 'darwin'):
            with self.assertRaises(ValueError):dhcp_dns('utun0')

    def test_existing_pac_proxy_is_used_for_corporate_routes(self):
        self.settings()
        config = copy.deepcopy(self.base)
        config['outbounds'].append({'tag': 'corp-proxy', 'type': 'http', 'server': '192.0.2.1', 'server_port': 8080})
        apply_corp_network(config, self.root, 'en0')
        self.assertIn({'domain_suffix': ['internal.example.com'], 'outbound': 'corp-proxy'}, config['route']['rules'])
        self.assertFalse(any(item.get('tag') == OUTBOUND_TAG for item in config['outbounds']))

    def test_discovered_pac_is_used_only_for_corporate_domains(self):
        self.settings()
        config = copy.deepcopy(self.base)
        config['route']['final'] = 'proxy'
        with patch('corp_network.discover_pac_proxy', return_value=('proxy.internal.example.com', 8080)):
            apply_corp_network(config, self.root, 'en0')
        self.assertEqual(config['route']['final'], 'proxy')
        proxy = next(item for item in config['outbounds'] if item.get('tag') == 'corp-proxy')
        self.assertEqual(proxy['domain_resolver'], DNS_TAG)
        self.assertIn({'domain_suffix': ['internal.example.com'], 'outbound': 'corp-proxy'}, config['route']['rules'])

    def test_pac_discovery_respects_enabled_setting_and_extracts_proxy(self):
        result = subprocess.CompletedProcess([], 0, 'URL: https://pac.internal.example.com/proxy.pac\nEnabled: Yes\n', '')
        with patch('corp_network.sys.platform', 'darwin'), \
             patch('corp_network.subprocess.run', return_value=result), \
             patch('corp_network.urllib.request.build_opener') as opener:
            opener.return_value.open.return_value = io.BytesIO(b'return "PROXY proxy.internal.example.com:8080; DIRECT";')
            self.assertEqual(discover_pac_proxy(), ('proxy.internal.example.com', 8080))
            opener.return_value.open.assert_called_once_with('https://pac.internal.example.com/proxy.pac', timeout=3)
            result.stdout = result.stdout.replace('Enabled: Yes', 'Enabled: No')
            opener.reset_mock()
            self.assertIsNone(discover_pac_proxy())
            opener.assert_not_called()

    def test_loopback_or_invalid_config_is_rejected(self):
        for server in ('127.0.0.1', '::1', 'not-an-ip'):
            self.settings(dns_server=server)
            with self.assertRaises(ValueError):apply_corp_network(copy.deepcopy(self.base), self.root, 'en0')

    @unittest.skipUnless(shutil.which('sing-box'), 'sing-box required')
    def test_live_dns_and_proxy_requests_use_corporate_dns_without_public_lookup(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from tests.test_env_sync import EnvSyncTests
        import cdn
        observed = {'corp': 0, 'public': 0}
        def dns_handler(kind):
            class DNS(socketserver.BaseRequestHandler):
                def handle(self):
                    packet, transport = self.request
                    observed[kind] += 1
                    response = packet[:2]+struct.pack('!HHHHH',0x8180,1,1,0,0)+packet[12:]
                    response += b'\xc0\x0c'+struct.pack('!HHIH',1,1,0,4)+socket.inet_aton('127.0.0.1')
                    transport.sendto(response,self.client_address)
            return DNS
        class HTTP(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(b'corporate-service-ok')))
                self.end_headers()
                self.wfile.write(b'corporate-service-ok')
        self.settings()
        with socketserver.ThreadingUDPServer(('127.0.0.1',0),dns_handler('corp')) as corp_dns, \
             socketserver.ThreadingUDPServer(('127.0.0.1',0),dns_handler('public')) as public_dns, \
             ThreadingHTTPServer(('127.0.0.1',0),HTTP) as http:
            servers = (corp_dns,public_dns,http)
            for server in servers:
                threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                config=copy.deepcopy(self.base)
                config['inbounds']=[{'type':'mixed','tag':'mixed-in','listen':'127.0.0.1','listen_port':10887},
                                    {'type':'direct','tag':'dns-in','listen':'127.0.0.1','listen_port':15353}]
                config['dns']['servers']=[{'tag':'remote','type':'udp','server':'127.0.0.1','server_port':public_dns.server_address[1]}]
                config['route']['rules'].insert(0,{'inbound':['dns-in'],'action':'hijack-dns'})
                config['route']['final']='direct'
                apply_corp_network(config,self.root,'')
                server=config['dns']['servers'][-1]
                server.update(server='127.0.0.1',server_port=corp_dns.server_address[1])
                with EnvSyncTests.running_config(self,config) as ports:
                    self.assertTrue(cdn.dns_query(ports['direct'],'app.internal.example.com',3)['ok'])
                    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    # Explicit HTTP proxy preserves the destination hostname for sing-box's resolver.
                    request=urllib.request.Request('http://127.0.0.1:'+str(ports['mixed'])+'/')
                    request.set_proxy('127.0.0.1:'+str(ports['mixed']),'http')
                    request.selector='http://app.internal.example.com:'+str(http.server_address[1])+'/'
                    with opener.open(request,timeout=3) as response:
                        self.assertEqual(response.read(),b'corporate-service-ok')
                self.assertGreaterEqual(observed['corp'],1)
                self.assertEqual(observed['public'],0)
            finally:
                for server in servers:server.shutdown()

    @unittest.skipUnless(shutil.which('sing-box'), 'sing-box required')
    def test_all_runtime_modes_keep_corporate_exception_and_direct_domains(self):
        self.settings()
        (self.root/'direct-domains.txt').write_text('direct.example.org\n')
        config = {
            'dns': {'servers': [{'tag': 'remote', 'type': 'tls', 'server': '8.8.8.8',
                                'tls': {'enabled': True, 'server_name': 'dns.google'}}], 'final': 'remote'},
            'inbounds': [{'type': 'mixed', 'tag': 'mixed-in', 'listen': '127.0.0.1', 'listen_port': 10887}],
            'outbounds': [{'tag': 'proxy', 'type': 'direct'}, {'tag': 'direct', 'type': 'direct'}],
            'route': {'rules': [], 'final': 'proxy'}}
        base = self.root/'config.json'
        base.write_text(json.dumps(config))
        for mode in ('mixed', 'tun'):
            with self.subTest(mode=mode), patch('lib.sys.platform', 'linux'):
                run = self.root/'run.json'
                lib.cmd_build_run_config(str(base), str(run), str(self.root), mode, '')
                generated = json.loads(run.read_text())
                self.assertEqual(generated['dns']['rules'][0]['server'], DNS_TAG)
                self.assertIn({'domain_suffix': ['internal.example.com'], 'outbound': OUTBOUND_TAG}, generated['route']['rules'])
                self.assertIn({'domain_suffix': ['direct.example.org'], 'outbound': 'direct'}, generated['route']['rules'])
                if mode == 'mixed':
                    rules = generated['route']['rules']
                    self.assertLess(next(i for i, r in enumerate(rules) if r.get('domain_suffix') == ['direct.example.org']),
                                    next(i for i, r in enumerate(rules) if r.get('action') == 'resolve'))


if __name__ == '__main__':unittest.main()
