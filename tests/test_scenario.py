import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tiktok import scenario


class ScenarioTests(unittest.TestCase):
    def test_profile_overrides_are_merged_before_server_start(self):
        from tiktok.ui import delivery
        with tempfile.TemporaryDirectory() as root, \
                patch.object(delivery, 'load_profile', return_value={'vcl': '/deployed.vcl'}), \
                patch.object(scenario.subprocess, 'Popen') as popen, \
                patch.object(scenario.Session, 'api', return_value={'ready': True}):
            popen.return_value.poll.return_value = None
            root = str(Path(root).resolve())
            session = scenario.Session(root, root)
            session.start({'delivery_profile': 'profile.json', 'vcl': 'candidate.vcl'})
            merged = Path(root, 'session-1/delivery-profile.json')
            self.assertEqual(json.loads(merged.read_text())['vcl'], str(Path(root, 'candidate.vcl')))
            self.assertIn(str(merged), popen.call_args.args[0])
            self.assertEqual(popen.call_args.kwargs['env']['UI_WORK_DIR'], str(merged.parent))
            self.assertNotIn('VCL_FILE', popen.call_args.kwargs['env'])
            session.stop()
            popen.return_value.terminate.assert_called_once()

    def test_sr_overrides_merge_into_the_store_and_generate_keys_when_tokens_turn_on(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            store = {'cfg:vod': json.dumps({'tokensConfig': {'mode': 'disabled'}, 'sidConfigs': {}, 'pools': [1]}),
                     'cfg:cdnHosts': json.dumps({'edge': {'host': 'e.example', 'enabled': True}}),
                     'map:vod': json.dumps({'a': 1})}
            (root / 'sr.json').write_text(json.dumps(store))
            profile = {'sr_config': str(root / 'sr.json'), 'service': 'vod', 'token_mode': 'none'}
            note = scenario.apply_sr_overrides(profile, {
                'cfg:vod': {'tokensConfig': {'mode': 'strict', 'sources': [
                    {'id': 'f', 'format': 'bff-jwt', 'algo': 'HS512', 'extract': {'from': 'query', 'name': 'srtoken'},
                     'keyRefs': ['front']}]},
                    'sidConfigs': {'s': {'format': 'jwt', 'algo': 'HS256', 'keyRefs': ['sid']}}},
                'cfg:cdnHosts': {'edge': {'sid': 's'}},
                'map:vod': None}, root)
            patched = {k: json.loads(v) for k, v in json.loads(Path(profile['sr_config']).read_text()).items()}
            self.assertEqual(patched['cfg:cdnHosts']['edge'], {'host': 'e.example', 'enabled': True, 'sid': 's'})
            self.assertEqual(patched['cfg:vod']['pools'], [1], 'keys the patch does not name are kept')
            self.assertNotIn('map:vod', patched)
            self.assertEqual(json.loads((root / 'sr.json').read_text()), store, 'the bundle is left alone')
            self.assertEqual(profile['token_mode'], 'bff-kvs')
            keys = json.loads(Path(profile['secret_store']).read_text())
            self.assertEqual(set(keys), {'front', 'sid', 'frontauth'})
            self.assertEqual(keys['frontauth'], keys['front'])
            self.assertIn('keys generated', note)

    def test_sr_overrides_need_a_delivery_profile(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                scenario.Session(root, root).start({'sr_overrides': {'cfg:vod': {}}})

    def test_exclusion_assertions_prove_geo_stops_before_token_handling(self):
        with self.assertRaises(AssertionError):
            scenario.assert_trace({'timelines': {'fastly': [{'title': 'jwt-recv'}]}},
                                  {'absent_steps': {'fastly': ['jwt-recv']}})
        with self.assertRaises(AssertionError):
            scenario.assert_trace({'reads': [{'key': 'token_config', 'found': True}]},
                                  {'not_contains': {'reads': {'key': 'token_config', 'found': True}}})

    def test_sensitive_query_without_question_mark_and_overrides_are_redacted(self):
        cleaned = scenario.public_trace({'input': {'query': 'srtoken=private&x=1',
                                        'overrides': {'custom': 'private'}}})
        self.assertNotIn('private', json.dumps(cleaned))

    def test_failed_assertion_never_exports_a_gif(self):
        data = {'name': 'fail', 'steps': [{'start': {}}, {'request': {'path': '/a'}},
                                        {'assert': {'equals': {'status': 403}}}]}
        with tempfile.TemporaryDirectory() as root, patch.object(scenario, 'Session') as Session, \
                patch.object(scenario, 'Recording') as Recording:
            Session.return_value.start.return_value = {}
            Session.return_value.api.return_value = {'status': 200}
            with self.assertRaises(AssertionError):
                scenario.execute(data, root, root, gif='failed.gif')
            Recording.return_value.save.assert_not_called()
            Recording.return_value.close.assert_called_once()
            Session.return_value.stop.assert_called_once()
            self.assertFalse(json.loads(Path(root, 'report.json').read_text())['passed'])

    def test_gif_contains_each_selected_frame_and_requested_duration(self):
        from PIL import Image
        recording = object.__new__(scenario.Recording)
        recording.frames = [Image.new('RGB', (20, 20), color) for color in ('red', 'blue')]
        recording.durations = [1000, 2000]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, 'test.gif')
            recording.save(path)
            with Image.open(path) as image:
                self.assertEqual(image.n_frames, 2)
                self.assertEqual(image.info['loop'], 0)
                self.assertEqual(image.info['duration'], 1000)
                image.seek(1)
                self.assertEqual(image.info['duration'], 2000)

    def test_unknown_action_and_fields_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, 'case.yaml')
            for step in ({'shell': {'run': 'anything'}}, {'start': {'unexpected': True}}):
                path.write_text(json.dumps({'version': 1, 'name': 'test', 'steps': [step]}))
                with self.assertRaises(ValueError):
                    scenario.load_scenario(path)

    def test_capture_expansion_preserves_types(self):
        self.assertEqual(scenario.expand('${cache}', {'cache': ['path', 'query']}), ['path', 'query'])
        with self.assertRaises(ValueError):
            scenario.expand('${missing}', {})

    def test_missing_and_wrong_assertions_fail(self):
        for args in ({'equals': {'status': 403}}, {'equals': {'missing': None}},
                     {'contains': {'name': 'other'}}):
            with self.assertRaises((AssertionError, ValueError)):
                scenario.assert_trace({'status': 200, 'name': 'test'}, args)

    def test_named_step_must_be_unambiguous(self):
        step = {'hop': 'cloudfront', 'part': 'cache', 'env': {'cache_key': ['a']}}
        trace = {'chosen': 'cloudfront', 'timelines': {'cloudfront': [step, step]}}
        with self.assertRaises(ValueError):
            scenario.select_step(trace, {'hop': 'cloudfront', 'part': 'cache'})
        self.assertEqual(scenario.select_step(trace, {'hop': 'cloudfront', 'part': 'cache', 'occurrence': 1})[1], 1)

    def test_export_redacts_headers_claims_bodies_tokens(self):
        trace = {'env': {'headers': {'authorization': 'secret', 'x-private': 'secret', 'host': 'edge'},
                         'body': 'secret', 'url': '/a?srtoken=secret'},
                 'sid': {'claims': {'deviceid': 'secret'}}, 'code': 'secret'}
        cleaned = scenario.public_trace(trace)
        self.assertNotIn('secret', json.dumps(cleaned))
        self.assertEqual(cleaned['env']['headers']['host'], 'edge')

    def test_runner_restarts_without_inherited_request_and_stops_on_failure(self):
        data = {'name': 'test', 'steps': [{'start': {}}, {'request': {'path': '/a'}},
                                        {'restart': {}}, {'replay': {}}]}
        with tempfile.TemporaryDirectory() as root, patch.object(scenario, 'Session') as Session:
            Session.return_value.start.return_value = {}
            Session.return_value.api.return_value = {'status': 200}
            with self.assertRaisesRegex(ValueError, 'replay needs a request'):
                scenario.execute(data, root, root)
            Session.return_value.stop.assert_called_once()
            self.assertFalse(json.loads(Path(root, 'report.json').read_text())['passed'])

    def test_replay_assert_capture_and_report(self):
        trace = {'chosen': 'cloudfront', 'timelines': {'cloudfront': [
            {'hop': 'cloudfront', 'part': 'cache', 'env': {'cache_key': ['a']}}]},
                 'outcome': {'cloudfront': {'status': 200}}}
        data = {'name': 'test', 'steps': [{'start': {}}, {'request': {'path': '/a', 'query': {'x': '1'}}},
            {'inspect': {'hop': 'cloudfront', 'part': 'cache', 'capture': {'key': 'env.cache_key'}}},
            {'replay': {'query': {'x': '2'}, 'delay': 1}},
            {'inspect': {'hop': 'cloudfront', 'part': 'cache', 'expect': {'env.cache_key': '${key}'}}},
            {'assert': {'equals': {'outcome.cloudfront.status': 200}}}]}
        with tempfile.TemporaryDirectory() as root, patch.object(scenario, 'Session') as Session:
            Session.return_value.start.return_value = {}
            Session.return_value.api.return_value = trace
            report = scenario.execute(data, root, root)
            self.assertTrue(report['passed'])
            self.assertEqual(Session.return_value.api.call_args.args[1]['query2'], 'x=2')


if __name__ == '__main__':
    unittest.main()
