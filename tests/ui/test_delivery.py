"""Request selection never silently crosses delivery environments."""
import os
import json
import tempfile
import unittest
from unittest.mock import patch

from tiktok.ui import delivery
from tiktok.ui import server
from tiktok.ui import recorder


class SigningTests(unittest.TestCase):
    def test_signing_plan_reads_any_config_and_names_its_limits(self):
        cfg = {'tokensConfig': {'mode': 'strict', 'sources': [{
            'format': 'bff-jwt', 'algo': 'HS256', 'keyRefs': ['front_auth_raw'],
            'extract': {'from': 'query', 'name': 'srtoken'}}, {
            'format': 'jwt', 'algo': 'HS512', 'keyRefs': ['b2b'], 'extract': {'from': 'header', 'name': 'Authorization'}}]},
            'sidConfigs': {'token': {'format': 'jwt', 'algo': 'HS256', 'keyRefs': ['sid']},
                           'orange': {'format': 'hmac', 'algo': 'SHA1', 'keyRefs': ['rng']},
                           'unused': {'format': 'eqnx', 'algo': 'MD5', 'keyRefs': ['eq']}}}
        hosts = {'a': {'host': 'cf.example', 'sid': 'token'}, 'b': {'host': 'orange.example', 'sid': 'orange'}}
        refs, front, limits = delivery.signing_plan(cfg, hosts)
        self.assertEqual((refs, front), ({'front_auth_raw', 'b2b', 'sid', 'rng', 'eq'}, 'front_auth_raw'))
        self.assertEqual(limits, ['srtoken source jwt HS512 in header Authorization: not minted',
                                  'SID orange (hmac SHA1) on orange.example: not validated by a simulated edge'])
        self.assertEqual(delivery.signing_plan({}, {}), (set(), None, []))

    def test_authenticated_profile_mints_bff_token(self):
        engine = server.Engine(real=False)
        from tiktok import e2e_test
        with patch.object(server, 'DELIVERY_PROFILE', {'token_mode': 'bff-kvs'}), \
                patch.object(e2e_test, 'mint_srtoken', return_value=('test-token', {})) as mint, \
                patch.object(server, 'http_get', side_effect=RuntimeError('stop')) as get:
            with self.assertRaisesRegex(RuntimeError, 'stop'):
                engine._trace('/out/v1/test/live/a.mpd', '', 'stub', {}, server.Engine._overrides({}))
            mint.assert_called_once_with(path='/out/v1/test/live/a.mpd', ip=server.CLIENT_IP)
            self.assertIn('srtoken=test-token', get.call_args.args[0])

    def test_runtime_uses_bundle_secrets_and_no_token_profile_is_empty(self):
        with tempfile.TemporaryDirectory() as root, patch.object(server, 'WORK', root):
            profile = {'sr_config': '/bundle/sr.json', 'secret_store': '/bundle/secrets.json'}
            directory = server.prepare_profile_runtime(profile)
            with open(os.path.join(directory, 'fastly.toml')) as f:
                manifest = f.read()
            self.assertIn('/bundle/secrets.json', manifest)
            self.assertIn('/bundle/sr.json', manifest)
            profile.pop('secret_store')
            server.prepare_profile_runtime(profile)
            with open(os.path.join(directory, 'empty-secrets.json')) as f:
                self.assertEqual(json.load(f), {})
            with open(os.path.join(directory, 'fastly.toml')) as f:
                self.assertNotIn('/bundle/secrets.json', f.read())


