#!/usr/bin/env python3
"""Unit tests for the trace recorder and the VCL instrumentation. Synthetic engine outputs only:
nothing here needs a server, a key or a network.

    python3 ui/test_recorder.py
"""
import base64
import hashlib
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import instrument  # noqa: E402
import recorder  # noqa: E402


def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b'=').decode()


SID = f"{b64({'alg': 'HS256'})}.{b64({'sub': '6play-6ter', 'scope': '/cmaf/x.m3u8', 'ip': '127.0.0.1'})}.c2lnbmF0dXJl"
SRTOKEN = f"{b64({'alg': 'HS512'})}.{b64({'r_hash': 'abc'})}.c3J0b2tlbnNpZw"
PATH = '/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8'
FASTLY = 'edge-fastly-m6web.live.staging.6cloud.fr'
CF = 'edge-cf-m6web.live.staging.6cloud.fr'

VCL = """backend F_Cloudfront {
    .host = "middle-cf-m6web.live.staging.6cloud.fr";
    .port = "443";
    .ssl = true;
}
sub vcl_recv {
# Snippet jwt-recv : 5
set req.url = "/x";
# Snippet jwt-recv end
}
sub vcl_hash {
  set req.hash += req.url;
  set req.hash += req.http.host;
}
"""


def flow(sub=None, name=None, line=1, url='/', bereq=None, headers=None, resp=None):
    f = {'file': 'edge.vcl', 'line': line, 'position': 1, 'scope': 'RECV',
         'req': {'method': 'GET', 'url': url, 'headers': headers or {'host': FASTLY}}}
    if sub:
        f['subroutine'] = sub
    if name:
        f['name'] = name
    if bereq:
        f['bereq'] = {'method': 'GET', 'url': bereq, 'headers': {'host': 'middle'}}
    if resp:
        f['resp'] = resp
    return f


def falco_ok():
    viewer = f'/{SID}{PATH}?start=1'
    moved = f'{PATH}?start=1&token={SID}'
    return {'flows': [
        flow('vcl_recv', line=84, url=viewer),
        flow(name='snippet:jwt-recv', line=127, url=viewer),
        flow(name='snippet:recv-init', line=275, url=moved),
        flow('vcl_hash', line=770, url=PATH, headers={'host': FASTLY, 'x-original-url': moved}),
        flow('vcl_miss', line=435, url=PATH, bereq=PATH,
             headers={'host': FASTLY, 'x-original-url': moved, 'x-tiktok-hash': f'(null)|{PATH}|{FASTLY}'}),
        flow(name='snippet:restore-backend-url', line=482, url=PATH, bereq=PATH),
        flow('vcl_fetch', line=329, url=PATH, bereq=moved),
        flow('vcl_deliver', line=492, url=PATH, bereq=moved),
    ], 'client_response': {'status_code': 200, 'headers': {'content-type': 'application/vnd.apple.mpegurl'}},
       'error': None}


MIDDLE_HOST = 'middle-cf-m6web.live.staging.6cloud.fr'


def cache_policy(name='mediapackage_custom', query='whitelist start, end', lo=0, hi=31536000, headers='none'):
    return {'id': 'cache-1', 'name': name, 'known': True, 'ttl': {'min': lo, 'default': 86400, 'max': hi},
            'query': query, 'headers': headers, 'cookies': 'none'}


def fn_event(url, stage='viewer-request', returned='request', name='edge-func', **extra):
    ev = {'stage': stage, 'kind': 'function', 'name': name, 'published': True, 'returned': returned, 'ms': 1,
          'logs': [], 'kvs': [{'key': 'token_config', 'found': True}, {'key': 'bl_tok_c2lnbmF0dXJl', 'found': False}],
          'source': '/snap/functions/edge-func.js'}
    if returned == 'request':
        ev['request'] = {'url': url, 'headers': {}}
    ev.update(extra)
    return ev


