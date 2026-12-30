"""The Explorer's pure parts: topology from a bundle, verdict of a trace, playback children, CLI options."""
import json
import os
import tempfile
import unittest

from tiktok.explorer import cli, core, playback, setups, topology, whatif
from tiktok.explorer.verdict import diff, edge_url, fidelity_of, path_of, verdict

MIDDLE = 'middle-cf-x.live.staging.6cloud.fr'
SR_STORE = {
    'cfg:live': json.dumps({
        'cdnPools': {'default': {'hosts': [{'weight': 0, 'cdnHost': 'edge-fastly-x'},
                                           {'weight': 100, 'cdnHost': 'protected-edge-cf-x'}],
                                 'legacyHosts': [{'weight': 1, 'cdnHost': 'legacy-edge-cf-x'}]},
                     'origin': {'hosts': [{'weight': 100, 'cdnHost': 'origin-x'}]},
                     'showcaseCDN': {'hosts': [{'weight': 1, 'cdnHost': 'origin-showcase-live'}]}},
        'tokensConfig': {'mode': 'strict', 'sources': [{'id': 'bff'}]},
        'sidConfigs': {'token-sec': {'mode': 'path', 'algo': 'HS256', 'keyRefs': ['k1']}}}),
    'cfg:cdnHosts': json.dumps({
        'edge-fastly-x': {'host': 'edge-fastly-x.live.staging.6cloud.fr', 'enabled': True},
        'protected-edge-cf-x': {'host': 'protected-edge-cf-x.live.staging.6cloud.fr', 'enabled': True},
        'legacy-edge-cf-x': {'host': 'legacy-edge-cf-x.live.staging.6cloud.fr', 'enabled': True},
        'origin-x': {'host': MIDDLE, 'enabled': True},
        'origin-showcase-live': {'host': 'origin-showcase.live.staging.6cloud.fr', 'enabled': True}}),
}
PROFILE = {'name': 'X staging live', 'service': 'live', 'proxy_recv': '/p.vcl',
           'hosts': {'fastly': 'edge-fastly-x.live.staging.6cloud.fr', 'cloudfront': 'edge-cf-x.live.staging.6cloud.fr',
                     'middle': MIDDLE},
           'legacy_hosts': {'cloudfront': 'legacy-edge-cf-x.live.staging.6cloud.fr'}}
EDGE = {'Origins': {'Items': [{'Id': 'middle-cdn', 'DomainName': MIDDLE},
                              {'Id': 'default', 'DomainName': 'x-nothing.s3.amazonaws.com'}]},
        'DefaultCacheBehavior': {'TargetOriginId': 'default'},
        'CacheBehaviors': {'Items': [{'PathPattern': '/out/*', 'TargetOriginId': 'middle-cdn',
                                      'FunctionAssociations': {'Items': [{'FunctionARN': 'arn:fn/edge-func'}]}}]}}
MPV2 = 'aa.egress.bb.mediapackagev2.eu-west-3.amazonaws.com'
MPV2_B = 'cc.egress.dd.mediapackagev2.eu-west-1.amazonaws.com'
MIDDLE_CFG = {
    'Origins': {'Items': [
        {'Id': 'p', 'DomainName': MPV2, 'OriginShield': {'Enabled': True, 'OriginShieldRegion': 'eu-west-3'}},
        {'Id': 'b', 'DomainName': MPV2_B, 'OriginShield': {'Enabled': True, 'OriginShieldRegion': 'eu-west-1'}},
        {'Id': 'yospace', 'DomainName': 'csm-e-x.bln1.yospace.com'}]},
    'OriginGroups': {'Items': [{'Id': 'grp', 'Members': {'Items': [{'OriginId': 'p'}, {'OriginId': 'b'}]},
                                'FailoverCriteria': {'StatusCodes': {'Items': [500, 502]}}}]},
    'DefaultCacheBehavior': {'TargetOriginId': 'grp'},
    'CacheBehaviors': {'Items': [
        {'PathPattern': '/csm/*', 'TargetOriginId': 'yospace'},
        {'PathPattern': '*.m3u8', 'TargetOriginId': 'grp', 'LambdaFunctionAssociations': {'Items': [
            {'EventType': 'origin-request', 'LambdaFunctionARN': 'arn:aws:lambda:us-east-1:1:function:video-manifest-rewriter-mpv2:7'}]}}]}}
