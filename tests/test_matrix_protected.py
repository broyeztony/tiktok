import json
import unittest

from tiktok.matrix import protected

NOMINAL = {'fastly': 'edge-fastly.live.videoland.bedrock.tech', 'cloudfront': 'edge-cf.live.videoland.bedrock.tech',
           'legacy_fastly': 'legacy-edge-fastly.live.videoland.bedrock.tech',
           'legacy_cloudfront': 'legacy-edge-cf.live.videoland.bedrock.tech'}
PROTECTED = {role: f'protected-{host}' for role, host in NOMINAL.items()}


def store():
    return {
        'cfg:cdnHosts': json.dumps({
            'edge-cf-live': {'host': NOMINAL['cloudfront'], 'enabled': True},
            'edge-fastly-live': {'host': NOMINAL['fastly'], 'enabled': True},
            'legacy-edge-cf-live': {'host': NOMINAL['legacy_cloudfront'], 'enabled': True},
            'legacy-origin-live': {'host': 'legacy-origin.live.videoland.bedrock.tech', 'enabled': True}}),
        'cfg:live': json.dumps({'tokensConfig': {'mode': 'disabled', 'sources': []}, 'sidConfigs': {}, 'cdnPools': {'default': {
            'hosts': [{'cdnHost': 'edge-cf-live', 'weight': 1}, {'cdnHost': 'edge-fastly-live', 'weight': 1}],
            'legacyHosts': [{'cdnHost': 'legacy-edge-cf-live', 'weight': 1}, {'cdnHost': 'legacy-origin-live', 'weight': 1}]}}}),
    }


class RouteTests(unittest.TestCase):
    def test_protected_side_moves_hosts_and_legacy_hosts_to_twins_with_a_sid(self):
        before = store()
        out = protected.route(before, 'live', NOMINAL, PROTECTED)
        hosts, cfg = json.loads(out['cfg:cdnHosts']), json.loads(out['cfg:live'])
        self.assertEqual(hosts['protected-edge-cf-live'], {'host': PROTECTED['cloudfront'], 'enabled': True, 'sid': 'sid-protected'})
        self.assertEqual(hosts['protected-legacy-edge-cf-live']['host'], PROTECTED['legacy_cloudfront'])
        self.assertNotIn('sid', hosts['edge-cf-live'])                       # the nominal hosts stay without SID
        pool = cfg['cdnPools']['default']
        self.assertEqual([h['cdnHost'] for h in pool['hosts']], ['protected-edge-cf-live', 'protected-edge-fastly-live'])
        # a legacy host with no protected twin (an origin) stays where it is
        self.assertEqual([h['cdnHost'] for h in pool['legacyHosts']], ['protected-legacy-edge-cf-live', 'legacy-origin-live'])
        self.assertEqual(cfg['sidConfigs']['sid-protected']['keyRefs'], ['sid_key_bedrock_v1', 'sid_key_bedrock_v2'])
        self.assertEqual(cfg['tokensConfig']['mode'], 'strict')
        self.assertEqual(cfg['tokensConfig']['sources'][0]['extract'], {'from': 'query', 'name': 'srtoken'})
        self.assertEqual(json.loads(before['cfg:live'])['sidConfigs'], {})  # the input is not modified

    def test_nominal_side_declares_the_twins_and_keeps_the_pools(self):
        out = protected.route(store(), 'live', NOMINAL, PROTECTED, move=False)
        hosts, cfg = json.loads(out['cfg:cdnHosts']), json.loads(out['cfg:live'])
        self.assertIn('protected-edge-fastly-live', hosts)
        pool = cfg['cdnPools']['default']
        self.assertEqual([h['cdnHost'] for h in pool['hosts']], ['edge-cf-live', 'edge-fastly-live'])
        self.assertEqual([h['cdnHost'] for h in pool['legacyHosts']], ['legacy-edge-cf-live', 'legacy-origin-live'])
        self.assertEqual(cfg['tokensConfig']['mode'], 'strict')            # one tokensConfig for every pool


if __name__ == '__main__':
    unittest.main()