def cf_trace(received, key, forward, *, events=(), response=None, stored=None, policy=None, orp=None,
             origin=None, lookup=True, why='', host=CF, pattern='*/out/v1/6play/6play-*/*'):
    """A cf-simulate trace, as the engine writes it."""
    response = response if response is not None else {'status': 200, 'headers': {'cache-control': 'max-age=2'},
                                                       'body': '#EXTM3U\n', 'from': 'origin'}
    return {
        'engine': 'cf-simulate', 'mode': 'proxy',
        'received': {'method': 'GET', 'url': received, 'headers': {'host': host}},
        'behavior': {'path_pattern': pattern, 'index': 0, 'is_default': False, 'target': 'middle-cdn',
                     'cache_policy': policy or cache_policy(), 'origin_request_policy': orp, 'associations': {}},
        'origin': origin or {'id': 'middle-cdn', 'domain': MIDDLE_HOST, 'reached': forward is not None,
                             'target': 'middle-cdn', 'group': None, 'shield': None, 'custom_headers': {}, 'updated': None},
        'events': list(events),
        'cache': {'key': key, 'lookup': lookup, 'why': why},
        'origin_request': {'url': forward, 'host': MIDDLE_HOST, 'headers': {'host': MIDDLE_HOST},
                           'origin': 'middle-cdn', 'domain': MIDDLE_HOST} if forward is not None else None,
        'stored_response': stored if stored is not None else {'status': response.get('status'), 'headers': response.get('headers')},
        'response': response,
    }


def edge_trace(query='start=1'):
    """The edge: the function moves the SID to ?token=, the cache policy drops it."""
    return cf_trace(f'/{SID}{PATH}?{query}', [PATH] + query.split('&'), f'{PATH}?{query}',
                    events=[fn_event(f'{PATH}?{query}&token={SID}')])


def raw_for(query='start=1', location=None):
    location = location if location is not None else f'http://{CF}/{SID}{PATH}?start=1'
    return {
        'srtoken': SRTOKEN,
        'sr_url': f'http://127.0.0.1:7677{PATH}?srtoken={SRTOKEN}&start=1',
        'sr': {'status': 302, 'headers': {'location': location, 'x-streamrouter-decision': 'Redirect|x'}},
        'hosts': {'fastly': FASTLY, 'cloudfront': CF},
        'edge_url': {'fastly': f'/{SID}{PATH}?start=1', 'cloudfront': f'/{SID}{PATH}?start=1'},
        'falco': falco_ok(),
        'cf': edge_trace(query),
        'middle': {'fastly': middle_record(f'{PATH}?{query}&token={SID}'),
                   'cloudfront': middle_record(f'{PATH}?{query}')},
    }


SOURCES = {'vcl': '/tmp/edge.vcl', 'snippet_lines': {'jwt-recv': 126, 'recv-init': 273},
           'snippets': {'jwt-recv': '/cdn-video/.cloud/terraform/60_fastly/vcl/jwt_recv.vcl'}}
INPUT = {'path': PATH, 'query': 'start=1', 'client_ip': '127.0.0.1', 'origin': 'stub'}


class Instrument(unittest.TestCase):
    def test_keeps_line_numbers(self):
        out = instrument.instrument(VCL, stub_port=3186)
        self.assertEqual(out.count('\n'), VCL.count('\n'))

    def test_snippet_markers_become_process_marks(self):
        out = instrument.instrument(VCL)
        self.assertIn('# @process snippet:jwt-recv', out)
        self.assertNotIn('# Snippet jwt-recv : 5', out)
        self.assertIn('# Snippet jwt-recv end', out, 'end markers must stay: a mark there would shadow the next one')

    def test_hash_is_mirrored_into_a_header(self):
        out = instrument.instrument(VCL)
        self.assertIn('set req.hash += req.url; set req.http.X-Tiktok-Hash = req.http.X-Tiktok-Hash "|" req.url;', out)

    def test_stub_rewrites_backends_only_when_asked(self):
        self.assertIn('.host = "middle-cf-m6web', instrument.instrument(VCL))
        out = instrument.instrument(VCL, stub_port=3186)
        self.assertIn('.host = "127.0.0.1";', out)
        self.assertIn('.port = "3186";', out)
        self.assertIn('.ssl = false;', out)

    def test_snippet_lines_and_backends(self):
        self.assertEqual(instrument.snippet_lines(VCL), {'jwt-recv': 7})
        self.assertEqual(instrument.backends(VCL), {'F_Cloudfront': 'middle-cf-m6web.live.staging.6cloud.fr'})


