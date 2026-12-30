import os
import tempfile
import unittest

from tiktok import catalog

OVERVIEW = [
    ('rtlmutu/m6web', 'live', 'nominal', 'stream-router (compute)', 'stream-router-m6web-live', 'SR1',
     'legacy-sr-m6web.live.6cloud.fr, sr-m6web.live.6cloud.fr, x.edgecompute.app', ''),
    ('rtlmutu/m6web', 'live', 'nominal', 'fastly edge (vcl)', 'video-edge-m6web-live', 'F1', 'edge-fastly-m6web.live.6cloud.fr',
     'Cloudfront=middle-cf-m6web.live.6cloud.fr:443 ssl host=middle-cf-m6web.live.6cloud.fr'),
    ('rtlmutu/m6web', 'live', 'nominal', 'cloudfront edge', 'edge-cf-m6web.live.6cloud.fr', 'E1', 'edge-cf-m6web.live.6cloud.fr', 'middle-cdn'),
    ('rtlmutu/m6web', 'live', 'nominal', 'cloudfront edge', 'protected-edge-cf-m6web.live.6cloud.fr', 'E9',
     'protected-edge-cf-m6web.live.6cloud.fr', 'middle-cdn'),
    ('rtlmutu/m6web', 'live', 'nominal', 'fastly edge (vcl)', 'video-protected-edge-m6web-live', 'F9',
     'protected-edge-fastly-m6web.live.6cloud.fr', 'host=middle-cf-m6web.live.6cloud.fr'),
    ('rtlmutu/m6web', 'live', 'protected', 'cloudfront edge', 'protected-legacy-edge-cf-m6web.live.6cloud.fr', 'E8',
     'protected-legacy-edge-cf-m6web.live.6cloud.fr', 'middle-cdn'),
    ('rtlmutu/m6web', 'live', 'protected', 'fastly edge (vcl)', 'video-protected-legacy-edge-m6web-live', 'F8',
     'protected-legacy-edge-fastly-m6web.live.6cloud.fr', 'host=middle-cf-m6web.live.6cloud.fr'),
    ('rtlmutu/m6web', 'live', 'nominal', 'cloudfront middle', 'middle-cf-m6web.live.6cloud.fr', 'M2', 'middle-cf-m6web.live.6cloud.fr', ''),
    ('rtlmutu/m6web', 'live', 'legacy', 'cloudfront edge', 'legacy-edge-cf-m6web.live.6cloud.fr', 'E2', 'legacy-edge-cf-m6web.live.6cloud.fr', ''),
    ('rtlmutu/m6web', 'live', 'legacy', 'fastly edge (vcl)', 'video-legacy-edge-m6web-live', 'F2',
     'legacy-edge-fastly-m6web.live.6cloud.fr', 'host=legacy-edge-cf-m6web.live.6cloud.fr'),
    ('rtlmutu/m6web', 'live', 'legacy', 'stream-router proxylegacy (vcl)', 'p', 'P1', 'proxylegacy-sr-m6web.live.6cloud.fr', ''),
    ('rtlde/rtlb2b', 'live', 'nominal', 'stream-router (compute)', 'stream-router-rtlb2b-live', 'SR2', 'sr.live.rtlb2b.bedrock.tech', ''),
]


class CatalogTests(unittest.TestCase):
    def test_profiles_come_from_the_inventory_and_keep_what_a_human_chose(self):
        with tempfile.TemporaryDirectory() as inv:
            os.mkdir(os.path.join(inv, 'prod'))
            with open(os.path.join(inv, 'overview_prod.tsv'), 'w') as f:
                f.write('tenant\tservice\ttier\tkind\tdistribution\tid\thostnames\tto_origin\n')
                f.writelines('\t'.join(r) + '\n' for r in OVERVIEW)
            with open(os.path.join(inv, 'prod', 'stream-router.tsv'), 'w') as f:
                f.write('tenant\tservice\tconfig_store\nrtlmutu/m6web\tlive\tstream_router_m6web_prod_live_config (ST1)\n')
            current = {'profiles': {'m6web-prod-live': {'name': 'M6 web prod live', 'tenant': 'm6web', 'service': 'live',
                                                         'env': 'prod', 'fastly_service': 'OLD', 'material': {'DASH live': '/x.mpd'},
                                                         'cloudfront_middle': 'M1'}}}
            new, changes = catalog.sync(current, inv, envs=('prod',))
        m6 = new['profiles']['m6web-prod-live']
        self.assertEqual((m6['fastly_service'], m6['stream_router_store'], m6['legacy_cloudfront_edge'], m6['proxylegacy_service']),
                         ('F1', 'ST1', 'E2', 'P1'))
        self.assertEqual(m6['material'], {'DASH live': '/x.mpd'})                      # kept
        self.assertIn('~ m6web-prod-live.cloudfront_middle: M1 -> M2', changes)       # from the inventory
        self.assertEqual(m6['entry_points'], {'legacy-sr-m6web.live.6cloud.fr': 'direct', 'sr-m6web.live.6cloud.fr': 'direct',
                                              'proxylegacy-sr-m6web.live.6cloud.fr': 'proxylegacy'})
        self.assertEqual(m6['legacy_hosts'], {'fastly': 'legacy-edge-fastly-m6web.live.6cloud.fr',
                                              'cloudfront': 'legacy-edge-cf-m6web.live.6cloud.fr'})
        self.assertEqual(m6['request_hosts'], ['sr-m6web.live.6cloud.fr', 'edge-cf-m6web.live.6cloud.fr', 'edge-fastly-m6web.live.6cloud.fr'])
        self.assertEqual(m6['cloudfront_edge'], 'E1')                  # the protected copy (E9, F9) never takes its place
        self.assertIn('~ m6web-prod-live.fastly_service: OLD -> F1', changes)
        self.assertNotIn('rtlb2b-prod-live', new['profiles'])          # no edges: nothing to trace
        prot = new['profiles']['m6web-prod-live-protected']            # the protected pair, a profile of its own
        self.assertEqual((prot['tier'], prot['fastly_service'], prot['cloudfront_edge'], prot['material']),
                         ('protected', 'F9', 'E9', {'DASH live': '/x.mpd'}))
        self.assertEqual(prot['request_hosts'], ['sr-m6web.live.6cloud.fr', 'protected-edge-cf-m6web.live.6cloud.fr',
                                                 'protected-edge-fastly-m6web.live.6cloud.fr'])
        self.assertEqual((prot['stream_router_store'], prot['cloudfront_middle']), ('ST1', 'M2'))
        self.assertEqual((prot['legacy_fastly_service'], prot['legacy_cloudfront_edge'], prot['legacy_hosts']),
                         ('F8', 'E8', {'fastly': 'protected-legacy-edge-fastly-m6web.live.6cloud.fr',
                                       'cloudfront': 'protected-legacy-edge-cf-m6web.live.6cloud.fr'}))
        self.assertEqual(m6['legacy_cloudfront_edge'], 'E2')          # the nominal profile keeps its legacy pair
        self.assertIn('+ m6web-prod-live-protected', changes)


if __name__ == '__main__':
    unittest.main()
