"""Offline tests of the matrix engine: switch semantics, request building and Verdicts on recorded traces."""
import json
import unittest
from unittest.mock import patch

from tiktok.matrix import axes, engine

CF_SWITCH = '{"enabled":true,"tokens":["sid_key_bedrock_v1","sid_key_bedrock_v2"]}'


def base(fastly_enabled='true', cf_switch=CF_SWITCH):
    b = object.__new__(engine.Base)
    b.sr = {'cfg:live': {'tokensConfig': {'mode': 'strict'}, 'sidConfigs': {'token-sec': {}}},
            'cfg:cdnHosts': {'f': {'host': 'edge-fastly', 'sid': 'token-sec'}, 'c': {'host': 'edge-cf', 'sid': 'token-sec'}}}
    b.tables = {'token_config': {} if fastly_enabled is None else {'enabled': fastly_enabled},
                'geo_config': {'geo_filter_enabled': 'false'}, 'jwt_keys': {}}
    b.kvs = {'token_config': cf_switch, 'geo_filter_enabled': 'false'}
    b.hosts = {'fastly': 'edge-fastly', 'cloudfront': 'edge-cf'}
    b.entry_hosts = {'sr': 'sr-m6web', 'legacy-sr': 'legacy-sr-m6web'}
    b.keys = {'previous': 'K0', 'current': 'K1', 'new': 'K2', 'next': 'K3'}
    b.bff_go = 'a' * 40
    b.name, b.stream_router, b.profile = 'staging deployed', None, 'm6web-staging-live'
    b.material = {'HLS live master': '/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8',
                  'DASH live': '/out/v1/6play/6play-6ter/cmaf_q2hyb21h/dash-short-hd.mpd'}
    b.sr['cfg:live']['sidConfigs'] = {'token-sec': {'keyRefs': ['sid_key_bedrock_v1']}}
    return b


def trace(sr=302, sid=True, fastly=200, cloudfront=200, host='edge-cf'):
    return {'stream_router': {'status': sr}, 'sid': {'present': sid}, 'chosen_host': host if sr == 302 else None,
            'outcome': {'fastly': {'status': fastly}, 'cloudfront': {'status': cloudfront}}}


LIVE = {'manifest': 'HLS live master', 'entry': 'sr'}