VCL = '''backend F_Cloudfront {
    .host = "%s";
}
# Snippet jwt-recv : 10
table token_config {
}''' % MIDDLE
CATALOG = {'x-staging-live': {'hosts': PROFILE['hosts'], 'entry_points': {'sr-x.live.staging.6cloud.fr': 'direct'}},
           'x-staging-live-protected': {'tier': 'protected', 'hosts': {
               'cloudfront': 'protected-edge-cf-x.live.staging.6cloud.fr', 'middle': MIDDLE}}}


def built():
    return topology.build(PROFILE, SR_STORE, EDGE, MIDDLE_CFG, CATALOG, {'x-staging-live'}, 'x-staging-live', VCL)


class TopologyTest(unittest.TestCase):
    def setUp(self):
        self.t = built()
        self.nodes = {n['id']: n for n in self.t['nodes']}
        self.links = {(l['from'], l['to']): l for l in self.t['links']}

    def test_every_pool_host_is_an_edge_with_its_tier(self):
        self.assertEqual(self.nodes['protected-edge-cf-x.live.staging.6cloud.fr']['tier'], 'protected')
        self.assertEqual(self.nodes['legacy-edge-cf-x.live.staging.6cloud.fr']['tier'], 'legacy')
        self.assertEqual(self.links[('sr', 'edge-fastly-x.live.staging.6cloud.fr')]['kind'], 'unrouted')

    def test_the_twin_edges_of_the_distribution_show_even_outside_every_pool(self):
        fam = {'tenant': 'x', 'service': 'live', 'env': 'staging'}
        cat = {'x-staging-live': dict(CATALOG['x-staging-live'], **fam),
               'x-staging-live-protected': {**fam, 'hosts': {'fastly': 'protected-edge-fastly-x.live.staging.6cloud.fr',
                                                             'middle': MIDDLE}}}
        t = topology.build(PROFILE, SR_STORE, EDGE, MIDDLE_CFG, cat, {'x-staging-live'}, 'x-staging-live', VCL)
        host = 'protected-edge-fastly-x.live.staging.6cloud.fr'
        node = next(n for n in t['nodes'] if n['id'] == host)
        self.assertEqual((node['tier'], node['twin']), ('protected', 'x-staging-live-protected'))
        self.assertFalse(any(l['to'] == host and l['from'] == 'sr' for l in t['links']))

    def test_an_edge_held_by_another_profile_names_it(self):
        n = self.nodes['protected-edge-cf-x.live.staging.6cloud.fr']
        self.assertEqual((n['simulated'], n['twin'], n['twin_configured']), ('twin', 'x-staging-live-protected', False))
        self.assertEqual(self.nodes['edge-fastly-x.live.staging.6cloud.fr']['simulated'], 'yes')

    def test_showcase_stays_out_and_a_pool_to_the_middle_is_a_link(self):
        self.assertFalse(any('showcase' in i for i in self.nodes))
        self.assertIn(('sr', MIDDLE), self.links)
        self.assertEqual(self.nodes[MIDDLE]['col'], 'middle')

    def test_middle_group_shield_lambda_yospace(self):
        self.assertIn(('group:grp', 'shield:eu-west-3'), self.links)
        self.assertEqual(self.links[('group:grp', 'shield:eu-west-1')]['kind'], 'failover')
        self.assertIn(('shield:eu-west-3', 'origin:' + MPV2), self.links)
        # an origin-request Lambda fetches the primary itself: no shield, no failover
        self.assertIn(('lambda:video-manifest-rewriter-mpv2:7', 'origin:' + MPV2), self.links)
        self.assertEqual(self.nodes['origin:csm-e-x.bln1.yospace.com']['kind'], 'yospace')
        self.assertEqual(set(self.t['traits']), {'protected', 'legacy', 'proxy', 'lambda', 'yospace', 'origin-group'})

    def test_edges_fetch_what_their_config_says(self):
        self.assertIn(('edge-fastly-x.live.staging.6cloud.fr', MIDDLE), self.links)
        self.assertEqual(self.links[('edge-cf-x.live.staging.6cloud.fr', 'origin:x-nothing.s3.amazonaws.com')]['kind'],
                         'unmatched')
        self.assertIn(['snippets', 'jwt-recv'], self.nodes['edge-fastly-x.live.staging.6cloud.fr']['facts'])

    def test_host_names(self):
        self.assertEqual(topology.tier('protected-legacy-edge-cf.live.videoland.bedrock.tech'), 'protected-legacy')
        self.assertEqual(topology.vendor('middle-cf.live.rtlde.bedrock.tech'), 'middle')
        self.assertEqual(topology.short('edge-cf.live.staging.rtlde.bedrock.tech'), 'edge-cf')