class Helpers(unittest.TestCase):
    def test_sid_location(self):
        self.assertEqual(recorder.sid_location(f'/{SID}{PATH}', SID), 'path')
        self.assertEqual(recorder.sid_location(f'{PATH}?a=1&token={SID}', SID), '?token')
        self.assertIsNone(recorder.sid_location(PATH, SID))

    def test_redactor_reaches_everywhere(self):
        r = recorder.Redactor(SID, SRTOKEN)
        out = r({'a': [f'x{SID}y', ('bl_tok_c2lnbmF0dXJl',)], SRTOKEN: 1})
        self.assertEqual(out['a'][0], 'x⟨SID⟩y')
        self.assertEqual(out['a'][1][0], 'bl_tok_⟨sig⟩')
        self.assertIn('⟨srtoken⟩', out)


class FastlySteps(unittest.TestCase):
    def setUp(self):
        self.steps, self.meta = recorder.fastly_steps(falco_ok(), SID, SOURCES)

    def test_a_step_holds_the_state_it_left_behind(self):
        jwt = next(s for s in self.steps if s['title'] == 'jwt-recv')
        self.assertEqual(jwt['env']['sid_at'], '?token', 'jwt-recv moved the SID: its env is the next snapshot')

    def test_cache_key_comes_from_the_mirrored_header(self):
        hash_step = next(s for s in self.steps if s['part'] == 'hash')
        self.assertEqual(hash_step['env']['cache_key'], [PATH, FASTLY])

    def test_snippet_links_to_its_template_line(self):
        jwt = next(s for s in self.steps if s['title'] == 'jwt-recv')
        self.assertEqual(jwt['sources'][0]['path'], SOURCES['snippets']['jwt-recv'])
        self.assertEqual(jwt['sources'][0]['line'], 1)
        self.assertEqual(jwt['sources'][1]['line'], 127)

    def test_request_and_return_split(self):
        before, after = recorder.fastly_request_split(self.steps)
        self.assertEqual({s['part'] for s in before}, {'recv', 'hash', 'miss'})
        self.assertEqual(after[0]['part'], 'fetch')
        self.assertTrue(self.meta['reached_origin'])


class CloudFrontSteps(unittest.TestCase):
    def steps(self, tr, edge_url=None):
        req, back, meta = recorder.distribution_steps('cloudfront', tr, SID, SOURCES, edge_url=edge_url or f'/{SID}{PATH}?start=1')
        return req, back, meta

    def test_parts_in_order_and_forward(self):
        req, back, meta = self.steps(edge_trace())
        self.assertEqual([s['part'] for s in req], ['behavior', 'viewer-req', 'cache', 'origin-req'])
        self.assertEqual([s['part'] for s in back], ['deliver'])
        cache = next(s for s in req if s['part'] == 'cache')
        self.assertEqual(cache['env']['cache_key'], [PATH, 'start=1'])
        self.assertEqual(meta['forward_url'], f'{PATH}?start=1')
        self.assertEqual(req[1]['env']['sid_at'], '?token', 'the function moved the SID')

    def test_unknown_policies_say_so(self):
        tr = cf_trace(f'{PATH}?start=1', None, None, policy={'id': 'cache-1', 'known': False, 'ttl': None})
        req, _, meta = self.steps(tr)
        cache = next(s for s in req if s['part'] == 'cache')
        self.assertIsNone(cache['env']['cache_key'])
        self.assertEqual(cache['status'], 'info')
        self.assertFalse(meta['reached_origin'])

    def test_a_function_response_stops_the_request(self):
        tr = cf_trace(PATH, None, None, events=[fn_event(None, returned='response', response={'status': 403, 'headers': {}})],
                      response={'status': 403, 'headers': {}, 'body': '', 'from': 'viewer-request'})
        req, back, meta = self.steps(tr, PATH)
        self.assertTrue(meta['blocked'])
        self.assertEqual([s['part'] for s in req + back], ['behavior', 'viewer-req', 'deliver'])
        self.assertEqual(back[-1]['status'], 'blocked')

    def test_an_origin_moved_by_the_function_shows(self):
        ev = fn_event(f'{PATH}?start=1', origin_update=[{'op': 'update', 'params': {'domainName': 'e1.yospace.com'}}])
        tr = cf_trace(f'{PATH}?start=1', [PATH], PATH, events=[ev])
        tr['origin'].update(domain='e1.yospace.com', updated=ev['origin_update'])
        req, _, _ = self.steps(tr)
        self.assertIn('origin → e1.yospace.com', req[1]['summary'])
        self.assertIn('moved to e1.yospace.com', next(s for s in req if s['part'] == 'origin-req')['summary'])

    def test_viewer_response_lists_what_it_changed(self):
        ev = fn_event(None, stage='viewer-response', returned='response', name='yospace-redirect',
                      response={'status': 302, 'headers': {'location': 'https://edge/x', 'cache-control': 'no-store'}})
        tr = cf_trace(f'{PATH}', [PATH], PATH, events=[ev],
                      stored={'status': 302, 'headers': {'location': 'https://e1.yospace.com/x'}},
                      response={'status': 302, 'headers': {'location': 'https://edge/x', 'cache-control': 'no-store'}, 'body': ''})
        _, back, _ = self.steps(tr)
        self.assertEqual([s['part'] for s in back], ['viewer-resp', 'deliver'])
        self.assertIn('headers cache-control, location', back[0]['summary'])


