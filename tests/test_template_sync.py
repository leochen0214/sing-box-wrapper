import copy
import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lib
from template_sync import merge_defaults


class MergeTests(unittest.TestCase):
    def test_default_updates_and_new_fields_but_manual_edits_and_deletions_win(self):
        old = {'log': {'level': 'warn'}, 'dns': {'strategy': 'prefer_ipv4'}, 'deleted': 1}
        local = {'log': {'level': 'debug'}, 'dns': {'strategy': 'prefer_ipv4'}, 'custom': True}
        new = {'log': {'level': 'info'}, 'dns': {'strategy': 'ipv4_only'}, 'deleted': 2, 'added': 3}
        merged, conflicts = merge_defaults(old, local, new)
        self.assertEqual(merged, {'log': {'level': 'debug'}, 'dns': {'strategy': 'ipv4_only'}, 'custom': True, 'added': 3})
        self.assertIn('log.level', conflicts)

    def test_tagged_dns_merge_preserves_manual_host_and_adds_new_server(self):
        old = {'dns': {'servers': [{'tag': 'remote', 'type': 'tls', 'server': '8.8.8.8'}]}}
        local = copy.deepcopy(old)
        local['dns']['servers'][0]['server'] = '1.1.1.1'
        new = copy.deepcopy(old)
        new['dns']['servers'][0]['server_port'] = 853
        new['dns']['servers'].append({'tag': 'backup', 'type': 'tls', 'server': '8.8.4.4'})
        merged, _ = merge_defaults(old, local, new)
        self.assertEqual(merged['dns']['servers'][0]['server'], '1.1.1.1')
        self.assertEqual(merged['dns']['servers'][0]['server_port'], 853)
        self.assertEqual(merged['dns']['servers'][1]['tag'], 'backup')
        self.assertEqual(old['dns']['servers'][0]['server'], '8.8.8.8')

    def test_ordered_custom_rules_are_not_reordered_or_merged(self):
        old = {'route': {'rules': [{'domain_suffix': ['example.org'], 'outbound': 'proxy'}]}}
        local = copy.deepcopy(old)
        local['route']['rules'].insert(0, {'domain_suffix': ['private.example'], 'outbound': 'direct'})
        new = {'route': {'rules': [{'domain_suffix': ['google.com'], 'outbound': 'proxy'}]}}
        merged, conflicts = merge_defaults(old, local, new)
        self.assertEqual(merged, local)
        self.assertIn('route.rules', conflicts)

    def test_cdn_and_selection_are_preserved_even_if_they_equal_old_defaults(self):
        old = {'outbounds': [{'tag': 'proxy', 'type': 'selector', 'default': 'proxy-cdn'},
                             {'tag': 'proxy-cdn', 'type': 'vless', 'server': '192.0.2.1'}]}
        new = copy.deepcopy(old)
        new['outbounds'][0].update(type='urltest', url='https://example.org')
        new['outbounds'][0].pop('default')
        new['outbounds'][1]['server'] = '192.0.2.2'
        merged, _ = merge_defaults(old, old, new)
        self.assertEqual(merged, old)

    def test_removed_unmodified_fields_disappear_but_modified_ones_survive(self):
        merged, _ = merge_defaults({'old': 1, 'customized': 1}, {'old': 1, 'customized': 2}, {})
        self.assertEqual(merged, {'customized': 2})


