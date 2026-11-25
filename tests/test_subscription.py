import base64
import concurrent.futures
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
import contextlib
from datetime import datetime, timezone, timedelta
import io
import sys
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).parents[1]))
from deployment.subscription import subscription_ops

spec = importlib.util.spec_from_file_location('cdn_subscription', Path(__file__).parents[1] / 'deployment/subscription/subscription.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
IDENTITY = '11111111-1111-4111-8111-111111111111'
TOKEN = 'test-token-not-a-real-secret'


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.pool = root / 'pool.json'
        self.pool.write_text(json.dumps({'addresses': ['104.24.253.76', '141.101.114.1']}))
        self.config = {'domain':'nongliba.cc', 'ws_path':'/ws', 'token':TOKEN, 'clients':['clong'],
                       'upstream':'http://127.0.0.1:2096', 'pool_path':str(self.pool), 'state_path':str(root/'state.sqlite3')}
        self.adapter = module.Adapter(self.config, fetch=lambda client: IDENTITY)

    def get(self, device='iphone', adapter=None):
        status, body = (adapter or self.adapter).response('/sub-cdn/clong?token='+TOKEN+'&device='+device)
        self.assertEqual(status, 200)
        return [urlsplit(x) for x in base64.b64decode(body).decode().splitlines()]

    def test_refresh_rotates_primary_and_preserves_tls_and_names(self):
        first, second = self.get(), self.get()
        self.assertNotEqual(first[0].hostname, second[0].hostname)
        self.assertEqual(first[0].fragment, second[0].fragment)
        for node in first + second:
            self.assertEqual(node.scheme, 'vless')
            self.assertEqual(node.username, IDENTITY)
            query=parse_qs(node.query)
            self.assertEqual(query['sni'], ['nongliba.cc'])
            self.assertEqual(query['host'], ['nongliba.cc'])
            self.assertEqual(query['path'], ['/ws'])
            self.assertEqual(query['security'], ['tls'])
            self.assertEqual(query['type'], ['ws'])
            self.assertNotIn('flow',query)

    def test_device_state_is_independent_and_survives_restart(self):
        first = self.get()[0].hostname
        self.assertEqual(self.get('openwrt')[0].hostname, first)
        restarted = module.Adapter(self.config,fetch=lambda client:IDENTITY)
        self.assertNotEqual(self.get(adapter=restarted)[0].hostname, first)

    def test_authentication_fails_before_fetch_and_does_not_rotate(self):
        calls=[]
        self.adapter.fetch=lambda client:calls.append(client) or IDENTITY
        for path in ('/sub-cdn/clong?token=wrong', '/sub-cdn/other?token='+TOKEN,
                     '/sub-cdn/clong?token='+TOKEN+'&token='+TOKEN):
            self.assertEqual(self.adapter.response(path)[0],403)
        self.assertEqual(calls,[])
        self.assertEqual(self.get()[0].hostname,'104.24.253.76')

    def test_upstream_failure_keeps_rotation_state(self):
        def fail(client):raise module.Unavailable()
        self.adapter.fetch=fail
        with self.assertRaises(module.Unavailable):self.get()
        self.adapter.fetch=lambda client:IDENTITY
        self.assertEqual(self.get()[0].hostname,'104.24.253.76')

    def test_pool_update_loaded_without_restart(self):
        self.get()
        self.pool.write_text(json.dumps({'addresses':['1.1.1.1','1.0.0.1']}))
        self.assertIn(self.get()[0].hostname,{'1.1.1.1','1.0.0.1'})

    def test_private_duplicate_or_single_ip_pool_rejected(self):
        for addresses in (['127.0.0.1','1.1.1.1'],['1.1.1.1','1.1.1.1'],['1.1.1.1']):
            self.pool.write_text(json.dumps({'addresses':addresses}))
            with self.assertRaises(ValueError):module.read_pool(self.pool)

    def test_concurrent_requests_rotate_atomically(self):
        def get_primary(_):return self.get()[0].hostname
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(get_primary,range(20)))
        self.assertEqual(results.count('104.24.253.76'),10)
        self.assertEqual(results.count('141.101.114.1'),10)

    def test_identity_parsing_and_invalid_response(self):
        raw=('vless://'+IDENTITY+'@example.com:443?security=reality#old').encode()
        self.assertEqual(module.extract_uuid(raw),IDENTITY)
        self.assertEqual(module.extract_uuid(base64.b64encode(raw)),IDENTITY)
        for body in (b'<html>Error</html>',b'',b'vless://invalid@example.com:443'):
            with self.assertRaises(module.Unavailable):module.extract_uuid(body)

    def test_prepare_bundle_is_private_and_does_not_print_token(self):
        root=Path(self.tmp.name)
        env=root/'env'
        env.write_text('DOMAIN=nongliba.cc\nSNI_ROUTING=true\nSUB_TOKEN='+TOKEN+'\n')
        pool={'addresses':['104.24.253.76','141.101.114.1'],
              'checked_at':datetime.now(timezone.utc).isoformat(),
              'domain':'nongliba.cc','ws_path':'/ws'}
        self.pool.write_text(json.dumps(pool))
        args=SimpleNamespace(env_file=env,pool=self.pool,client=['clong'],output=root/'bundle.tar.gz')
        output=io.StringIO()
        with contextlib.redirect_stdout(output):subscription_ops.prepare(args)
        self.assertNotIn(TOKEN,output.getvalue())
        self.assertEqual(args.output.stat().st_mode & 0o777,0o600)
        import tarfile
        with tarfile.open(args.output) as archive:
            config=json.load(archive.extractfile('config.json'))
            self.assertEqual(config['domain'],'nongliba.cc')
            self.assertEqual(config['token'],TOKEN)
        for bad in (dict(pool,checked_at=(datetime.now(timezone.utc)-timedelta(days=2)).isoformat()),
                    dict(pool,domain='another.example'),dict(pool,ws_path='/other')):
            self.pool.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):subscription_ops.prepare(args)

    def test_nginx_patch_is_idempotent_and_preserves_ws_and_site(self):
        spec=importlib.util.spec_from_file_location('installer',Path(__file__).parents[1]/'deployment/subscription/install.py')
        installer=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        conf='server {\n    server_name nongliba.cc;\n    # --- CDN relay (vless-ws via Cloudflare) ---\n    location /ws { proxy_pass http://127.0.0.1:50002; }\n}\n'
        updated=installer.patch_nginx(conf)
        self.assertEqual(updated.count(installer.INCLUDE),1)
        self.assertIn('location /ws { proxy_pass http://127.0.0.1:50002; }',updated)
        self.assertEqual(installer.patch_nginx(updated),updated)
        with self.assertRaises(ValueError):installer.patch_nginx('unexpected config')

    def test_http_response_cache_headers_and_unauthorized_body(self):
        class FakeSocket:
            def __init__(self,data):self.data=data;self.output=bytearray()
            def makefile(self,*args):return io.BytesIO(self.data)
            def sendall(self,data):self.output.extend(data)
        def request(path):
            sock=FakeSocket(('GET '+path+' HTTP/1.0\r\nHost: nongliba.cc\r\n\r\n').encode())
            module.Handler(sock,('127.0.0.1',12345),SimpleNamespace(adapter=self.adapter))
            return bytes(sock.output)
        denied=request('/sub-cdn/clong?token=incorrect')
        self.assertTrue(denied.startswith(b'HTTP/1.0 403'))
        self.assertNotIn(IDENTITY.encode(),denied)
        response=request('/sub-cdn/clong?token='+TOKEN+'&device=iphone')
        self.assertTrue(response.startswith(b'HTTP/1.0 200'))
        head,body=response.split(b'\r\n\r\n',1)
        for key in (b'Cache-Control',b'CDN-Cache-Control',b'Cloudflare-CDN-Cache-Control'):
            self.assertIn(key+b': private, no-store, max-age=0',head)
        self.assertEqual(module.extract_uuid(body),IDENTITY)


if __name__=='__main__':unittest.main()
