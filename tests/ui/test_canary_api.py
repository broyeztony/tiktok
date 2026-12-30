from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest import mock

from tiktok.ui import canary_api

C = canary_api.CANARIES['videoland-prod-live']
NORMAL = {'edge-cf-live': 1, 'edge-fastly-live': 1}
PROTECTED = {h: 'sid-protected' for h in ('protected-edge-cf-live', 'protected-edge-fastly-live',
                                          'protected-legacy-edge-cf-live', 'protected-legacy-edge-fastly-live')}
PAIRS = ('cloudfront', 'fastly', 'cloudfront-legacy', 'fastly-legacy')
legacy_of = lambda w: {h.replace('protected-edge', 'protected-legacy-edge').replace('edge-', 'legacy-edge-', h.startswith('edge-')): v
                       for h, v in w.items()}


def sample(weights=NORMAL, sid_hosts=None, sid_configs=('sid-protected',), checks=(True, True), no_sid=None,
           match_order=('default',), probes=None, traffic=None, routes=None, qps=(), legacy_weights=None):
    """A sample as collect() writes it. checks / no_sid: per pair of PAIRS (2 values: the legacy pairs copy them);
    no_sid = what each protected edge answers without a SID (default: as the switch). legacy_weights: as weights."""
    checks = tuple(checks) * (2 if len(checks) == 2 else 1)
    no_sid = tuple(no_sid) * (2 if len(no_sid) == 2 else 1) if no_sid else tuple(403 if c else 200 for c in checks)
    pr = {'default': {'status': 302, 'host': 'edge-cf.live.videoland.bedrock.tech', 'sid': False}}
    pr.update({f'no-sid:{n}': {'status': v} for n, v in zip(PAIRS, no_sid)})
    pr.update(probes or {})
    return {'at': '2026-11-26T10:00:00+00:00', 'canary': 'videoland-prod-live',
            'sr': {'weights': dict(weights), 'legacy_weights': legacy_weights or legacy_of(weights),
                   'sid_hosts': dict(sid_hosts or {}), 'sid_configs': list(sid_configs),
                   'query_param_sets': list(qps), 'routes': routes or {'default': None},
                   'match_order': list(match_order), 'tokens_mode': 'disabled'},
            'switch': {n: {'enabled': v} for n, v in zip(PAIRS, checks)},
            'probes': pr, 'traffic': traffic or {}}


def traffic(p_req, p_rate, n_req, n_rate, label='403'):
    side = lambda r, rate: {'requests': r, 'rate_403': rate, 'rate_5xx': 0.0}
    return {'protected': side(p_req, p_rate), 'normal': side(n_req, n_rate), 'rate_label': label}


def stops(j):
    return [a['text'] for a in j['alerts'] if a['level'] == 'stop']


class PhaseTests(unittest.TestCase):
    def test_phases_follow_the_plan(self):
        canary = {'edge-cf-live': 99, 'edge-fastly-live': 99, 'protected-edge-cf-live': 1, 'protected-edge-fastly-live': 1}
        ramp = {'edge-cf-live': 75, 'edge-fastly-live': 75, 'protected-edge-cf-live': 25, 'protected-edge-fastly-live': 25}
        cases = [('0 ·', sample()), ('1 ·', sample(checks=(False, False))),
                 ('2-3a ·', sample(sid_hosts=PROTECTED, checks=(False, False))),
                 ('3b ·', sample(sid_hosts=PROTECTED)),
                 ('4 ·', sample(weights=canary, sid_hosts=PROTECTED, checks=(False, False))),
                 ('5 ·', sample(weights=canary, sid_hosts=PROTECTED)),
                 ('6 · ramp-up 25 %', sample(weights=ramp, sid_hosts=PROTECTED))]
        for want, s in cases:
            with self.subTest(want):
                j = canary_api.judge(s, C)
                self.assertTrue(j['phase'].startswith(want), j['phase'])
                self.assertEqual(stops(j), [])
        self.assertEqual(canary_api.judge(cases[4][1], C)['share_configured'], 1.0)

    def test_srtoken_mode_at_100_percent_is_phase_7(self):
        full = {'edge-cf-live': 0, 'edge-fastly-live': 0, 'protected-edge-cf-live': 100, 'protected-edge-fastly-live': 100}
        s = sample(weights=full, sid_hosts=PROTECTED)
        self.assertTrue(canary_api.judge(s, C)['phase'].startswith('6 · ramp-up 100 %'))
        for mode, want in [('optional', '7b ·'), ('strict', '7c ·')]:
            s['sr'].update(tokens_mode=mode, tokens_sources=1)
            j = canary_api.judge(s, C)
            self.assertTrue(j['phase'].startswith(want), j['phase'])
            self.assertEqual(stops(j), [])
        s['sr']['tokens_sources'] = 0
        self.assertIn('no enabled source', ' '.join(stops(canary_api.judge(s, C))))

    def test_edges_that_disagree_are_mixed(self):
        self.assertTrue(canary_api.judge(sample(checks=(True, False)), C)['phase'].startswith('mixed'))

    def test_unreadable_switch_is_unknown_not_off(self):
        s = sample()
        s['switch']['cloudfront'] = {'error': 'AccessDenied'}
        j = canary_api.judge(s, C)
        self.assertTrue(j['phase'].startswith('unknown'))
        self.assertTrue(any('cannot read' in a['text'] for a in j['alerts']))