class Build(unittest.TestCase):
    def setUp(self):
        self.trace = recorder.build(INPUT, raw_for(), SOURCES)

    def test_no_secret_survives(self):
        dumped = json.dumps(self.trace, ensure_ascii=False)
        for secret in (SID, SRTOKEN, 'c2lnbmF0dXJl'):
            self.assertNotIn(secret, dumped)
        self.assertIn('⟨SID⟩', dumped)

    def test_srtoken_carries_the_path_r_hash_must_match(self):
        self.assertEqual(self.trace['srtoken']['path'], PATH)
        self.assertEqual(self.trace['srtoken']['path_sha1'], hashlib.sha1(PATH.encode()).hexdigest())

    def test_follows_the_edge_stream_router_chose(self):
        self.assertEqual(self.trace['chosen'], 'cloudfront')
        self.assertEqual(self.trace['sid']['claims']['sub'], '6play-6ter')

    def test_each_edge_has_a_full_timeline(self):
        for edge in recorder.EDGES:
            hops = [s['hop'] for s in self.trace['timelines'][edge]]
            self.assertEqual(hops[:2], ['player', 'sr'])
            self.assertIn('middle', hops)
            self.assertEqual(hops[-1], 'player')

    def test_a_step_without_headers_does_not_fake_changes(self):
        fastly = self.trace['timelines']['fastly']
        after_origin = fastly[[s['hop'] for s in fastly].index('origin') + 1]
        self.assertFalse([c for c in after_origin['changes'] if c.startswith('headers:')],
                         after_origin['changes'])

    def test_the_sid_moves_then_is_reported_gone_once(self):
        cf = self.trace['timelines']['cloudfront']
        self.assertEqual([s['title'] for s in cf if 'SID path → ?token' in s.get('did', '')], ['viewer-request function'])
        gone = [s['title'] for s in cf if s['hop'] == 'cloudfront' and 'SID ?token → gone' in s.get('did', '')]
        self.assertEqual(gone, ['Request to the origin'], 'the cache policy does not forward token')

    def test_lanes_track_the_token_move(self):
        lane = next(l for l in self.trace['lanes']['fastly'] if l['name'] == 'SID')
        values = [c['v'] for c in lane['cells']]
        self.assertIn('path', values)
        self.assertIn('?token', values)
        token = next(l for l in self.trace['lanes']['fastly'] if l['name'] == 'token')
        middle = [s['hop'] for s in self.trace['timelines']['fastly']].index('middle')
        self.assertTrue(token['cells'][middle]['fwd'], 'the middle receives ?token=')

    def test_no_sid_still_traces_both_edges(self):
        raw = raw_for(location='')
        raw['sr'] = {'status': 403, 'headers': {'x-streamrouter-decision': 'token:bff-jwt:invalid'}}
        trace = recorder.build(INPUT, raw, SOURCES)
        self.assertIsNone(trace['chosen'])
        self.assertEqual(trace['timelines']['fastly'][1]['status'], 'blocked')