class EngineTests(unittest.TestCase):
    def test_bases_and_their_aspects(self):
        catalogue = {'m6web-staging-live': {'tenant': 'm6web', 'service': 'live', 'material': {'DASH live': '/a.mpd'}},
                     'm6web-staging-live-protected': {'tenant': 'm6web', 'service': 'live', 'tier': 'protected'},
                     'm6web-prod-live': {'tenant': 'm6web', 'service': 'live', 'env': 'prod', 'material': {'DASH live': '/a.mpd'}}}
        registry = {k: '/x' for k in catalogue}
        catalogue['m6web-prod-vod'] = {'tenant': 'm6web', 'service': 'vod', 'env': 'prod'}      # in the catalogue, not configured
        catalogue['m6web-staging-vod'] = {'tenant': 'm6web', 'service': 'vod', 'material': {'DASH static': '/v.mpd'}}
        registry['m6web-staging-vod'] = '/x'
        with patch.object(engine, 'profiles', return_value=catalogue), patch.object(engine, '_registry', return_value=registry):
            self.assertEqual(len(engine.BASES), 20)
            self.assertEqual(engine.BASES[0], 'm6web-staging-live')
            self.assertEqual(engine.base_info('m6web-staging-live')['protected'], 'm6web-staging-live-protected')
            self.assertEqual(engine.base_info('rtlb2b-prod-live')['reason'], engine.NO_EDGE)
            self.assertIn('autoconfig', engine.base_info('m6web-prod-vod')['reason'])
            self.assertIsNone(engine.aspect_na('m6web-staging-live', {'pools': 'protected'}))
            self.assertIn('no protected-edge pair', engine.aspect_na('m6web-prod-live', {'pools': 'twins_unused'}))
            self.assertEqual(engine.plan(), [
                ('m6web-staging-live', {}), ('m6web-staging-live', {'pools': 'protected'}),
                ('m6web-staging-live', {'pools': 'twins_unused'}), ('m6web-staging-live', {'sr_revision': 'main'}),
                ('m6web-prod-live', {})])
            self.assertEqual(engine.plan(['m6web-staging-vod']), [('m6web-staging-vod', {}), ('m6web-staging-vod', {'sr_revision': 'main'})])
            self.assertEqual(engine.bundle_for('m6web-staging-live'), 'm6web-staging-live')
            with self.assertRaises(ValueError):
                engine.bundle_for('rtlb2b-prod-live')

    def test_absent_switch_is_off_on_both_edges(self):
        b = base(fastly_enabled=None, cf_switch=None)
        self.assertEqual(b.switch('fastly', 'deployed'), (False, {}))
        self.assertEqual(b.switch('cloudfront', 'deployed'), (False, {}))
        self.assertEqual(base().switch('cloudfront', 'absent'), (False, {'cloudfront': {'token_config': None}}))
        self.assertEqual(base().switch('cloudfront', 'off')[1]['cloudfront']['token_config'],
                         '{"enabled":false,"tokens":["sid_key_bedrock_v1","sid_key_bedrock_v2"]}')

    def test_rotation_puts_the_test_keys_into_token_config_once_it_holds_keys(self):
        synced = '{"enabled":true,"tokens":["sid_key_bedrock_v1","sid_key_bedrock_v2"],"keys":{"sid_key_bedrock_v1":{"key":"x","version":1}}}'
        cf = engine.request(dict(LIVE, edge_switch='off', rotation='edges_first'), base(cf_switch=synced))['overrides']['cloudfront']
        token_config = json.loads(cf['token_config'])
        self.assertFalse(token_config['enabled'], 'the rotation undid the switch the Combination set')
        self.assertEqual(set(token_config['keys']), {'sid_key_bedrock_v1', 'sid_key_bedrock_v2'})
        self.assertEqual({n: v['key'] for n, v in token_config['keys'].items()},
                         {n: json.loads(cf[n])['key'] for n in token_config['keys']})
        # before the sync (no keys): the per-slot entries only, token_config left to the switch
        cf = engine.request(dict(LIVE, rotation='edges_first'), base())['overrides']['cloudfront']
        self.assertNotIn('token_config', cf)

    def test_a_fastly_service_without_token_tables_must_validate_unless_nominal(self):
        b = base()
        del b.tables['token_config'], b.tables['jwt_keys']   # rtlde live: geo_config only
        self.assertEqual(b.switch('fastly', 'on'), (False, {}))
        r = engine.request(dict(LIVE, edge_switch='on', rotation='active'), b)
        self.assertNotIn('fastly', r['overrides'])
        # no validation deployed: judged whatever the switch Axis asks, not a switch to skip
        for c in (dict(LIVE, edge_switch='on'), dict(LIVE, edge_switch='absent')):
            self.assertEqual(engine.judge(c, 'fastly', trace(), b)[::2],
                             ('R-MO-1', 'fastly:200 (edge without SID validation)'))
            self.assertEqual(engine.judge(c, 'fastly', trace(), b)[3], 'pass')
        self.assertEqual(engine.judge(dict(LIVE, sid_fault='tampered'), 'fastly', trace(), b)[::3],
                         ('R-ED-4', 'served wrongly'))
        b.retiring = True                                    # a prod nominal edge: no edge rule, the SR hop only
        self.assertEqual(engine.judge(dict(LIVE, sid_fault='tampered'), 'fastly', trace(fastly=403), b)[::3],
                         ('R-SR-4', 'pass (SR only)'))
        self.assertEqual(engine.judge(LIVE, 'fastly', trace(sr=500), b)[3], 'refused wrongly')   # SR still judged

    def test_a_cloudfront_edge_without_function_must_validate_unless_nominal(self):
        b = base()
        b.cf_function = False                            # rtlde live: no function, no KVS
        self.assertEqual(b.switch('cloudfront', 'on'), (False, {}))
        self.assertEqual(b.geo('cloudfront', 'blocked_403'), ('off', {}))
        self.assertEqual(engine.judge(dict(LIVE, geo='blocked_403'), 'cloudfront', trace(), b)[3], 'n.a.')
        self.assertEqual(engine.judge(dict(LIVE, sid_placement='absent'), 'cloudfront', trace(), b)[::3],
                         ('R-ED-3', 'served wrongly'))
        b.retiring = True
        self.assertEqual(engine.judge(dict(LIVE, sid_placement='absent'), 'cloudfront', trace(), b)[::3],
                         ('R-SR-4', 'pass (SR only)'))
        # the DNS failover lands on the nominal CloudFront edge only: still judged there
        self.assertEqual(engine.judge(dict(LIVE, entry='dns_failover'), 'cloudfront', trace(sr=None), b)[::3],
                         ('R-E-1', 'pass'))

    def test_a_validating_edge_refusing_what_sr_issued_is_refused_wrongly(self):
        b = base()
        # the deployed key SR signs with is not on the edge (rtlnl live Fastly): the edge says so, the Oracle expects 200
        self.assertEqual(engine.judge(LIVE, 'fastly', trace(fastly=403), b)[2:], ('fastly:403', 'refused wrongly'))
        b.sr['cfg:cdnHosts']['c'] = {'host': 'edge-cf'}  # SR issues no SID for this edge, which validates
        self.assertEqual(engine.judge(LIVE, 'cloudfront', trace(sid=False, cloudfront=403), b)[2:],
                         ('cloudfront:403 (validates, SR issued no SID)', 'refused wrongly'))
        # forced on by the Axis: the rollout order excludes the state, the deployed rows above check it
        forced = engine.judge(dict(LIVE, edge_switch='on'), 'cloudfront', trace(sid=False, cloudfront=403), b)
        self.assertEqual(forced[3], 'n.a.')
        self.assertIn('rollout order', forced[2])
        self.assertEqual(engine.judge(dict(LIVE, edge_switch='off'), 'cloudfront', trace(sid=False), b)[3], 'pass')

    def test_request_carries_the_srtoken_faults_and_both_edges_overrides(self):
        r = engine.request(dict(LIVE, srtoken='expired', edge_switch='off'), base())
        self.assertEqual(r['srtoken'], {'exp': 'past'})
        self.assertEqual(set(r['overrides']), {'fastly', 'cloudfront'})

    def test_verdicts(self):
        b = base()
        self.assertEqual(engine.judge(LIVE, 'fastly', trace(), b)[3], 'pass')
        self.assertEqual(engine.judge(dict(LIVE, srtoken='absent'), 'fastly', trace(sr=498, sid=False), b)[3], 'pass')
        self.assertEqual(engine.judge(dict(LIVE, srtoken='absent'), 'fastly', trace(), b)[3], 'served wrongly')
        self.assertEqual(engine.judge(LIVE, 'cloudfront', trace(cloudfront=403), b)[3], 'refused wrongly')
        self.assertEqual(engine.judge(LIVE, 'fastly', trace(sid=False), b)[3], 'wrong answer')   # SID ⟺ sidConfig

    def test_dns_failover_is_judged_on_cloudfront_only(self):
        c = dict(LIVE, entry='dns_failover')
        self.assertEqual(engine.request(c, base())['route'], 'dns_failover')
        self.assertEqual(engine.request(c, base())['headers'], {'Host': 'sr-m6web'})
        self.assertEqual(engine.judge(c, 'fastly', trace(sr=None), base())[3], 'n.a.')
        self.assertEqual(engine.judge(c, 'cloudfront', trace(sr=None, sid=False, cloudfront=403), base())[:2],
                         ('R-E-1', 'edge:200'))
        self.assertEqual(engine.judge(c, 'cloudfront', trace(sr=None, sid=False, cloudfront=403), base())[3],
                         'refused wrongly')     # until the edge function lets Host sr-* through (option B)

    def test_an_edge_the_tracer_does_not_simulate_is_judged_on_stream_router_only(self):
        c = dict(LIVE, entry='legacy-sr')
        legacy = trace(sid=False, host='legacy-edge-cf')
        b = base()
        b.sr['cfg:cdnHosts']['l'] = {'host': 'legacy-edge-cf'}
        self.assertEqual(engine.judge(c, 'cloudfront', legacy, b)[3], 'pass (SR only)')
        self.assertEqual(engine.judge(c, 'cloudfront', trace(sid=True, host='legacy-edge-cf'), b)[3], 'wrong answer')

    def test_rotation_phases_set_both_sides_and_let_stream_router_pick_the_key(self):
        r = engine.request(dict(LIVE, rotation='edges_first'), base())['overrides']
        self.assertEqual({k: v for k, v in r['stream_router_secrets'].items() if not k.endswith('__meta')},
                         {'sid_key_bedrock_v1': 'K1', 'sid_key_bedrock_v2': 'K0'})     # SR not synced yet
        self.assertEqual(json.loads(r['cloudfront']['sid_key_bedrock_v1']), {'key': 'K2'})
        self.assertEqual(r['fastly']['jwt_keys'], {'sid_key_bedrock_v1': 'K2', 'sid_key_bedrock_v2': 'K1'})
        r = engine.request(dict(LIVE, rotation='sr_first'), base())['overrides']['stream_router_secrets']
        self.assertEqual(json.loads(r['sid_key_bedrock_v1__meta']), {'version': 2, 'activateAt': engine.LATER, 'synced': False})
        self.assertEqual(json.loads(r['sid_key_bedrock_v2__meta']), {'version': 1, 'activateAt': 0, 'synced': True})
        self.assertNotIn('stream_router_secrets', engine.request(LIVE, base())['overrides'])
        # every phase is judged like steady: a SID as issued must pass
        self.assertEqual(engine.judge(dict(LIVE, rotation='edges_first'), 'fastly', trace(fastly=403), base())[::3],
                         ('R-MO-1', 'refused wrongly'))

    def test_no_eligible_key_leaves_the_choice_to_the_fallback(self):
        r = engine.request(dict(LIVE, rotation='none_eligible'), base())['overrides']
        meta = {k: json.loads(v) for k, v in r['stream_router_secrets'].items() if k.endswith('__meta')}
        self.assertFalse([m for m in meta.values() if m['synced'] and m['activateAt'] <= 0])   # none eligible
        self.assertEqual(r['fastly']['jwt_keys'], {'sid_key_bedrock_v1': 'K2', 'sid_key_bedrock_v2': 'K1'})

    def test_the_rollout_order_applies_only_to_an_edge_the_request_reaches(self):
        b = base()
        b.sr['cfg:cdnHosts']['o'] = {'host': 'legacy-origin'}           # rtlhu legacy: an origin, no SID
        c = dict(LIVE, entry='legacy-sr', edge_switch='on')
        self.assertEqual(engine.judge(c, 'fastly', trace(sid=False, host='legacy-origin'), b)[3], 'pass (SR only)')
        b.sr['cfg:cdnHosts']['f'].pop('sid')                            # a validating edge without SID: n.a.
        self.assertEqual(engine.judge(c, 'fastly', trace(sid=False, host='edge-fastly'), b)[3], 'n.a.')

    def test_a_sid_signed_with_a_generated_key_is_not_applicable(self):
        b = base()
        b.generated = frozenset({'sid_key_bedrock_v1'})
        self.assertEqual(engine.judge(LIVE, 'fastly', trace(fastly=403), b)[3], 'n.a.')
        # in a rotation phase both sides hold test keys: judged
        self.assertEqual(engine.judge(dict(LIVE, rotation='active'), 'fastly', trace(fastly=403), b)[3], 'refused wrongly')

    def test_an_axis_value_the_harness_cannot_set_is_not_traced(self):
        self.assertEqual({c['rotation'] for c in engine.combinations()}, set(dict(axes.AXES)['rotation']))

    def test_unsupported_values_are_not_applicable(self):
        rows = engine.run_one(dict(LIVE, ip_family='ipv6'), base())
        self.assertEqual(rows[0][5], 'n.a.')
        self.assertIn('ip_family', rows[0][4])

    def test_geo_and_switch_overrides_merge_per_store(self):
        r = engine.request(dict(LIVE, geo='blocked_redirect', edge_switch='off'), base())
        self.assertEqual(r['overrides']['fastly']['token_config'], {'enabled': 'false'})
        self.assertEqual(r['overrides']['fastly']['geo_config']['whitelist_countries'], 'ZZ')
        self.assertEqual(r['overrides']['cloudfront']['redirection_enabled'], 'true')
        self.assertIn('token_config', r['overrides']['cloudfront'])

    def test_sr_mode_becomes_a_stream_router_patch_and_sid_faults_pass_through(self):
        r = engine.request(dict(LIVE, sr_mode='optional', sid_fault='sibling'), base())
        self.assertEqual(r['overrides']['stream_router'], {'cfg:live': {'tokensConfig': {'mode': 'optional'}}})
        self.assertEqual(r['sid'], {'scope': 'sibling'})
        self.assertNotIn('stream_router', engine.request(LIVE, base())['overrides'])

    def test_cases_come_from_the_rule_rows(self):
        combos = engine.combinations()
        cases = {c['case'] for c in combos}
        self.assertTrue({'R-SR-1#0', 'R-SR-2#3', 'R-ED-1#0', 'R-ED-4#1', 'R-E-1#0'} <= cases)
        witness = next(c for c in combos if c['case'] == 'R-SR-2#2')
        self.assertEqual((witness['srtoken'], witness['sr_mode'], witness['sid_fault']), ('expired', 'strict', 'none'))
        self.assertIn('R-SR-2#2~sr_mode=disabled', cases)           # a neighbour: just outside the row
        self.assertEqual(len(cases), len(combos))
        kinds = engine.profiles()[engine.PROFILE]['material']
        self.assertEqual({c['manifest'] for c in combos}, set(kinds))
        self.assertEqual({c['entry'] for c in combos if c['ip_family'] == 'ipv6'}, {'proxylegacy-sr'})
        self.assertEqual({c['case'][:4] for c in engine.combinations(rule='R-ED-4')}, {'R-ED'})

    def test_sid_substitution(self):
        from tiktok.matrix import sid
        token = 'eyJh.eyJz.sig'
        path = f'/{token}/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8'
        self.assertEqual(sid.substitute(path, {'placement': 'absent'}), '/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8')
        self.assertEqual(sid.substitute(path, {'placement': 'query_jwt'}),
                         f'/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8?jwt={token}')
        self.assertEqual(sid.substitute(path, {'scope': 'dot_segment'}),
                         f'/{token}/out/v1/6play/6play-6ter/cmaf_q2hyb21h/%2e%2e/cmaf_other/hls-short-hd.m3u8')
        self.assertEqual(sid.substitute('/out/v1/a/b.m3u8', {'scope': 'sibling'}), '/out/v1/a/b.m3u8')  # no SID issued

    def test_expired_sid_is_resigned_with_the_key_that_signed_it(self):
        import base64
        from tiktok import e2e_test
        from tiktok.matrix import sid
        k1, k2 = b'1' * 32, b'2' * 32
        token = e2e_test.sign_hs256({'exp': 9999999999}, k2)
        out = sid.substitute(f'/{token}/out/v1/a/b.m3u8', {'exp': 'expired'},
                             ['not base64!', base64.b64encode(k1).decode(), base64.b64encode(k2).decode()])
        resigned = out.split('/')[1]
        self.assertEqual(resigned, e2e_test.sign_hs256(e2e_test.jwt_parts(resigned)[1], k2))
        self.assertLess(e2e_test.jwt_parts(resigned)[1]['exp'], 9999999999)
        with self.assertRaises(ValueError):
            sid.substitute(f'/{token}/out/v1/a/b.m3u8', {'exp': 'expired'}, [base64.b64encode(k1).decode()])

    def test_what_a_profile_cannot_reproduce_is_not_applicable(self):
        b = base()
        b.unrouted = {'fastly'}
        self.assertEqual(engine.judge(LIVE, 'fastly', trace(), b)[3], 'n.a.')
        del b.tables['token_config']                     # unrouted is only config: no validation is still judged
        self.assertEqual(engine.judge(dict(LIVE, sid_placement='absent'), 'fastly', trace(), b)[::3], ('R-ED-3', 'served wrongly'))
        b.tables['token_config'] = {'enabled': 'true'}
        self.assertEqual(engine.judge(dict(LIVE, entry='dns_failover'), 'cloudfront', trace(sr=None), b)[3], 'pass')
        b.sr['cfg:live']['tokensConfig'] = {}
        self.assertEqual(b.sr_mode(LIVE), 'disabled')                 # an unset mode: Stream Router skips
        b.mints, b.kvs = False, {'geo_filter_enabled': 'false'}
        rows = engine.run_one(dict(LIVE, manifest='MSS', sr_mode='strict', rotation='active'), b)
        self.assertEqual(rows[0][5], 'n.a.')
        for reason in ('no MSS material', 'no bff-jwt ?srtoken= source', 'name no SID key slots'):
            self.assertIn(reason, rows[0][4])
        b.tables, b.cf_function = {}, False                          # no edge validates (prod nominal): SR's slots
        self.assertEqual(set(b.rotation(dict(LIVE, rotation='active'))['stream_router_secrets']) - {'sid_key_bedrock_v1__meta', 'sid_key_bedrock_v2__meta'},
                         set(engine.SLOTS))

    def test_the_pool_of_the_decision_tells_which_cdnhost_of_a_shared_hostname(self):
        b = base()
        b.sr['cfg:cdnHosts'] = {'wo-sid': {'host': 'edge-cf'}, 'with': {'host': 'edge-cf', 'sid': 'token-sec'}}
        b.sr['cfg:live']['cdnPools'] = {'plain': {'hosts': [{'cdnHost': 'wo-sid'}]}, 'cdn': {'hosts': [{'cdnHost': 'with'}]}}
        self.assertTrue(b.sid_issued('live', 'edge-cf', 'Redirect|m6_w9|pool:cdn:live:cdn|1790782627'))
        self.assertFalse(b.sid_issued('live', 'edge-cf', 'Redirect|m6_w9|pool:cdn:live:plain|1790782627'))

    def test_test_keys_have_no_nul_byte(self):
        import base64
        self.assertTrue(all(0 not in base64.b64decode(engine.test_key()) for _ in range(200)))

    def test_claims_bff_go_never_omits_fall_back_to_the_python_minter(self):
        from tiktok.matrix import srtoken
        name, token, minter = srtoken.mint('/out/v1/a/b.m3u8', '127.0.0.1', {'exp': 'absent'}, bff_go='0' * 40)
        self.assertEqual((name, minter), ('srtoken', 'python'))
        self.assertIsNone(srtoken.mint('/out/v1/a/b.m3u8', '127.0.0.1', {'present': False}, bff_go='0' * 40))

    def test_pr_101_base_runs_its_stream_router_and_proxy_with_a_shared_token(self):
        b = base()
        b.stream_router, b.proxy_token = {'wasm': '/x/main.wasm', 'proxy_tf': '/x/main.tf'}, 'T'
        r = engine.request(dict(LIVE, entry='proxylegacy-sr', ip_family='ipv6'), b)
        self.assertEqual(r['overrides']['stream_router_wasm'], '/x/main.wasm')
        self.assertEqual(r['overrides']['stream_router_secrets'], {'proxy_token': 'T'})
        self.assertEqual((r['proxy_recv_source'], r['viewer_ip']), ('/x/main.tf', '2001:db8::10'))

    def test_ipv6_is_not_applicable_outside_the_proxy(self):
        self.assertEqual(engine.run_one(dict(LIVE, ip_family='ipv6'), base())[0][5], 'n.a.')

    def test_vectors_round_trip(self):
        c = {'base': 'rtlnl-prod-live', 'pools': 'protected', 'manifest': 'DASH live', 'srtoken': 'absent',
             'edge': 'cloudfront'}
        self.assertEqual({k: v for k, v in axes.parse(axes.vector(c)).items() if k in c}, c)
        self.assertEqual(axes.vector(dict(c, tenant='rtlnl')), axes.vector(c))       # derived keys are no coordinate
        self.assertEqual({k: axes.parse(axes.vector(c))[k] for k in axes.DERIVED}, {'tenant': 'rtlnl', 'env': 'prod', 'type': 'live'})
        self.assertEqual(engine.aspects_of(engine.combination(axes.vector(c))),
                         {'sr_revision': 'deployed', 'pools': 'protected'})
        with self.assertRaises(ValueError):
            axes.parse('0.9')

    def test_an_edge_only_the_protected_twin_simulates_is_deferred_to_it(self):
        b = base()
        b.base_id = b.bundle_id = 'm6web-staging-live'
        b.sr['cfg:cdnHosts']['p'] = {'host': 'protected-edge-cf', 'sid': 'token-sec'}
        catalogue = {'m6web-staging-live': {'tenant': 'm6web', 'service': 'live', 'hosts': {'cloudfront': 'edge-cf'}},
                     'm6web-staging-live-protected': {'tenant': 'm6web', 'service': 'live', 'tier': 'protected',
                                                      'hosts': {'cloudfront': 'protected-edge-cf', 'middle': 'm'}}}
        registry = {k: '/x' for k in catalogue}
        picked = trace(host='protected-edge-cf')
        with patch.object(engine, 'profiles', return_value=catalogue), patch.object(engine, '_registry', return_value=registry), \
                patch.object(engine, '_call', return_value=picked):
            self.assertEqual(engine.holder(b, 'protected-edge-cf'), 'm6web-staging-live-protected')
            self.assertIsNone(engine.holder(b, 'legacy-edge-cf'))
            self.assertEqual(engine.run_one(LIVE, b, defer=True)[0][4:6], ('m6web-staging-live-protected', engine.DEFERRED))
            self.assertEqual(engine.run_one(LIVE, b)[0][5], 'pass (SR only)')             # no defer: judged on SR
            b.bundle_id = 'm6web-staging-live+canary'                                       # a derived bundle: never
            self.assertIsNone(engine.holder(b, 'protected-edge-cf'))
            del registry['m6web-staging-live-protected']                                    # twin not configured
            b.bundle_id = 'm6web-staging-live'
            self.assertIn('autoconfig --profile m6web-staging-live-protected', engine.run_one(LIVE, b, defer=True)[0][4])

    def test_request_is_its_config_part_and_its_entry_part(self):
        b = base()
        c = dict(LIVE, entry='proxylegacy-sr', sr_mode='strict', srtoken='expired')
        self.assertEqual(engine.request(c, b), {**engine.overrides_for(c, b), **engine.entry_request(c, b),
                                                'path': b.material['HLS live master'], 'srtoken': {'exp': 'past'},
                                                'bff_go': b.bff_go, 'sid': {}})
        self.assertEqual(set(engine.overrides_for(c, b)), {'overrides'})
        self.assertEqual(engine.entry_request(c, b), {'route': 'proxylegacy', 'headers': {}, 'viewer_ip': '192.0.2.10'})


if __name__ == '__main__':
    unittest.main()
