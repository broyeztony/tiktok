"""Profile changes must never mix snapshots, key paths or replay state between tenants."""
import json
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(__file__))
import server
import autoconfig


def fake_engine(failed=None):
    engine = Mock(real=False, failed=failed)
    engine.ready = threading.Event()
    engine.ready.set()
    engine.meta.return_value = {'ready': not failed, 'failed': failed, 'presets': []}
    return engine


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.original = server.capture_delivery()
        self.addCleanup(server.apply_delivery, self.original)
        self.engine = fake_engine()
        self.controller = server.ProfileController(self.engine)
        self.controller.active_id = 'old'
        self.profile = {'name': 'New tenant', 'vcl': '/new.vcl', 'sr_config': '/new.json',
                        'edge_snapshot': '/edge', 'middle_snapshot': '/middle', 'secret_store': '/new-keys.json'}

    def test_missing_or_unknown_profile_leaves_running_engine_untouched(self):
        with patch.object(self.controller, 'profiles', return_value={'profiles': [
                {'id': 'new', 'available': False, 'setup': 'tiktok autoconfig --profile new'}]}):
            for name in ('new', '../private-profile.json'):
                with self.assertRaises(ValueError):
                    self.controller.select(name)
        self.engine.stop.assert_not_called()

    def test_switch_loads_complete_bundle_and_drops_code_overlays(self):
        replacement = fake_engine()
        with patch.object(self.controller, 'profiles', return_value={'profiles': [{'id': 'new', 'available': True}]}), \
                patch.object(autoconfig, 'selected_profile', return_value='/profile.json'), \
                patch.object(server.delivery, 'load_profile', return_value=self.profile), \
                patch.object(server, 'Engine', return_value=replacement):
            result = self.controller.select('new')
        self.assertEqual(result['profile_id'], 'new')
        self.assertEqual(server.VCL_FILE, '/new.vcl')
        self.assertEqual(server.CF_SNAPSHOT, '/edge')
        self.assertEqual(os.environ['SECRET_STORE'], '/new-keys.json')
        self.assertIsNone(server.CF_FUNCTION)
        self.assertEqual(server.OVERLAYS, {'edge': None, 'middle': None})
        self.engine.stop.assert_called_once()
        replacement.boot.assert_called_once()

    def test_failed_startup_restores_previous_configuration(self):
        failed, restored = fake_engine('broken'), fake_engine()
        before = server.capture_delivery()
        with patch.object(self.controller, 'profiles', return_value={'profiles': [{'id': 'new', 'available': True}]}), \
                patch.object(autoconfig, 'selected_profile', return_value='/profile.json'), \
                patch.object(server.delivery, 'load_profile', return_value=self.profile), \
                patch.object(server, 'Engine', side_effect=[failed, restored]):
            with self.assertRaisesRegex(ValueError, 'previous configuration restored'):
                self.controller.select('new')
        self.assertEqual(server.capture_delivery(), before)
        self.assertEqual(self.controller.active_id, 'old')
        self.assertIs(self.controller.engine, restored)
        failed.stop.assert_called_once()

    def test_stale_browser_cannot_trace_or_replay_against_another_profile(self):
        for method in ('trace', 'replay'):
            with self.assertRaisesRegex(ValueError, 'another tab'):
                getattr(self.controller, method)({'path': '/a', 'profile_id': 'other'})
            getattr(self.engine, method).assert_not_called()

    def test_cached_minter_key_paths_follow_profile_and_reset_for_legacy(self):
        minter = SimpleNamespace(SECRET_STORE='/old', bff=SimpleNamespace(SECRET_STORE='/old'))
        config = dict(self.original, secrets='/new')
        with patch.dict(sys.modules, {'e2e_test': minter}):
            server.apply_delivery(config)
            self.assertEqual(minter.SECRET_STORE, '/new')
            self.assertEqual(minter.bff.SECRET_STORE, '/new')
            server.apply_delivery(dict(config, secrets=None))
            self.assertEqual(minter.bff.SECRET_STORE, os.path.join(server.FIXTURES, 'secret_store.json'))

    def test_profile_listing_does_not_expose_bundle_paths_or_keys(self):
        with patch.object(autoconfig, 'read_json', return_value={'profiles': {'new': {'name': 'New tenant'}}}), \
                patch.object(autoconfig, 'selected_profile', return_value='/private/profile.json'), \
                patch.object(server.delivery, 'load_profile', return_value={'secret_store': '/private/keys.json'}):
            result = self.controller.profiles()
        self.assertNotIn('/private', json.dumps(result))
        self.assertTrue(result['profiles'][0]['available'])

    def test_engine_stop_releases_stub_port(self):
        engine = server.Engine(real=False)
        stub = Mock()
        engine.stub = stub
        engine.stop()
        stub.server.shutdown.assert_called_once()
        stub.server.server_close.assert_called_once()
        self.assertIsNone(engine.stub)


if __name__ == '__main__':
    unittest.main()