class StoreOverrides(unittest.TestCase):
    VCL = 'table bl_tok {\n    "aaa": "1|0",\n}\n\ntable jwt_keys {\n    "k1": "secret",\n    "k2": "other",\n}\nsub vcl_recv {\n}\n'

    def test_change_add_delete_keep_line_count(self):
        out = instrument.override_tables(self.VCL, {'bl_tok': {'aaa': None, 'bbb': '2|0'}, 'jwt_keys': {'k2': 'x"y'}})
        self.assertEqual(out.count('\n'), self.VCL.count('\n'))
        tables = instrument.tables(out)
        self.assertEqual(tables['bl_tok'], {'bbb': '2|0'})
        self.assertEqual(tables['jwt_keys'], {'k1': 'secret', 'k2': 'x\\"y'})

    def test_unknown_table_is_an_error(self):
        with self.assertRaises(ValueError):
            instrument.override_tables(self.VCL, {'nope': {'a': '1'}})

    def test_instrument_applies_overrides(self):
        out = instrument.instrument(self.VCL, None, {'bl_tok': {'zzz': '1'}})
        self.assertIn('"zzz": "1"', out)


class FetchMarks(unittest.TestCase):
    VCL = ('sub vcl_fetch {\n  if (beresp.status == 403) {\n    set beresp.ttl = 10s;\n'
           '}\n  if (beresp.http.Set-Cookie) {\n    return (pass);\n  }\n  return(deliver);\n}\n'
           'sub vcl_deliver {\n  return(deliver);\n}\n')

    def test_every_fetch_return_records_ttl_and_decision(self):
        out = instrument.mark_fetch(self.VCL)
        self.assertEqual(out.count('\n'), self.VCL.count('\n'))
        self.assertIn('set req.http.X-Tiktok-Fetch = "pass"; return (pass);', out)
        self.assertIn('set req.http.X-Tiktok-Fetch = "deliver"; return(deliver);', out)
        # The `}` in column 0 inside vcl_fetch does not end it; vcl_deliver is left alone.
        self.assertEqual(out.count('X-Tiktok-TTL'), 2)


ORIGIN_BODY = '#EXTM3U\n#EXT-X-VERSION:6\nhls_360.m3u8\n'
REWRITTEN = '#EXTM3U\n#EXT-X-VERSION:6\n## Bedrock rewrited\nhls_360.m3u8\n'
MP_ORIGIN = {'id': 'mp-primary', 'domain': 'primary.mediapackagev2.eu-west-3.amazonaws.com', 'reached': True,
             'target': 'mp-group', 'shield': 'eu-west-3', 'updated': None,
             'group': {'id': 'mp-group', 'members': ['primary', 'backup'], 'failover': [404, 503], 'selection': 'media-quality-based'},
             'custom_headers': {'X-MediaPackageV2-CDNIdentifier': recorder.SECRET_MARK, 'x-cdn-host': 'middle-cf.example'}}


def lambda_event(returned='response'):
    return {'stage': 'origin-request', 'kind': 'lambda', 'name': 'rewriter', 'version': '70', 'published': True,
            'returned': returned, 'ms': 12, 'logs': [], 'source': '/snap/lambdas/rewriter-70/index.js'}


def middle_record(url, mode='sim'):
    path, _, query = url.partition('?')
    key = [path] + [kv for kv in query.split('&') if kv.startswith('start=')]
    response = {'status': 200, 'headers': {'cache-control': 'max-age=2'}, 'body': REWRITTEN, 'from': 'origin-request'}
    tr = cf_trace(url, key, url.split('&token=')[0], host=MIDDLE_HOST, origin=MP_ORIGIN,
                  pattern='/out/v1/6play/6play-*/*/hls-*.m3u8', policy=cache_policy('masters-hls', lo=600),
                  events=[lambda_event('skipped' if mode == 'predicted' else 'response')],
                  response=None if mode == 'predicted' else response)
    if mode == 'predicted':
        tr['response'] = tr['stored_response'] = None
    rec = {'mode': mode, 'trace': tr, 'answer': {'status': 200, 'headers': {'cache-control': 'max-age=2'}} if mode == 'predicted' else None,
           'origin_seen': []}
    if mode == 'sim':
        rec['origin_seen'] = [{'url': url.split('&token=')[0], 'host': '127.0.0.1:3186', 'headers': {}, 'status': 200,
                               'resp_headers': {'cache-control': 'max-age=2'}, 'body': ORIGIN_BODY, 'mode': 'stub'}]
    return rec


