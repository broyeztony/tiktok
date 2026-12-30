import unittest

from tiktok.matrix import gap


class GapTests(unittest.TestCase):
    def test_names_compare_without_their_environment(self):
        self.assertEqual(gap.neutral('edge-cf-m6web.live.staging.6cloud.fr'), 'edge-cf-m6web.live.6cloud.fr')
        self.assertEqual(gap.neutral('cdn-video-live-middle-6play-edge-func-staging'), gap.neutral('cdn-video-live-middle-6play-edge-func-prod'))
        self.assertEqual(gap.neutral('http3-quic-v1-tDnpwLASrjWga8Ihz1p3d-recv-recv'), 'http3-quic-v1-recv-recv')

    def test_compare_lists_what_the_target_lacks_differs_on_or_adds(self):
        staging = {'fastly edge': {'snippet jwt-recv': '6', 'token_config.enabled': 'true', 'protected path (no SID → 403)': '(none)'},
                   'stream-router': {'SID issued for fastly': 'token-sec'}}
        prod = {'fastly edge': {'token_config.enabled': 'true', 'table geoblock': 'present'},
                'stream-router': {'SID issued for fastly': '(none)'}}
        self.assertEqual(gap.compare(staging, prod), [
            ('stream-router', 'SID issued for fastly', 'token-sec', '(none)', 'differs'),
            ('fastly edge', 'snippet jwt-recv', '6', None, 'missing'),
            ('fastly edge', 'table geoblock', None, 'present', 'extra')])      # "(none)" vs absent: no gap

    def test_pairs_include_the_protected_profiles_and_whole_environments(self):
        cat = {k: {'env': 'prod', 'bff_environment': env} for k, env in (
            ('rtlnl-prod-live', 'videoland-prod'), ('rtlnl-prod-live-protected', 'videoland-prod'),
            ('m6web-prod-live', 'rtlmutu-prod'), ('m6web-prod-live-protected', 'rtlmutu-prod'),
            ('m6web-prod-vod', 'rtlmutu-prod'))}
        self.assertEqual(gap.pairs(cat, 'rtlnl-prod-live', 'm6web-prod-live'), ([
            ('rtlnl-prod-live', 'm6web-prod-live'), ('rtlnl-prod-live-protected', 'm6web-prod-live-protected')], []))
        self.assertEqual(gap.pairs(cat, 'videoland-prod', 'rtlmutu-prod'), ([
            ('rtlnl-prod-live', 'm6web-prod-live'), ('rtlnl-prod-live-protected', 'm6web-prod-live-protected')],
            ['m6web-prod-vod']))
        with self.assertRaises(KeyError):
            gap.pairs(cat, 'videoland-prod', 'nope')


if __name__ == '__main__':
    unittest.main()