@unittest.skipUnless(shutil.which('sing-box'), 'sing-box required for real config validation')
class TemplateFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='sb-template-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = self.root/'config.json'
        self.template = self.root/'config.template.json'
        self.env = self.root/'.env'
        self.env.write_text('VPS_IP=192.0.2.10\nSS_CLIENT_PASSWORD=test-only\n')
        self.defaults = {
            'log': {'level': 'warn'},
            'dns': {'servers': [{'tag': 'remote', 'type': 'tls', 'server': '8.8.8.8',
                                'tls': {'enabled': True, 'server_name': 'dns.google'}}], 'final': 'remote'},
            'inbounds': [{'tag': 'mixed-in', 'type': 'mixed', 'listen': '127.0.0.1', 'listen_port': 10887},
                         {'tag': 'tun-in', 'type': 'tun', 'address': ['172.18.0.1/30'],
                          'route_exclude_address': ['${VPS_IP}/32']}],
            'outbounds': [{'tag': 'proxy', 'type': 'selector', 'outbounds': ['vps', 'proxy-cdn'], 'default': 'proxy-cdn'},
                          {'tag': 'vps', 'type': 'vless', 'server': '${VPS_IP}', 'server_port': 443,
                           'uuid': '11111111-1111-4111-8111-111111111111'},
                          {'tag': 'proxy-cdn', 'type': 'vless', 'server': '203.0.113.1', 'server_port': 443,
                           'uuid': '11111111-1111-4111-8111-111111111111'},
                          {'tag': 'direct', 'type': 'direct'}],
            'route': {'final': 'proxy', 'rules': []}}
        self.template.write_text(json.dumps(self.defaults))
        lib.cmd_init_config(str(self.env), str(self.template), str(self.base))

    def sync(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return lib._load_synced_config(str(self.base), check_dir=str(self.root))

    def test_template_change_reaches_runtime_preserving_manual_port_rules_and_cdn(self):
        current = json.loads(self.base.read_text())
        current['inbounds'][0]['listen_port'] = 19087
        current['outbounds'][2]['server'] = '203.0.113.99'
        current['route']['rules'] = [{'domain_suffix': ['private.example'], 'outbound': 'direct'}]
        self.base.write_text(json.dumps(current))
        self.defaults['log']['level'] = 'info'
        self.defaults['dns']['strategy'] = 'ipv4_only'
        self.template.write_text(json.dumps(self.defaults))
        run = self.root/'run.json'
        lib.cmd_build_run_config(str(self.base), str(run), str(self.root), 'mixed', '')
        generated = json.loads(run.read_text())
        self.assertEqual(generated['log']['level'], 'info')
        self.assertEqual(generated['dns']['strategy'], 'ipv4_only')
        self.assertEqual(generated['inbounds'][0]['listen_port'], 19087)
        self.assertEqual(generated['outbounds'][2]['server'], '203.0.113.99')
        self.assertIn(current['route']['rules'][0], generated['route']['rules'])
        self.assertTrue(list((self.root/'backups').glob('template-sync-*')))
        before = self.base.stat().st_mtime_ns
        self.sync()
        self.assertEqual(self.base.stat().st_mtime_ns, before)

    def test_invalid_merged_config_preserves_base_registry_and_runtime(self):
        registry = self.root/'.sb-profiles.json'
        before = self.base.read_bytes(), registry.read_bytes()
        self.defaults['log']['level'] = 'not-a-level'
        self.template.write_text(json.dumps(self.defaults))
        with self.assertRaisesRegex(ValueError, '配置校验失败'):
            self.sync()
        self.assertEqual((self.base.read_bytes(), registry.read_bytes()), before)
        self.assertFalse((self.root/'backups').exists())

    def test_vps_change_updates_custom_tun_exclusions_even_when_template_merges(self):
        current = json.loads(self.base.read_text())
        current['inbounds'][1]['route_exclude_address'].append('10.0.0.0/8')
        self.base.write_text(json.dumps(current))
        self.env.write_text('VPS_IP=198.51.100.20\nSS_CLIENT_PASSWORD=test-only\n')
        result = self.sync()
        self.assertEqual(result['inbounds'][1]['route_exclude_address'], ['10.0.0.0/8', '198.51.100.20/32'])

    def test_legacy_adoption_preserves_unknown_overrides_then_syncs_future_defaults(self):
        _, registry = lib._read_profiles(str(self.base))
        profile = registry['profiles'][self.base.name]
        profile.pop('template')
        lib._register_profile(str(self.base), profile)
        current = json.loads(self.base.read_text())
        current['inbounds'][0]['listen_port'] = 19087
        self.base.write_text(json.dumps(current))
        before = self.base.read_bytes()
        lib.cmd_sync_template(str(self.base), str(self.template))
        self.assertEqual(self.base.read_bytes(), before)
        self.defaults['log']['level'] = 'info'
        self.template.write_text(json.dumps(self.defaults))
        result = self.sync()
        self.assertEqual(result['log']['level'], 'info')
        self.assertEqual(result['inbounds'][0]['listen_port'], 19087)

    def test_subscription_is_never_enrolled_in_template_sync(self):
        lib._register_profile(str(self.base), {'source': 'subscription'})
        before = self.base.read_bytes()
        with self.assertRaisesRegex(ValueError, '已登记的自建配置'):
            lib.cmd_sync_template(str(self.base), str(self.template))
        self.assertEqual(self.base.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