class TrapTests(unittest.TestCase):
    def test_sid_without_sid_config_stops(self):
        j = canary_api.judge(sample(sid_hosts=PROTECTED, sid_configs=()), C)
        self.assertTrue(any('not in sidConfigs' in t for t in stops(j)))

    def test_traffic_on_protected_edges_without_sid_stops(self):
        j = canary_api.judge(sample(weights={'edge-cf-live': 99, 'protected-edge-cf-live': 1}), C)
        self.assertTrue(any('every one of them gets a 403' in t for t in stops(j)))

    def test_missing_query_param_set_stops(self):
        j = canary_api.judge(sample(routes={'default': 'srtoken'}), C)
        self.assertTrue(any('invalid_query_param_set' in t for t in stops(j)))
        self.assertEqual(stops(canary_api.judge(sample(routes={'default': 'srtoken'}, qps=('srtoken',)), C)), [])

    def test_switch_on_but_edge_serves_stops(self):
        j = canary_api.judge(sample(no_sid=(403, 200)), C)
        self.assertTrue(any('protected-edge-fastly' in t and 'answers 200' in t for t in stops(j)))

    def test_test_route_without_sid_stops(self):
        s = sample(sid_hosts=PROTECTED, checks=(False, False), match_order=('canary-cf', 'canary-fastly', 'default'),
                   probes={'canary-cf': {'status': 302, 'sid': False}, 'canary-fastly': {'status': 302, 'sid': True,
                                                                                       'edge_status': 403}})
        self.assertEqual(len(stops(canary_api.judge(s, C))), 2)


class TrafficTests(unittest.TestCase):
    def test_403_delta_above_threshold_stops_only_with_enough_requests(self):
        hot = sample(traffic={'fastly': traffic(1000, 2.0, 99000, 1.0), 'cloudfront': traffic(1000, 1.2, 99000, 1.0, '4xx')})
        j = canary_api.judge(hot, C)
        self.assertEqual(j['cdn']['fastly']['delta_403'], 1.0)
        self.assertEqual(j['cdn']['fastly']['share_observed'], 1.0)
        self.assertEqual([t for t in stops(j)], [t for t in stops(j) if 'protected-edge-fastly' in t])
        self.assertEqual(len(stops(j)), 1)
        quiet = sample(traffic={'fastly': traffic(50, 10.0, 99000, 1.0)})
        self.assertEqual(stops(canary_api.judge(quiet, C)), [])

    def test_edges_have_one_row_each(self):
        s = sample(weights={'edge-cf-live': 99, 'edge-fastly-live': 99, 'protected-edge-cf-live': 1,
                            'protected-edge-fastly-live': 1}, sid_hosts=PROTECTED,
                   traffic={'fastly': traffic(1000, 2.0, 99000, 1.0), 'cloudfront': {'error': 'AccessDenied'}})
        e = canary_api.judge(s, C)['edges']
        self.assertEqual(e['fastly']['protected'], {
            'host': 'protected-edge-fastly.live.videoland.bedrock.tech', 'label': '403', 'sid': True, 'weight': 1,
            'switch': True, 'requests': 1000, 'rate_403': 2.0, 'rate_5xx': 0.0, 'share': 1.0})
        self.assertEqual((e['fastly']['normal']['sid'], e['fastly']['normal']['share'], e['fastly']['normal']['switch']),
                         (False, 99.0, None))
        self.assertIsNone(e['cloudfront']['protected']['requests'])
        self.assertIsNone(canary_api.judge(dict(s, sr={'error': 'x'}), C)['edges']['fastly']['protected']['weight'])

    def test_unexpected_share_warns(self):
        s = sample(weights={'edge-cf-live': 99, 'edge-fastly-live': 99, 'protected-edge-cf-live': 1,
                            'protected-edge-fastly-live': 1}, sid_hosts=PROTECTED,
                   traffic={'cloudfront': traffic(20000, 0, 80000, 0, '4xx')})
        self.assertTrue(any('20.0 % of the requests' in a['text'] for a in canary_api.judge(s, C)['alerts']))