def step(hop, part, status='ok', title='', env=None, changes=None, rule=None, summary=''):
    return {'hop': hop, 'part': part, 'status': status, 'title': title or f'{hop} {part}', 'env': env or {},
            'changes': changes or [], 'rule': rule, 'summary': summary, 'sources': []}


def trace(lane_steps, status, chosen='fastly', chosen_host='edge-fastly-x.live.staging.6cloud.fr', **extra):
    return {'chosen': chosen, 'chosen_host': chosen_host, 'hosts': {'fastly': 'edge-fastly-x.live.staging.6cloud.fr',
            'cloudfront': 'edge-cf-x.live.staging.6cloud.fr'}, 'timelines': {chosen: lane_steps},
            'outcome': {chosen: {'status': status}}, 'stream_router': {'status': 302, 'decision': 'Redirect|r|pool|1'},
            'input': {'route': 'direct', 'origin': 'stub', 'overrides': {}}, 'notes': [], 'sid': {}, **extra}


class VerdictTest(unittest.TestCase):
    def test_fastly_refusal_is_the_snippet_that_set_the_status(self):
        t = trace([step('player', 'request'), step('sr', 'route'), step('fastly', 'recv', title='ban-recv'),
                   step('fastly', 'recv', title='jwt-recv', changes=['status']),
                   step('fastly', 'error', 'blocked', 'vcl_error'), step('player', 'response', 'blocked')], 403)
        v = verdict(t)
        self.assertEqual((v['status'], v['kind'], v['decided_by']['title']), (403, 'refused', 'jwt-recv'))
        self.assertIn('jwt-recv sets the status 403', v['reason'])
        self.assertTrue(v['faithful'])

    def test_dns_failover_is_decided_by_the_edge_not_the_bypassed_sr(self):
        t = trace([step('player', 'request'), step('sr', 'route', 'blocked', summary='no answer: bypassed by the DNS failover.'),
                   step('cloudfront', 'behavior'), step('origin', 'respond', env={'status': 200})], 200, chosen='cloudfront',
                  input={'route': 'dns_failover', 'origin': 'stub', 'overrides': {}})
        v = verdict(t)
        self.assertEqual((v['status'], v['kind'], v['decided_by']['hop']), (200, 'served', 'origin'))
        self.assertNotIn('sr', v['path'])

    def test_secret_overrides_are_what_if(self):
        t = trace([step('player', 'request'), step('sr', 'route'), step('origin', 'respond')], 200,
                  input={'route': 'direct', 'origin': 'stub', 'overrides': {'stream_router_secrets': {'frontauth': 'x'}}})
        self.assertIn('SR secret frontauth', ' '.join(f['text'] for f in verdict(t)['fidelity']))

    def test_twin_runs_its_own_edge_code(self):
        setup = {'base': 'b', 'files': {'vcl': 'v', 'cf_function': 'f'}, 'fastly_version': 3, 'git': {'cdn_video': '/p'}}
        out, note = core.twin_setup(setup, 'b-protected')
        self.assertEqual(out, {'base': 'b', 'git': {'cdn_video': '/p'}})
        self.assertIn('b-protected runs its deployed edge code', note)
        self.assertEqual(core.twin_setup({'base': 'b', 'aspects': {'geo': 'off'}}, 't'), ({'base': 'b', 'aspects': {'geo': 'off'}}, None))

    def test_stream_router_refusal(self):
        t = trace([step('player', 'request'), step('sr', 'route', 'blocked')], 498,
                  stream_router={'status': 498, 'decision': 'Unauthorized|token:frontauth:missing|1'})
        v = verdict(t)
        self.assertEqual(v['decided_by']['node'], 'sr')
        self.assertEqual(v['reason'], 'Stream Router answers 498: Unauthorized · token:frontauth:missing')

    def test_served_by_a_lambda_and_the_path_goes_in_only(self):
        lam = {'label': 'Lambda@Edge', 'detail': 'video-manifest-rewriter-mpv2:7'}
        t = trace([step('player', 'request'), step('sr', 'route'),
                   step('fastly', 'recv', env={'url': '/eyJa.eyJb.c/out/a.m3u8'}),
                   step('middle', 'received', env={'host': MIDDLE}),
                   step('middle', 'origin-req', env={'origin_host': MPV2}),
                   step('middle', 'origin-req', rule=lam, summary='rewriter answers in place of CloudFront'),
                   step('origin', 'respond'), step('middle', 'deliver'), step('fastly', 'deliver'),
                   step('player', 'response')], 200)
        v = verdict(t, topology=built())
        self.assertEqual(v['decided_by']['node'], 'lambda:video-manifest-rewriter-mpv2:7')
        self.assertEqual(v['path'], ['player', 'sr', 'edge-fastly-x.live.staging.6cloud.fr', MIDDLE,
                                     'lambda:video-manifest-rewriter-mpv2:7', 'origin:' + MPV2])
        self.assertEqual(edge_url(t, 'fastly'), 'https://edge-fastly-x.live.staging.6cloud.fr/eyJa.eyJb.c/out/a.m3u8')

    def test_group_and_shield_join_the_path_without_a_lambda(self):
        t = trace([step('player', 'request'), step('sr', 'route'), step('fastly', 'recv'),
                   step('middle', 'origin-req', env={'origin_host': MPV2}), step('origin', 'respond')], 200)
        self.assertEqual(path_of(t, 'fastly', built())[-3:], ['group:grp', 'shield:eu-west-3', 'origin:' + MPV2])

    def test_an_edge_the_profile_does_not_hold_is_never_silent(self):
        t = trace([step('player', 'request'), step('sr', 'route'), step('fastly', 'recv')], 200,
                  chosen_host='protected-edge-fastly-x.live.staging.6cloud.fr')
        v = verdict(t)
        self.assertFalse(v['faithful'])
        self.assertEqual(v['fidelity'][0]['level'], 'substituted')

    def test_what_if_values_are_listed(self):
        t = trace([step('fastly', 'recv')], 200)
        t['input']['overrides'] = {'fastly': {'token_config': {'enabled': 'true'}}, 'cloudfront': {}}
        levels = {f['level']: f['text'] for f in fidelity_of(t, 'fastly', 'served', step('origin', 'respond'))}
        self.assertIn('token_config.enabled', levels['what-if'])

    def test_diff(self):
        a = {'status': 403, 'kind': 'refused', 'reason': 'x', 'decided_by': {'node': 'e'}, 'path': ['sr', 'e']}
        b = {'status': 200, 'kind': 'served', 'reason': 'y', 'decided_by': {'node': 'o'}, 'path': ['sr', 'e', 'o']}
        d = diff(a, b)
        self.assertTrue(d['changed'])
        self.assertEqual((d['fields']['status'], d['only_after']), ([403, 200], ['o']))


