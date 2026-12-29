"""Local function routing: the edge override must never replace middle code."""
import os
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import server


class StreamRouterConfigTests(unittest.TestCase):
    def test_explicit_route_wins_over_url_but_host_is_still_validated(self):
        engine = server.Engine(real=False)
        engine.ready.set()
        for route, host in [('proxylegacy', 'sr-m6web.live.staging.6cloud.fr'),
                            ('direct', 'proxylegacy-sr-m6web.live.staging.6cloud.fr')]:
            with patch.object(server, 'DELIVERY_PROFILE', None), \
                    patch.object(engine, '_trace', return_value={'input': {}}) as trace:
                engine.trace({'path': f'http://{host}/a', 'route': route}, remember=False)
                self.assertEqual(trace.call_args.args[3]['route'], route)
                self.assertEqual(trace.call_args.args[0], '/a')
        with patch.object(server, 'DELIVERY_PROFILE', None):
            with self.assertRaises(ValueError):
                engine.trace({'path': 'http://unrelated.invalid/a', 'route': 'proxylegacy'})

    def test_isolated_legacy_builder_does_not_write_shared_fixtures(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {'UI_WORK_DIR': directory}, clear=True), \
                patch.object(server, 'WORK', directory), \
                patch.object(server.subprocess, 'run') as run:
            target = server.prepare_sr_config()
            self.assertEqual(target, os.path.join(directory, 'config_store.json'))
            self.assertEqual(run.call_args.kwargs['env']['CONFIG_STORE_OUTPUT'], target)

    def test_bundle_validation_does_not_write_legacy_fixtures(self):
        store = {'cfg': '{}', 'cfg:cdnHosts': '{}',
                 'cfg:urlFormats': json.dumps({'formats': [{'serviceType': 'vod'}]}),
                 'cfg:vod': '{}', 'map:vod': '{}', 'routing:vod': '{}'}
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, 'snapshot.json')
            with open(source, 'w') as f:
                json.dump(store, f)
            with patch.dict(os.environ, {'SR_CONFIG_STORE': source}), \
                    patch.object(server, 'DELIVERY_PROFILE', {'name': 'fixture'}), \
                    patch.object(server, 'FIXTURES', directory):
                self.assertEqual(server.prepare_sr_config(), source)
            self.assertFalse(os.path.exists(os.path.join(directory, 'config_store.json')))

    def test_default_keeps_live_builder(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(server.subprocess, 'run') as run:
            self.assertIsNone(server.prepare_sr_config())
            self.assertTrue(run.call_args.args[0][-1].endswith('build_config_store.py'))

    def test_complete_vod_store_replaces_instead_of_merging_live(self):
        store = {'cfg': '{}', 'cfg:cdnHosts': '{}',
                 'cfg:urlFormats': json.dumps({'formats': [{'serviceType': 'vod'}]}),
                 'cfg:vod': '{}', 'map:vod': '{}', 'routing:vod': '{}'}
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, 'snapshot.json')
            with open(source, 'w') as f:
                json.dump(store, f)
            with patch.dict(os.environ, {'SR_CONFIG_STORE': source}), \
                    patch.object(server, 'FIXTURES', directory), \
                    patch.object(server.subprocess, 'run') as run:
                self.assertEqual(server.prepare_sr_config(), source)
                run.assert_not_called()
            with open(os.path.join(directory, 'config_store.json')) as f:
                self.assertEqual(json.load(f), store)

    def test_incomplete_store_does_not_overwrite_existing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, 'snapshot.json')
            target = os.path.join(directory, 'config_store.json')
            with open(source, 'w') as f:
                json.dump({'cfg': '{}', 'cfg:cdnHosts': '{}', 'cfg:urlFormats':
                           json.dumps({'formats': [{'serviceType': 'vod'}]})}, f)
            with open(target, 'w') as f:
                f.write('unchanged')
            with patch.dict(os.environ, {'SR_CONFIG_STORE': source}), \
                    patch.object(server, 'FIXTURES', directory):
                with self.assertRaisesRegex(ValueError, 'missing configuration for vod'):
                    server.prepare_sr_config()
            with open(target) as f:
                self.assertEqual(f.read(), 'unchanged')