class LegacyTests(unittest.TestCase):
    def test_pool_lists_with_different_shares_warn(self):
        canary = {'edge-cf-live': 99, 'edge-fastly-live': 99, 'protected-edge-cf-live': 1, 'protected-edge-fastly-live': 1}
        j = canary_api.judge(sample(weights=canary, sid_hosts=PROTECTED, legacy_weights={'legacy-edge-cf-live': 1}), C)
        self.assertEqual((j['share_configured'], j['share_configured_legacy']), (1.0, 0.0))
        self.assertTrue(any('default.legacyHosts 0 %' in a['text'] for a in j['alerts']))
        self.assertEqual(canary_api.judge(sample(weights=canary, sid_hosts=PROTECTED), C)['share_configured_legacy'], 1.0)

    def test_canary_on_the_mobile_pool_only(self):
        """videoland prod 2026-12-10: 99/1 on the pool of the route mobile, default 100/0: the screen read 0 %."""
        h = lambda **w: [{'cdnHost': k.replace('_', '-'), 'weight': v} for k, v in w.items()]
        cfg = {'cdnPools': {
            'mobile': {'hosts': h(edge_cf_live=99, edge_fastly_live=99, protected_edge_cf_live=1, protected_edge_fastly_live=1),
                       'legacyHosts': h(legacy_edge_cf_live=1)},
            'default': {'hosts': h(edge_cf_live=100, protected_edge_cf_live=0)}, 'test-protected-cf': {'hosts': h(protected_edge_cf_live=1)}}}
        routing = {'routings': {'mobile': {'use': {'cdnPool': 'mobile'}}, 'default': {'cdnPool': 'default'},
                                'canary-cf': {'use': {'cdnPool': 'test-protected-cf'}},
                                'cloudflare-asn': {'use': {'cdnPool': 'test-protected-cf'}}}}
        items = {'cfg:live': cfg, 'cfg:cdnHosts': {}, 'routing:live': routing}
        with mock.patch.object(canary_api, '_fastly', lambda path, key: {'item_value': json.dumps(items[path.rsplit('/', 1)[1]])}):
            sr = canary_api.sr_config(C)
        self.assertEqual((sr['pool'], sr['pool_shares']), ('mobile', {'default': 0.0, 'mobile': 1.0}))
        j = canary_api.judge(dict(sample(sid_hosts=PROTECTED), sr=dict(sample()['sr'], **dict(sr, sid_hosts=PROTECTED))), C)
        self.assertEqual((j['share_configured'], j['share_configured_legacy']), (1.0, 0.0))
        self.assertTrue(any('viewer pools differ (default 0 %, mobile 1 %)' in a['text'] for a in j['alerts']))
        self.assertTrue(any('mobile.legacyHosts 0 %' in a['text'] for a in j['alerts']))

    def test_one_legacy_switch_off_is_mixed(self):
        self.assertIn('fastly-legacy off', canary_api.judge(sample(checks=(True, True, True, False)), C)['phase'])

    def test_proxylegacy_answering_unlike_legacy_sr_stops(self):
        row = lambda host: {'status': 302, 'host': host, 'sid': False}
        same = sample(probes={'legacy-sr:default': row('legacy-edge-cf.x'), 'proxylegacy-sr:default': row('legacy-edge-cf.x')})
        self.assertEqual(stops(canary_api.judge(same, C)), [])
        moved = sample(probes={'legacy-sr:default': row('legacy-edge-cf.x'), 'proxylegacy-sr:default': row('legacy-edge-fastly.x')})
        self.assertTrue(any('proxy changes the request' in t for t in stops(canary_api.judge(moved, C))))

    def test_legacy_test_route_to_a_normal_protected_edge_stops(self):
        ok = {'status': 302, 'sid': True, 'edge_status': 200}
        probes = {'canary-cf': dict(ok, host='protected-edge-cf.live.videoland.bedrock.tech'),
                  'legacy-sr:canary-cf': dict(ok, host='protected-edge-cf.live.videoland.bedrock.tech')}
        s = sample(sid_hosts=PROTECTED, checks=(False, False), match_order=('canary-cf', 'default'), probes=probes)
        self.assertEqual(stops(canary_api.judge(s, C)),
                         ['legacy-sr ?platform=canary-cf: the 302 goes to protected-edge-cf.live.videoland.bedrock.tech, '
                          'not protected-legacy-edge-cf.live.videoland.bedrock.tech'])

    def test_cloudfront_edges_on_different_kvs_warn(self):
        s = sample()
        s['switch']['cloudfront']['kvs'], s['switch']['cloudfront-legacy']['kvs'] = 'a', 'b'
        self.assertTrue(any('different KVS' in a['text'] for a in canary_api.judge(s, C)['alerts']))