class PlaybackTest(unittest.TestCase):
    BASE = 'https://edge.example/eyJa.eyJb.c/out/v1/x/hls.m3u8'

    def test_master_children_are_absolute_and_capped(self):
        body = '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,URI="a.m3u8"\n' + ''.join(
            f'#EXT-X-STREAM-INF:BANDWIDTH={i}\nv{i}.m3u8\n' for i in range(9))
        kids = playback.children(body, self.BASE)
        self.assertEqual(len(kids), playback.MAX_CHILDREN)
        self.assertEqual(kids[0]['url'], 'https://edge.example/eyJa.eyJb.c/out/v1/x/v0.m3u8')
        self.assertTrue(all(k['kind'] == 'manifest' for k in kids))

    def test_variant_gives_init_first_and_last_segment(self):
        body = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:4,\ns1.mp4\n#EXTINF:4,\ns2.mp4\n#EXTINF:4,\ns3.mp4\n'
        self.assertEqual([k['ref'] for k in playback.children(body, self.BASE)], ['init.mp4', 's1.mp4', 's3.mp4'])

    def test_dash_templates_are_expanded(self):
        body = ('<MPD><Period><AdaptationSet><SegmentTemplate media="v_$RepresentationID$_$Number$.mp4" '
                'initialization="v_$RepresentationID$_init.mp4" startNumber="1000"/>'
                '<Representation id="v360" bandwidth="9"/></AdaptationSet></Period></MPD>')
        self.assertEqual([k['ref'] for k in playback.children(body, self.BASE)], ['v_v360_init.mp4', 'v_v360_1000.mp4'])

    def test_segment_input_drops_the_sid_and_says_what_it_cannot_replay(self):
        self.assertEqual(playback.segment_input('https://edge.example/eyJa.eyJb.c/out/s.mp4?x=1', 'edge.example'),
                         ('/out/s.mp4', ['query ?x=1 not replayed: the Tracer sends the path only']))
        self.assertEqual(playback.segment_input('https://edge.example/⟨SID⟩/out/s.mp4', 'edge.example')[0], '/out/s.mp4')
        self.assertIsNone(playback.segment_input('https://cdn.other/s.mp4', 'edge.example')[0])

    def test_yospace_probe_in_the_yo_up_folder(self):
        q = 'yo.av=3&yo.up=https%3A%2F%2Fph.com%2Fout%2Fv1%2Fvideoland%2Fvideoland-rtl7%2Fcmaf_cenc00_scte%2F'
        probe = playback.probes(q, self.BASE)[0]
        self.assertEqual(probe['url'], 'https://edge.example/out/v1/videoland/videoland-rtl7/cmaf_cenc00_scte/segment_probe.mp4')
        self.assertEqual(playback.probes('a=1', self.BASE), [])