def falco_with_ttl(ttl='2.000', fetch='deliver', extra_subs=()):
    f = falco_ok()
    for sub in extra_subs:
        f['flows'].insert(4, flow(sub, line=500, url=PATH))
    f['flows'][-1]['req']['headers'].update({'x-tiktok-ttl': ttl, 'x-tiktok-fetch': fetch})
    return f


def raw_with_middle(query='start=1', falco=None):
    raw = raw_for(query)
    raw['falco'] = falco or falco_with_ttl()
    return raw


class MiddleTimeline(unittest.TestCase):
    def setUp(self):
        self.trace = recorder.build(INPUT, raw_with_middle(), SOURCES)

    def test_middle_parts_in_order(self):
        parts = [s['part'] for s in self.trace['timelines']['cloudfront'] if s['hop'] == 'middle']
        self.assertEqual(parts, ['received', 'behavior', 'cache', 'origin-req', 'origin-req', 'deliver'])

    def test_the_origin_sits_between_the_middle_and_its_answer(self):
        hops = [s['hop'] for s in self.trace['timelines']['cloudfront']]
        self.assertEqual(hops[hops.index('origin') - 1:hops.index('origin') + 2], ['middle', 'origin', 'middle'])

    def test_deliver_reports_the_rewrite(self):
        deliver = next(s for s in self.trace['timelines']['cloudfront'] if s['hop'] == 'middle' and s['part'] == 'deliver')
        self.assertIn('rewriter:70', deliver['summary'])
        self.assertIn('+1 −0 lines', deliver['summary'])
        self.assertEqual(deliver['env']['body'], REWRITTEN)

    def test_origin_group_and_shield_are_described(self):
        req = next(s for s in self.trace['timelines']['cloudfront'] if s['hop'] == 'middle' and s['title'] == 'Request to the origin')
        self.assertIn('group mp-group', req['summary'])
        self.assertIn('origin shield eu-west-3', req['summary'])

    def test_predicted_mode_runs_nothing(self):
        raw = raw_with_middle()
        raw['middle']['cloudfront'] = middle_record(f'{PATH}?start=1', mode='predicted')
        trace = recorder.build(INPUT, raw, SOURCES)
        lam = next(s for s in trace['timelines']['cloudfront'] if s['title'] == 'Lambda@Edge origin-request')
        self.assertIn('the real middle ran it', lam['summary'])
        self.assertNotIn('origin', [s['hop'] for s in trace['timelines']['cloudfront']])


class Ttl(unittest.TestCase):
    def test_cf_ttl(self):
        ttls = {'min': 600, 'default': 86400, 'max': 31536000}
        self.assertEqual(recorder.cf_ttl(ttls, {'cache-control': 'max-age=2'}, 200)[0], 600)
        self.assertEqual(recorder.cf_ttl(dict(ttls, min=0), {'cache-control': 'max-age=2'}, 200)[0], 2)
        self.assertEqual(recorder.cf_ttl(dict(ttls, min=0), {}, 200)[0], 86400)
        self.assertEqual(recorder.cf_ttl(dict(ttls, min=0), {'cache-control': 'no-store'}, 200)[0], 0)
        self.assertEqual(recorder.cf_ttl(ttls, {}, 404)[0], 10)
        self.assertIsNone(recorder.cf_ttl(None, {}, 200)[0])