class ProfileValidationTests(unittest.TestCase):
    def test_bundle_validation(self):
        with tempfile.TemporaryDirectory() as root:
            def write(name, value):
                path = os.path.join(root, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, 'w') as f:
                    f.write(value if isinstance(value, str) else json.dumps(value))
            store = {'cfg': {}, 'cfg:cdnHosts': {
                'cf': {'host': 'cf.example'}, 'fastly': {'host': 'fastly.example'}},
                'cfg:urlFormats': {'formats': [{'serviceType': 'vod', 'pattern': '/vod/.+'}]},
                'cfg:vod': {'tokensConfig': {'mode': 'disabled'}}, 'map:vod': {}, 'routing:vod': {}}
            write('sr.json', {k: json.dumps(v) for k, v in store.items()})
            write('edge.vcl', 'backend F { .host = "middle.example"; }')
            write('edge/snapshot.json', {'account': '123', 'aliases': ['cf.example']})
            write('middle/snapshot.json', {'account': '123', 'aliases': ['middle.example']})
            write('edge/distribution.json', {'DistributionConfig': {
                'Origins': {'Items': [{'DomainName': 'middle.example'}]}}})
            profile = {'name': 'test', 'account': '123', 'service': 'vod', 'token_mode': 'none',
                       'request_hosts': ['sr.example'], 'hosts': {'cloudfront': 'cf.example',
                       'fastly': 'fastly.example', 'middle': 'middle.example'}, 'sr_config': 'sr.json',
                       'vcl': 'edge.vcl', 'edge_snapshot': 'edge', 'middle_snapshot': 'middle'}
            filename = os.path.join(root, 'profile.json')
            write('profile.json', profile)
            self.assertEqual(delivery.load_profile(filename)['vcl'], os.path.join(root, 'edge.vcl'))
            write('middle/snapshot.json', {'account': 'wrong', 'aliases': ['middle.example']})
            with self.assertRaisesRegex(ValueError, 'different AWS account'):
                delivery.load_profile(filename)
            write('middle/snapshot.json', {'account': '123', 'aliases': ['middle.example']})
            write('edge.vcl', 'backend F { .host = "wrong.example"; }')
            with self.assertRaisesRegex(ValueError, 'Fastly VCL does not target'):
                delivery.load_profile(filename)
            profile['vcl'] = 'missing.vcl'
            write('profile.json', profile)
            with self.assertRaisesRegex(ValueError, 'Missing vcl snapshot'):
                delivery.load_profile(filename)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.profile = {'name': 'RTL DE staging VoD',
                        'request_hosts': ['sr.vod.staging.rtlde.bedrock.tech'],
                        'formats': [{'pattern': r'/rtlde/output/.+\.mpd'}]}

    def test_full_url_preserves_query(self):
        self.assertEqual(delivery.request_input(
            'https://sr.vod.staging.rtlde.bedrock.tech/rtlde/output/a.mpd?one=1',
            'two=2', self.profile), ('/rtlde/output/a.mpd', 'one=1&two=2'))

    def test_bare_path_uses_explicit_profile(self):
        self.assertEqual(delivery.request_input('/rtlde/output/a.mpd', '', self.profile),
                         ('/rtlde/output/a.mpd', ''))

    def test_wrong_environment_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'not an entry point'):
            delivery.request_input('https://sr.vod.rtlde.bedrock.tech/rtlde/output/a.mpd',
                                   '', self.profile)

    def test_wrong_service_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'not supported'):
            delivery.request_input('/out/v1/rtlde/live/dash.mpd', '', self.profile)

    def test_full_url_needs_profile(self):
        with self.assertRaisesRegex(ValueError, 'not an entry point'):
            delivery.request_input('https://unknown.example/video.mpd', '')

    def test_default_live_paths_still_work(self):
        self.assertEqual(delivery.request_input('/out/v1/customer/live/dash.mpd', 'a=1'),
                         ('/out/v1/customer/live/dash.mpd', 'a=1'))

    def test_redirect_without_sid_is_described_correctly(self):
        step, chosen = recorder.stream_router_step('/a.mpd',
            {'status': 302, 'headers': {'location': 'https://cf.example/a.mpd'}},
            None, {'cloudfront': 'cf.example'})
        self.assertEqual(chosen, 'cloudfront')
        self.assertIn('without a SID', step['summary'])
        self.assertNotIn('issues the SID', step['title'])

    def test_missing_profile_fails_before_boot(self):
        with patch.object(server, 'Engine') as engine:
            self.assertEqual(server.main(['--delivery-profile', '/missing/profile.json']), 2)
            engine.assert_not_called()

    def test_profile_does_not_mint_token(self):
        engine = server.Engine(real=False)
        engine.hosts = {'fastly': 'fastly.example', 'cloudfront': 'cf.example'}
        from tiktok import e2e_test
        with patch.object(server, 'DELIVERY_PROFILE', self.profile), \
                patch.object(e2e_test, 'mint_srtoken') as mint, \
                patch.object(server, 'http_get', return_value=(302, {'location': 'https://cf.example/a.mpd'}, b'')) as get, \
                patch.object(engine, '_falco_for', side_effect=RuntimeError('stop after SR')):
            with self.assertRaisesRegex(RuntimeError, 'stop after SR'):
                engine._trace('/rtlde/output/a.mpd', 'one=1', 'stub', {}, server.Engine._overrides({}))
            mint.assert_not_called()
            self.assertEqual(get.call_args.args[0], 'http://127.0.0.1:7677/rtlde/output/a.mpd?one=1')



class SegmentPathTests(unittest.TestCase):
    SID = 'eyJhbGciOiJIUzI1NiJ9.eyJzY29wZSI6Ii9jc20vYSJ9.c2ln'

    def test_segment_under_the_redirect_sid(self):
        self.assertEqual(delivery.segment_path(f'/{self.SID}/csm/extlive/a,b.mpd?yo.up=x', '/out/v1/a/b/seg.mp4'),
                         f'/{self.SID}/out/v1/a/b/seg.mp4')

    def test_no_sid_in_the_redirect(self):
        self.assertEqual(delivery.segment_path('/csm/extlive/a,b.mpd?x=1', '/out/v1/a/b/seg.mp4'), '/out/v1/a/b/seg.mp4')

    def test_segment_must_be_a_path(self):
        for bad in ('out/v1/seg.mp4', '/seg.mp4?token=x', 7):
            with self.assertRaises(ValueError):
                delivery.segment_path(f'/{self.SID}/a.mpd', bad)


if __name__ == '__main__':
    unittest.main()