class CliTest(unittest.TestCase):
    def test_parse_and_setup(self):
        opts, segments = cli.parse(['/out/a.mpd', '--profile', 'm6web-prod-live', '--edge=on', '--aspect', 'pools=protected',
                                    '--segment', '/out/s.mp4', '--compare', '--fault', 'sid_scope=sibling',
                                    '--token', 'fresh', '--origin-fault', '503:200'])
        self.assertEqual(opts['faults'], {'sid_scope': 'sibling'})
        self.assertEqual((opts['url'], opts['compare'], opts['token'], segments), ('/out/a.mpd', True, 'fresh', ['/out/s.mp4']))
        setup = cli.setup_of(dict(opts, sr_mode='optional'))
        self.assertEqual(setup['aspects'], {'pools': 'protected', 'edge_switch': 'on', 'sr_mode': 'optional'})
        self.assertEqual(setup['origin_fault'], {'status': 503, 'delay_ms': 200})
        self.assertEqual(cli.setup_of({'custom': 'x'}), {'custom': 'x'})
        with self.assertRaises(ValueError):
            cli.parse(['--nope'])


class WhatIfTest(unittest.TestCase):
    def test_fault_axes_become_the_fields_the_token_modules_read(self):
        self.assertEqual(core.fault_fields({'sid_fault': 'tampered', 'sid_placement': 'query_jwt'}),
                         {'sid': {'signature': 'tampered', 'placement': 'query_jwt'}})
        self.assertEqual(core.fault_fields({'sid_fault': 'none', 'sid_scope': 'sibling', 'srtoken_exp': 'past'}),
                         {'sid': {'scope': 'sibling'}, 'srtoken': {'exp': 'past'}})
        with self.assertRaises(ValueError):
            core.fault_fields({'sid_fault': 'nope'})

    def test_token_recipes(self):
        self.assertEqual(whatif.token_input(None, 'srtoken=a&x=1'), ('asis', 'srtoken=a&x=1', None))
        self.assertEqual(whatif.token_input('asis', '')[0], 'asis')
        value, query, note = whatif.token_input('expired', 'srtoken=a&x=1')
        self.assertEqual((value, query), ({'exp': 'past'}, 'x=1'))
        self.assertIn('replaced', note)
        with self.assertRaises(ValueError):
            whatif.token_input('nope', '')

    def test_a_forged_srtoken_the_sr_did_not_check_gets_a_note(self):
        unchecked = {'stream_router': {'status': 302, 'token_result': None}}
        self.assertIn('signature=tampered', whatif.unchecked_token_note({'signature': 'tampered'}, unchecked))
        self.assertIsNone(whatif.unchecked_token_note({}, unchecked))
        self.assertIsNone(whatif.unchecked_token_note('asis', unchecked))
        self.assertIsNone(whatif.unchecked_token_note({'signature': 'tampered'},
                                                      {'stream_router': {'token_result': 'rejected:sig'}}))

    def test_patch_and_merge(self):
        self.assertEqual(whatif.diff_patch({'a': 1, 'b': {'c': 1, 'd': 2}}, {'a': 1, 'b': {'c': 3}, 'e': 5}),
                         {'b': {'c': 3, 'd': None}, 'e': 5})
        self.assertIsNone(whatif.diff_patch({'a': 1}, {'a': 1}))
        merged = whatif.merge_overrides({'stream_router': {'cfg:live': {'tokensConfig': {'mode': 'strict'}}},
                                         'fastly': {'t': {'a': '1'}}},
                                        {'stream_router': {'cfg:live': {'x': 1}}, 'fastly': {'t': {'b': None}}})
        self.assertEqual(merged['stream_router']['cfg:live'], {'tokensConfig': {'mode': 'strict'}, 'x': 1})
        self.assertEqual(merged['fastly']['t'], {'a': '1', 'b': None})
        self.assertEqual(whatif.diff_entries({'a': '1', 'b': '2'}, {'a': '1', 'c': '3'}), {'c': '3', 'b': None})

    def test_the_engine_keeps_its_what_if_files(self):
        # selecting the profile again would reload the deployed VCL and function over the What-If ones
        seen = {}

        class Engine:
            def Base(self, *args, **kwargs):
                seen.update(kwargs)

        x = core.Explorer(tempfile.mkdtemp())
        x._me = Engine
        x._base(type('S', (), {'url': 'http://e'})(), 'b', {}, 'b')
        self.assertIs(seen['select'], False)