class HelperTests(unittest.TestCase):
    def test_sid_of_reads_the_first_path_segment(self):
        self.assertEqual(canary_api.sid_of('https://h/a.b.c/out/v1/x.m3u8'), 'a.b.c')
        self.assertIsNone(canary_api.sid_of('https://h/out/v1/x.m3u8'))
        self.assertIsNone(canary_api.sid_of(None))

    def test_sample_appends_and_reuses_a_fresh_one(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(canary_api, 'collect',
                                                                     side_effect=lambda name: dict(sample(), at=_now())) as col:
            first = canary_api.sample(d, 'videoland-prod-live')
            again = canary_api.sample(d, 'videoland-prod-live')
            self.assertEqual(col.call_count, 1)
            self.assertEqual(first, again)
            canary_api.sample(d, 'videoland-prod-live', force=True)
            with open(os.path.join(d, 'videoland-prod-live.jsonl')) as f:
                self.assertEqual(len([json.loads(x) for x in f]), 2)
            payload = canary_api.screen(d, 'videoland-prod-live')
            self.assertEqual(len(payload['points']), 2)
            self.assertTrue(payload['points'][0]['phase'].startswith('0 ·'))

    def test_profiles_override_the_fallback(self):
        old = lambda cdn, pool: {'cdn': cdn, 'pool': pool, **{s: {'host': 'old', 'id': 'old'} for s in ('protected', 'normal')}}
        canaries = {'x': {'profiles': {'protected': 'p', 'normal': 'missing'}, 'pairs': {
            'cloudfront': old('cloudfront', 'hosts'), 'fastly': old('fastly', 'hosts'),
            'fastly-legacy': old('fastly', 'legacyHosts')}}}
        with tempfile.NamedTemporaryFile('w', suffix='.json') as f:
            json.dump({'profiles': {'p': {'cloudfront_edge': 'E1', 'fastly_service': 'F1', 'legacy_fastly_service': 'FL',
                                          'hosts': {'cloudfront': 'cf.h', 'fastly': 'fa.h'},
                                          'legacy_hosts': {'fastly': 'legacy-fa.h'}}}}, f)
            f.flush()
            canary_api._from_profiles(canaries, f.name)
        pairs = canaries['x']['pairs']
        self.assertEqual((pairs['cloudfront']['protected']['id'], pairs['fastly']['protected']['host']), ('E1', 'fa.h'))
        self.assertEqual((pairs['fastly-legacy']['protected']['id'], pairs['fastly-legacy']['protected']['host']),
                         ('FL', 'legacy-fa.h'))
        self.assertEqual(pairs['fastly']['normal'], {'host': 'old', 'id': 'old'})

    def test_live_profiles_match_the_fallback(self):
        """The catalogue and the hard-coded values agree (both checked against AWS and Fastly on 2026-11-26)."""
        got = {n: {s: (p[s]['host'], p[s]['id'], p[s].get('source')) for s in ('protected', 'normal')}
               for n, p in C['pairs'].items()}
        self.assertEqual(got['fastly-legacy']['protected'][:2], ('protected-legacy-edge-fastly.live.videoland.bedrock.tech',
                                                                 'Fbb3tSkijebQm5kT6wFNCa'))
        self.assertEqual(got['cloudfront-legacy']['normal'][:2], ('legacy-edge-cf.live.videoland.bedrock.tech', 'EZARNNCGYVWL3'))

    def test_staging_canary_uses_the_staging_key(self):
        """videoland-staging-live reads Fastly with FASTLY_API_KEY; prod refuses a prod key equal to the staging key."""
        st = canary_api.CANARIES['videoland-staging-live']
        self.assertEqual((st['fastly_key'], C['fastly_key']), ('FASTLY_API_KEY', 'FASTLY_API_KEY_PROD'))
        self.assertEqual(st['pairs']['fastly-legacy']['protected']['id'], 'hSHO7eSGsmnyGCaxP7pHjQ')
        # staging names its normal cdnHosts by host name (staging plan S.5), prod by '<edge>-live'
        self.assertEqual(st['pairs']['cloudfront']['normal']['cdn_host'], 'edge-cf.live.staging.videoland.bedrock.tech')
        self.assertEqual(C['pairs']['cloudfront']['normal']['cdn_host'], 'edge-cf-live')
        with mock.patch.dict(os.environ, {'FASTLY_API_KEY': 'k', 'FASTLY_API_KEY_PROD': 'k'}), \
                self.assertRaisesRegex(RuntimeError, 'equals the staging key'):
            canary_api._fastly('/x')
        with mock.patch.dict(os.environ, {'FASTLY_API_KEY': ''}), self.assertRaisesRegex(RuntimeError, 'is not set'):
            canary_api._fastly('/x', 'FASTLY_API_KEY')

    def test_a_sample_sends_no_probe(self):
        """A probe each minute adds its own 403 to the protected edge's metrics: only the smoke test probes."""
        with mock.patch.object(canary_api, 'probe') as probe, mock.patch.object(canary_api, '_safe', return_value={'error': 'offline'}):
            s = canary_api.collect('videoland-prod-live')
        probe.assert_not_called()
        self.assertNotIn('probes', s)

    def test_cloudfront_counts_come_from_the_rates(self):
        res = {'MetricDataResults': [
            {'Id': 'req0', 'Timestamps': ['2026-11-27T10:00:00+00:00', '2026-11-27T10:01:00Z'], 'Values': [1000.0, 200.0]},
            {'Id': 'e4x0', 'Timestamps': ['2026-11-27T10:00:00+00:00'], 'Values': [2.5]},
            {'Id': 'e5x0', 'Timestamps': ['2026-11-27T10:01:00+00:00'], 'Values': [50.0]}]}
        with mock.patch.object(canary_api, '_aws', return_value=res):
            (rows,) = canary_api.cloudfront_minutes('p', ['E1'], 0, 60)
        self.assertEqual(sorted((v for _, v in rows), key=lambda v: -v['req']),
                         [{'req': 1000, 'e4': 25, 'e5': 0, 'ok': 975}, {'req': 200, 'e4': 0, 'e5': 100, 'ok': 100}])

    def test_series_bins_each_edge_and_keeps_errors(self):
        now = 1_800_000_000
        minute = lambda t, req, e4: (t, {'req': req, 'e4': e4, 'e5': 0, 'ok': req - e4})
        def fastly(sid, start, end, key):
            if sid == C['pairs']['fastly-legacy']['normal']['id']:
                raise RuntimeError('quota')
            return [minute(start, 10, 1), minute(start + 59, 5, 0), minute(end, 99, 99)]     # end: outside
        cf = lambda profile, ids, start, end: [[minute(end - 60, 7, 7)] for _ in ids]
        with mock.patch.object(canary_api, 'fastly_minutes', side_effect=fastly), \
                mock.patch.object(canary_api, 'cloudfront_minutes', side_effect=cf), \
                mock.patch.object(canary_api, 'log_minutes', side_effect=RuntimeError('offline')):
            out = canary_api.series('videoland-prod-live', 1, now=now)
        self.assertEqual(out['logs']['fastly'], {'error': 'offline'})
        self.assertEqual((out['count'], out['step_min'], out['start'] + 3600), (60, 1, (now - 180) // 60 * 60))
        f = out['edges']['fastly']['protected']
        self.assertEqual((f['req'][0], f['e4'][0], sum(f['req'])), (15, 1, 15))
        self.assertEqual(out['edges']['cloudfront']['normal']['e4'][-1], 7)
        self.assertIn('quota', out['edges']['fastly-legacy']['normal']['error'])
        with self.assertRaises(ValueError):
            canary_api.series('videoland-prod-live', 2)

    def test_smoke_rows_expect_what_the_plan_says(self):
        s = sample(sid_hosts=PROTECTED, match_order=('canary-cf', 'canary-fastly', 'default'))
        host = lambda name: f'{name}.live.videoland.bedrock.tech'
        def probe(c, srtoken=None):
            out = {}
            for entry in c['entries']:
                legacy = '' if entry == 'sr' else 'legacy-'
                for what, h, sid in (('default', f'{legacy}edge-cf', False), ('canary-cf', f'protected-{legacy}edge-cf', True),
                                     ('canary-fastly', f'{legacy}edge-fastly', False)):     # canary-fastly: a wrong host
                    loc = f"https://{host(h)}/{'a.b.c/' if sid else ''}out/v1/x.m3u8"
                    out[canary_api.probe_key(entry, what)] = {'status': 302, 'host': host(h), 'sid': sid, 'edge_status': 200,
                                                              'url': canary_api.sr_url(c, c['entries'][entry], what, srtoken),
                                                              'location': loc}
            out.update({f'no-sid:{n}': {'status': 403} for n in PAIRS})
            return out
        with mock.patch.object(canary_api, 'sample', return_value=s), mock.patch.object(canary_api, 'probe', side_effect=probe):
            got = canary_api.smoke('unused', 'videoland-prod-live', 'h.p')
        rows = {r['request']: r for r in got['rows']}
        self.assertTrue(rows['sr.live.videoland.bedrock.tech default']['ok'])
        self.assertTrue(rows['sr.live.videoland.bedrock.tech ?platform=canary-cf']['ok'])
        self.assertFalse(rows['sr.live.videoland.bedrock.tech ?platform=canary-fastly']['ok'])
        self.assertTrue(rows['protected-edge-cf.live.videoland.bedrock.tech no SID']['ok'])
        self.assertIn('srtoken=h.p', rows['legacy-sr.live.videoland.bedrock.tech default']['curl'])
        self.assertIn("-w '%{http_code}\\n' https://protected-legacy-edge-cf.live.videoland.bedrock.tech/a.b.c/out/v1/x.m3u8",
                      rows['legacy-sr.live.videoland.bedrock.tech ?platform=canary-cf']['curl_edge'])
        self.assertTrue(any(a['text'] == 'sr ?platform=canary-fastly: the 302 has no SID' for a in got['alerts']))

    def test_load_plays_the_lowest_variant_and_the_default_audio(self):
        master = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="a_fr.m3u8",DEFAULT=NO\n#EXT-X-MEDIA:TYPE=AUDIO,URI="a_nl.m3u8",DEFAULT=YES\n'
                  '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=100,BANDWIDTH=2000\nhi.m3u8\n'
                  '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=9000,BANDWIDTH=800\nlo.m3u8\n')
        self.assertEqual(canary_api._master(master, 'https://e/S.I.D/m.m3u8'), ['https://e/S.I.D/lo.m3u8', 'https://e/S.I.D/a_nl.m3u8'])
        self.assertEqual(canary_api._master('#EXTM3U\n#EXTINF:2,\ns.mp4\n', 'https://e/v.m3u8'), ['https://e/v.m3u8'])
        media = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2.56,\ns1.mp4\n#EXTINF:2.4,\ns2.mp4\n'
        self.assertEqual(canary_api._media(media, 'https://e/S.I.D/v.m3u8'),
                         ('https://e/S.I.D/init.mp4', ['https://e/S.I.D/s1.mp4', 'https://e/S.I.D/s2.mp4'], 2.4))

    def test_without_sid_drops_only_the_sid_segment(self):
        self.assertEqual(canary_api._without_sid('https://e/a.b.c/out/v1/s.mp4?x=1'), 'https://e/out/v1/s.mp4?x=1')
        self.assertEqual(canary_api._without_sid('https://e/out/v1/s.mp4'), 'https://e/out/v1/s.mp4')

    def test_load_refuses_prod(self):
        with self.assertRaisesRegex(ValueError, 'prod is read-only'):
            canary_api.load('videoland-prod-live', 1, 1)
        self.assertEqual(canary_api.CANARIES['videoland-staging-live']['env'], 'staging')
        with self.assertRaisesRegex(ValueError, 'from 0 to 100'):
            canary_api.load('videoland-staging-live', 1, 1, no_sid=150)

    def test_unknown_canary_is_refused(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(KeyError):
            canary_api.sample(d, 'nope')


def _now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


if __name__ == '__main__':
    unittest.main()


class AccessLogTests(unittest.TestCase):
    """2026-11-30, phase 4: a scanner (/.env, /mcp, /swagger…) gave the protected CloudFront edge 63 % "4xx" on 260
    requests, a false STOP. The access logs tell its requests from the viewers'."""
    WINDOW = {'from': 1_800_000_000 - 1800, 'to': 1_800_000_000 - 900}

    def setUp(self):
        canary_api._log_cache.clear()

    def test_log_minutes_counts_viewer_paths_per_minute_and_caches(self):
        ctx = {'profile': 'videoland-prod', 'region': 'eu-west-3', 'db': 'db', 'wg': 'primary'}
        rows = [['2026-11-30 14:15', '30', '10', '2', '1', '1'], [None, '0', '0', '0', '0', '0']]
        with mock.patch.object(canary_api, '_athena_ctx', return_value=(ctx, "project = 'h' AND (true)")) as cx, \
                mock.patch.object(canary_api, '_athena_rows', return_value=rows) as run:
            got = canary_api.log_minutes(C, 'protected-edge-cf.live.videoland.bedrock.tech', 'cloudfront', 1)
            again = canary_api.log_minutes(C, 'protected-edge-cf.live.videoland.bedrock.tech', 'cloudfront', 1)
        self.assertEqual(got, [(1_796_048_100.0, {'req': 10, 'e4': 2, 'e5': 1, 'ok': 7, 'e403': 1, 'others': 20})])
        self.assertIs(again, got)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(cx.call_args.args, ('cf', 'videoland', 'prod', 'protected-edge-cf.live.videoland.bedrock.tech', 1))
        query = run.call_args.args[1]
        self.assertIn(f"regexp_like(uri, '{canary_api.VIEWER_PATH}')", query)
        self.assertIn("WHERE project = 'h' AND (true) GROUP BY 1", query)

    def test_viewer_path_matches_live_and_yospace_paths_only(self):
        import re
        match = lambda u: bool(re.match(canary_api.VIEWER_PATH, u))
        self.assertTrue(all(map(match, ['/out/v1/videoland/videoland-rtl4/cmaf_fp00/hls-long-hd.m3u8',
                                        '/eyJhbGciOi.eyJzdWIi.sig/out/v1/videoland/x.mpd', '/csm/extlive/x.m3u8'])))
        self.assertFalse(any(map(match, ['/', '/mcp/', '/.env', '/wiz_attack_surface_scanner.txt', '/x/out/v1/a'])))

    def test_viewer_window_ends_log_lag_ago(self):
        now = 1_800_000_000
        to = (now - canary_api.LOG_LAG_MIN * 60) // 60 * 60
        row = lambda t, req, e4, e403, others: (t, {'req': req, 'e4': e4, 'e5': 0, 'ok': req - e4, 'e403': e403,
                                                     'others': others})
        rows = [row(to - 60, 100, 4, 2, 50), row(to - 900, 100, 0, 0, 10), row(to, 999, 999, 999, 999),
                row(to - 901, 999, 999, 999, 999)]
        self.assertEqual(canary_api.viewer_window(rows, now, 15, '4xx'),
                         {'requests': 200, 'rate_403': 2.0, 'others': 60, 'from': to - 900, 'to': to})
        self.assertEqual(canary_api.viewer_window(rows, now, 15, '403')['rate_403'], 1.0)

    def test_scanner_4xx_in_the_metric_only_warn_when_the_logs_are_read(self):
        t = traffic(260, 63.0, 166000, 0.1, '4xx')
        t['viewer'] = dict(self.WINDOW, requests=42, rate_403=0.0, others=218)
        j = canary_api.judge(sample(traffic={'cloudfront': t}), C)
        self.assertEqual(stops(j), [])
        self.assertTrue(any('not a viewer path' in a['text'] and '218' in a['text'] for a in j['alerts']))
        self.assertEqual(j['cdn']['cloudfront']['viewer']['delta_403'], -0.1)

    def test_viewer_4xx_in_the_logs_stop(self):
        t = traffic(1000, 0.2, 99000, 0.1, '4xx')
        t['viewer'] = dict(self.WINDOW, requests=900, rate_403=3.0, others=5)
        (text,) = stops(canary_api.judge(sample(traffic={'cloudfront': t}), C))
        self.assertIn('viewer requests 3.0 %', text)
        self.assertIn('access logs', text)

    def test_unreadable_logs_keep_the_metric_stop(self):
        t = traffic(1000, 2.0, 99000, 0.1, '4xx')
        t['viewer'] = {'error': 'AccessDenied'}
        j = canary_api.judge(sample(traffic={'cloudfront': t}), C)
        self.assertEqual(len(stops(j)), 1)
        self.assertTrue(any('access logs cannot be read' in a['text'] for a in j['alerts']))

    def test_series_takes_the_protected_bins_from_the_logs_until_they_are_complete(self):
        now = 1_800_000_000
        minute = lambda t, req, e4: (t, {'req': req, 'e4': e4, 'e5': 0, 'ok': req - e4})
        metric = lambda sid, start, end, key: [minute(t, 50, 25) for t in range(start, end, 60)]
        cf = lambda profile, ids, start, end: [[minute(t, 50, 25) for t in range(start, end, 60)] for _ in ids]
        logs = lambda c, host, cdn, hours: [(t, {'req': 10, 'e4': 0, 'e5': 0, 'ok': 10, 'e403': 0, 'others': 3})
                                            for t in range(now - 7200, now, 60)]
        with mock.patch.object(canary_api, 'fastly_minutes', side_effect=metric), \
                mock.patch.object(canary_api, 'cloudfront_minutes', side_effect=cf), \
                mock.patch.object(canary_api, 'log_minutes', side_effect=logs):
            out = canary_api.series('videoland-prod-live', 1, now=now)
        p, n, note = out['edges']['cloudfront']['protected'], out['edges']['cloudfront']['normal'], out['logs']['cloudfront']
        cut = (note['until'] - out['start']) // 60
        self.assertEqual(cut, 48)       # 60 bins end 3 min ago; the logs hold all but the last 15 min
        self.assertEqual((p['req'][0], p['e4'][0], p['req'][-1], p['e4'][-1]), (10, 0, 50, 25))
        self.assertEqual((n['req'][0], n['e4'][0]), (50, 25))
        self.assertEqual(note['others'], 3 * 48)



def origin(name, ips, refused, missing=0, reasons=None):
    return {'origin': name, 'ips': ips, 'refused': refused, 'missing': missing, 'r498': refused + missing,
            'requests': 10 * ips, 'reasons': reasons or {}}


class SrTokenTests(unittest.TestCase):
    """The SR srtoken refusals per device app (2026-12-09: strict refused 9 % of the viewers, 87 % of the Hisense TVs on
    IPv6, and no screen showed it)."""
    HISENSE = 'https://hisense--m6plus.6cloud.fr'

    def judged(self, mode, origins):
        s = sample()
        s['sr']['tokens_mode'] = mode
        s['sr_tokens'] = {'window_min': 15, 'from': 0, 'to': 900, 'origins': origins}
        return canary_api.judge(s, C)

    def test_strict_stops_when_one_device_app_is_above_the_threshold(self):
        j = self.judged('strict', [origin('', 1144, 10), origin(self.HISENSE, 95, 66, reasons={
            'token:bff-jwt:ip_family_v4_to_v6': 60, 'token:bff-jwt:ip_mismatch': 6})])
        self.assertEqual(len(stops(j)), 1)
        self.assertIn('hisense', stops(j)[0])
        self.assertIn('ip_family_v4_to_v6', stops(j)[0])
        hisense = next(o for o in j['sr_tokens']['origins'] if o['origin'] == self.HISENSE)
        self.assertAlmostEqual(hisense['refused_pct'], 69.474)

    def test_report_mode_warns_what_strict_would_do(self):
        j = self.judged('report', [origin(self.HISENSE, 95, 66)])
        self.assertEqual(stops(j), [])
        self.assertIn('strict would refuse', ' '.join(a['text'] for a in j['alerts']))

    def test_few_viewers_or_no_check_never_alert(self):
        self.assertEqual(stops(self.judged('strict', [origin(self.HISENSE, 49, 49)])), [])
        j = self.judged('disabled', [origin(self.HISENSE, 95, 66)])
        self.assertFalse([a for a in j['alerts'] if 'SR' in a['text']])

    def test_missing_tokens_are_not_refusals(self):
        """No srtoken is mostly bots looping on the SR: shown apart, never a stop."""
        self.assertEqual(stops(self.judged('strict', [origin('', 2000, 0, missing=1900)])), [])

    def test_unreadable_logs_warn_only_when_the_sr_checks(self):
        s = sample()
        s['sr_tokens'] = {'error': 'NEWRELIC_API_KEY not set'}
        self.assertFalse([a for a in canary_api.judge(s, C)['alerts'] if 'srtoken logs' in a['text']])
        s['sr']['tokens_mode'] = 'strict'
        self.assertTrue([a for a in canary_api.judge(s, C)['alerts'] if 'srtoken logs' in a['text']])

    def test_report_mode_at_100_percent_is_phase_7a(self):
        full = {'edge-cf-live': 0, 'edge-fastly-live': 0, 'protected-edge-cf-live': 100, 'protected-edge-fastly-live': 100}
        s = sample(weights=full, sid_hosts=PROTECTED)
        s['sr'].update(tokens_mode='report', tokens_sources=1)
        self.assertTrue(canary_api.judge(s, C)['phase'].startswith('7a ·'))

    def test_collector_reads_two_queries_per_origin(self):
        rows = [{'facet': 'https://www.m6.fr', 'ips': 530, 'refused': 48, 'missing': 2, 'r498': 60, 'requests': 900},
                {'facet': '', 'ips': 1144, 'refused': 82, 'missing': 175, 'r498': 300, 'requests': 5000}]
        reasons = [{'facet': ['https://www.m6.fr', 'rejected:token:bff-jwt:ip_mismatch'], 'ips': 40},
                   {'facet': ['https://www.m6.fr', 'rejected:403'], 'ips': 8},
                   {'facet': ['', 'report:token:bff-jwt:expired'], 'ips': 82}]
        with mock.patch.object(canary_api, 'nrql', side_effect=[rows, reasons]) as q:
            st = canary_api.sr_tokens(canary_api.CANARIES['m6web-prod-live'], 1_800_000_000)
        self.assertIn("host IN ('sr-m6web.live.6cloud.fr', 'legacy-sr-m6web.live.6cloud.fr')", q.call_args_list[0][0][0])
        self.assertEqual(st['to'] - st['from'], 15 * 60)
        web, app = st['origins']
        self.assertEqual(web['reasons'], {'token:bff-jwt:ip_mismatch': 40, 'reason not logged (old SR build)': 8})
        self.assertEqual(app['reasons'], {'token:bff-jwt:expired': 82})

    def test_newrelic_key_never_on_argv(self):
        """The key goes in the API-Key header of an in-process request: no subprocess sees it."""
        with mock.patch.dict(os.environ, {'NEWRELIC_API_KEY': 'k' * 32}), \
                mock.patch.object(canary_api.subprocess, 'run') as run, \
                mock.patch.object(canary_api.urllib.request, 'urlopen') as op:
            op.return_value.__enter__.return_value.read.return_value = json.dumps(
                {'data': {'actor': {'account': {'nrql': {'results': []}}}}}).encode()
            canary_api.nrql('SELECT 1')
        run.assert_not_called()
        self.assertEqual(op.call_args[0][0].get_header('Api-key'), 'k' * 32)


class M6webCanary(unittest.TestCase):
    def test_weights_of_the_env_file_match_the_canary(self):
        """`weights 1` of canary-m6web-prod.env names the cdnHosts of the m6web canary: 1 % on each list, though
        legacyHosts has one normal host (a typo in a name would give 0 %, with no SR error)."""
        import subprocess
        root = str(Path(__file__).resolve().parents[2])
        out = subprocess.run(['bash', '-c', 'source docs/rollout/canary-m6web-prod.env 2>/dev/null; _wpool 1'],
                             cwd=root, env=dict(os.environ, TIKTOK=root), capture_output=True, text=True, check=True)
        pool, m = json.loads(out.stdout), canary_api.CANARIES['m6web-prod-live']
        for lst in ('hosts', 'legacyHosts'):
            weights = {h['cdnHost']: h['weight'] for h in pool[lst]}
            self.assertEqual(canary_api._share(weights, [p for p in m['pairs'].values() if p['pool'] == lst]), 1.0)
        self.assertEqual(pool['legacyHosts'][0], {'cdnHost': 'legacy-edge-cf-m6web-live', 'weight': 198})
        self.assertEqual(canary_api.DEFAULT, 'videoland-prod-live')