class LocalFunctionTests(unittest.TestCase):
    def test_only_edge_engines_receive_function_override(self):
        engine = server.Engine(real=False)
        engine.middle_host = 'middle.example.com'
        engine.hosts = {'cloudfront': 'edge.example.com'}
        with patch.object(server, 'CF_FUNCTION', '/tmp/candidate.js'), patch.object(engine, '_start') as start:
            for name in ('cf', 'cf-proxy', 'middle'):
                engine._start_cf(name)
                command = start.call_args.args[1]
                self.assertEqual('--function' in command, name != 'middle')
                if name != 'middle':
                    self.assertEqual(command[command.index('--function') + 1], '/tmp/candidate.js')

    def test_missing_function_is_rejected_before_startup(self):
        with patch.object(server, 'CF_FUNCTION', None), patch.object(server, 'Engine') as engine:
            self.assertEqual(server.main(['--cf-function', '/does-not-exist/candidate.js']), 2)
            engine.assert_not_called()


class StreamRouterOverrideTests(unittest.TestCase):
    def test_merge_patch_merges_objects_replaces_values_and_drops_nulls(self):
        target = {'tokensConfig': {'mode': 'strict', 'sources': [1]}, 'sidConfigs': {'a': {}}}
        self.assertEqual(server.merge_patch(target, {'tokensConfig': {'mode': 'optional'}, 'sidConfigs': None}),
                         {'tokensConfig': {'mode': 'optional', 'sources': [1]}})
        self.assertEqual(target['tokensConfig']['mode'], 'strict')

    def test_stream_router_overrides_must_be_patch_objects(self):
        self.assertEqual(server.Engine._overrides({})['stream_router'], {})
        with self.assertRaises(ValueError):
            server.Engine._overrides({'overrides': {'stream_router': {'cfg:live': 'optional'}}})


class OriginFaultTests(unittest.TestCase):
    def test_validation(self):
        self.assertIsNone(server.origin_fault(None))
        self.assertEqual(server.origin_fault({'status': 503}), {'status': 503, 'delay_ms': 0})
        for bad in ({'status': 200}, {'delay_ms': -1}, {'other': 1}, 'x'):
            with self.assertRaises(ValueError):
                server.origin_fault(bad)

    def test_stub_answers_the_fault(self):
        stub = server.StubOrigin.__new__(server.StubOrigin)
        stub.fault = {'status': 503, 'delay_ms': 0, 'cache_control': 'max-age=5'}
        status, headers, _ = stub.answer('/out/v1/a.mpd', 'origin')
        self.assertEqual((status, headers['cache-control']), (503, 'max-age=5'))
        stub.fault = None
        self.assertEqual(stub.answer('/out/v1/a.mpd', 'origin')[0], 200)
        stub.fault = {'delay_ms': 0, 'cache_control': 'no-store'}          # no error: the answer keeps its own state
        status, headers, _ = stub.answer('/out/v1/a.mpd', 'origin')
        self.assertEqual((status, headers['cache-control']), (200, 'no-store'))

    def test_nothing_bucket_is_a_404_even_under_a_fault(self):
        stub = server.StubOrigin.__new__(server.StubOrigin)
        stub.fault = {'status': 503, 'delay_ms': 0}
        status, headers, _ = stub.answer('/m6web/output/a.mpd', 'rtlmutu-nothing-prod.s3.amazonaws.com')
        self.assertEqual((status, headers['x-tiktok-stub']), (404, 'nothing-bucket'))

    def test_viewer_one_is_the_same_request(self):
        key = server._viewer_key
        manifest = {'path': '/out/a.mpd', 'query': '', 'srtoken': {}}
        self.assertEqual(key(manifest), key(dict(manifest, delay=2, query2='x=1', viewer2_ip='127.0.2.2', route='sr')))
        self.assertNotEqual(key(manifest), key(dict(manifest, segment='/out/a_1.mp4')))


if __name__ == '__main__':
    unittest.main()