class DeployedBuildTest(unittest.TestCase):
    def test_the_deployed_sr_build_is_not_a_what_if(self):
        from tiktok.explorer import core
        v = {'fidelity': [{'level': 'what-if', 'node': None, 'text': 'values that are not deployed: SR binary main.wasm'},
                          {'level': 'warning', 'node': 'sr', 'text': 'Stream Router sources changed since main.wasm was built'}]}
        core._deployed_build(v, '0123456789abcdef')
        self.assertEqual([f['level'] for f in v['fidelity']], ['info'])
        v = {'fidelity': [{'level': 'what-if', 'node': None, 'text': 'values that are not deployed: kvs a, SR binary m.wasm'}]}
        core._deployed_build(v, 'abc')
        self.assertEqual(v['fidelity'][0]['text'], 'values that are not deployed: kvs a')


class SetupsTest(unittest.TestCase):
    def test_save_list_get_delete(self):
        with tempfile.TemporaryDirectory() as d:
            store = setups.Store(d)
            store.save('M6 prod · protected 100 %', {'base': 'm6web-prod-live', 'aspects': {'pools': 'protected'}})
            self.assertEqual([i['name'] for i in store.list()], ['M6 prod · protected 100 %'])
            self.assertEqual(store.get('m6 prod protected 100')['setup']['aspects'], {'pools': 'protected'})
            self.assertEqual(oct(os.stat(os.path.join(d, 'm6-prod-protected-100.json')).st_mode & 0o777), '0o600')
            store.delete('M6 prod · protected 100 %')
            self.assertEqual(store.list(), [])

    def test_clean_refuses_unknown(self):
        for bad in ({}, {'base': 'x', 'nope': 1}, {'base': 'x', 'files': {'other': ''}}, {'base': 'x', 'fastly_version': -1}):
            with self.assertRaises(ValueError):
                setups.clean(bad)


class HostCheckTest(unittest.TestCase):
    def setUp(self):
        from tiktok.explorer.core import Explorer
        self.x = Explorer('.')
        live = lambda env, host: {'tenant': 'm6web', 'env': env, 'service': 'live', 'entry_points': {host: 'direct'}}
        self.x._catalog = lambda: {'m6web-prod-live': live('prod', 'sr-m6web.live.6cloud.fr'),
                                   'm6web-prod-live-protected': live('prod', 'sr-m6web.live.6cloud.fr'),
                                   'm6web-staging-live': live('staging', 'sr-m6web.live.staging.6cloud.fr')}

    def test_prod_url_on_staging_profile_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'belongs to the base m6web-prod-live, not to m6web-staging-live'):
            self.x.check_host('https://sr-m6web.live.6cloud.fr/out/v1/a.mpd', 'm6web-staging-live')

    def test_same_deployment_and_bare_path_pass(self):
        self.x.check_host('https://sr-m6web.live.6cloud.fr/out/v1/a.mpd', 'm6web-prod-live-protected+canary')
        self.x.check_host('/out/v1/a.mpd', 'm6web-staging-live')
        self.x.check_host('https://unknown.example/out/v1/a.mpd', 'm6web-staging-live')


if __name__ == '__main__':
    unittest.main()