class CacheLayers(unittest.TestCase):
    def test_layers_and_ttls(self):
        trace = recorder.build(INPUT, raw_with_middle(), SOURCES)
        fastly = trace['cache']['fastly']
        self.assertEqual([l['layer'] for l in fastly], ['fastly', 'middle'])
        self.assertEqual(fastly[0]['ttl'], 2.0)
        self.assertTrue(fastly[0]['stored'])
        self.assertEqual(fastly[1]['ttl'], 600)              # max-age=2 raised to MinTTL 600
        self.assertEqual(trace['cache']['cloudfront'][0]['ttl'], 2)    # MinTTL 0: max-age=2 as is

    def test_caching_disabled_means_no_lookup(self):
        raw = raw_with_middle()
        raw['middle']['cloudfront']['trace']['cache'].update(lookup=False, why='MaxTTL 0: CloudFront caches nothing on this behavior')
        trace = recorder.build(INPUT, raw, SOURCES)
        middle = trace['cache']['cloudfront'][-1]
        self.assertEqual((middle['layer'], middle['lookup'], middle['stored']), ('middle', False, False))

    def test_recv_pass_means_no_lookup(self):
        falco = falco_ok()
        falco['flows'] = [f for f in falco['flows'] if f.get('subroutine') != 'vcl_miss']
        falco['flows'].insert(4, flow('vcl_pass', line=600, url=PATH, bereq=PATH))
        trace = recorder.build(INPUT, raw_with_middle(falco=falco), SOURCES)
        self.assertFalse(trace['cache']['fastly'][0]['lookup'])

    def test_hit_for_pass_is_not_stored(self):
        trace = recorder.build(INPUT, raw_with_middle(falco=falco_with_ttl(fetch='pass')), SOURCES)
        self.assertTrue(trace['cache']['fastly'][0]['lookup'])
        self.assertFalse(trace['cache']['fastly'][0]['stored'])

    def test_a_falco_hit_is_noted(self):
        trace = recorder.build(INPUT, raw_with_middle(falco=falco_with_ttl(extra_subs=('vcl_hit',))), SOURCES)
        self.assertIn(recorder.FALCO_HIT_NOTE, trace['notes'])


class SecondViewer(unittest.TestCase):
    def first(self, query='start=1'):
        return recorder.build(dict(INPUT, query=query), raw_with_middle(query), SOURCES)

    def test_same_request_hits_the_edge(self):
        v1, v2 = self.first(), self.first()
        out = recorder.second_viewer(v1['cache'], v2, 1, v1['input'])
        fastly = out['replay']['edges']['fastly']
        self.assertEqual(fastly['served_by'], 'fastly')
        tl = out['timelines']['fastly']
        self.assertEqual([s['title'] for s in tl[-2:]], ['Cache HIT', 'Player receives'])
        self.assertEqual(tl[-2]['status'], 'ok')
        self.assertNotIn(recorder.FALCO_HIT_NOTE, out['notes'])

    def test_expired_edge_falls_to_the_middle(self):
        v1, v2 = self.first(), self.first()
        out = recorder.second_viewer(v1['cache'], v2, 5, v1['input'])
        rows = out['replay']['edges']['fastly']['rows']
        self.assertEqual([r['verdict'] for r in rows], ['expired', 'hit'])
        self.assertEqual([s['hop'] for s in out['timelines']['fastly'][-3:]], ['middle', 'fastly', 'player'])

    def test_another_query_under_the_same_key_is_flagged(self):
        # The Fastly key here ignores the query, as with the filter_except bug.
        v1, v2 = self.first('start=1'), self.first('start=2')
        out = recorder.second_viewer(v1['cache'], v2, 1, v1['input'])
        fastly = out['replay']['edges']['fastly']['rows'][0]
        self.assertEqual(fastly['verdict'], 'hit')
        self.assertTrue(fastly['wrong'])
        self.assertEqual(out['timelines']['fastly'][-2]['status'], 'warn')

    def test_a_different_key_lists_the_parts_that_differ(self):
        v1, v2 = self.first('start=1'), self.first('start=2')
        out = recorder.second_viewer(v1['cache'], v2, 1, v1['input'])
        middle = out['replay']['edges']['cloudfront']['rows'][-1]
        self.assertEqual(middle['verdict'], 'miss')
        self.assertEqual(middle['differs'], [1])
        self.assertEqual(middle['first_differs'], [1])

    def test_sids_compare_even_once_redacted_alike(self):
        v1 = self.first()
        raw = raw_with_middle()
        other = SID.replace('c2lnbmF0dXJl', 'b3RoZXJzaWc')
        raw['falco']['flows'][4]['req']['headers']['x-tiktok-hash'] = f'(null)|{PATH}?token={other}|{FASTLY}'
        v2 = recorder.build(INPUT, raw, SOURCES)
        out = recorder.second_viewer(v1['cache'], v2, 1, v1['input'])
        self.assertEqual(out['replay']['edges']['fastly']['rows'][0]['verdict'], 'miss')


if __name__ == '__main__':
    unittest.main(verbosity=1)
