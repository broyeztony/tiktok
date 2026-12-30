#!/usr/bin/env python3
# e2e_test.py — assertions for the token securization chain. Driven by run.sh (which starts
# the servers and exports the environment), but runnable alone against already-running ones.
#
# Environment:
#   SR_URL          stream-router base URL (http://127.0.0.1:7676)
#   FALCO_URL       falco simulate base URL; empty = skip the Fastly VCL tests
#   FALCO_OFF_URL   a second falco with token_config.enabled=false; empty = skip the validation-off cases
#   FALCO_GEO_URL   a third falco with geo-blocking on, viewer outside the whitelist; empty = skip
#   FALCO_GEO_IN_URL  a fourth falco with geo-blocking on, viewer inside the whitelist; empty = skip
#   E2E_PATH        manifest path under test
#   CLIENT_IP       IP the requests come from (must match the SID "ip" claim)
#   EDGE_HOST       Host header sent to the VCL
#   E2E_PROXY       "1" when falco runs with --proxy (real origin responses)
#   CF_URL          cf-simulate base URL; empty = skip the CloudFront tests
#   CF_EDGE_HOST    Host header sent to cf-simulate (the distribution alias)
#   E2E_SKIP_CF     "1" to skip the CloudFront checks
#   BFF_DIR         service-bedrock-bff checkout (the real srtoken minter lives there)
#   E2E_MINTER      "php" to mint with the BFF builder, "python" for the fallback; unset = auto
#   SECRET_STORE    secret_store.json fixture (frontauth + sid keys)
#   CDN_HOSTS_FILE  cfg_cdnHosts.json used to build the config store
#   ARTIFACT_DIR    where the SID fixture and logs are written
#   VOD_CF_URL, VOD_FALCO_URL  cf-simulate and falco on the $VOD_PROFILE VoD edges; empty = skip
#   VOD_FALCO_GEO_URL  a second VoD falco with geo-blocking on, viewer outside the whitelist (only
#                   when the VoD VCL has the geo snippet)
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from types import SimpleNamespace

from tiktok.cases import (ABSENT, BFF_MINTER, ALG_CONFUSION, CHAIN, CLOUDFRONT_FN, DENYLISTED, EXPIRED, FASTLY_VCL,
                   FINDING, FORGED, MINTED, OMITTED, SID, SIG_TAMPERED, SRTOKEN, STREAM_ROUTER, UNKNOWN_KEY,
                   VALID, WRONG_CLIENT, WRONG_RESOURCE, accept, case, reject)

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
FIXTURES = os.path.join(os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')), 'integration-tests', 'fixtures')
sys.path.insert(0, FIXTURES)
import mint_bff_token as bff  # noqa: E402  (byte-compatible with the BFF's StreamRouterTokenBuilder)

SR_URL = os.environ.get('SR_URL', 'http://127.0.0.1:7676').rstrip('/')
FALCO_URL = os.environ.get('FALCO_URL', '').rstrip('/')
FALCO_OFF_URL = os.environ.get('FALCO_OFF_URL', '').rstrip('/')
FALCO_GEO_URL = os.environ.get('FALCO_GEO_URL', '').rstrip('/')
FALCO_GEO_IN_URL = os.environ.get('FALCO_GEO_IN_URL', '').rstrip('/')
PATH = os.environ.get('E2E_PATH', '/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8')
CLIENT_IP = os.environ.get('CLIENT_IP', '127.0.0.1')
EDGE_HOST = os.environ.get('EDGE_HOST', 'edge-fastly-m6web.live.staging.6cloud.fr')
PROXY = os.environ.get('E2E_PROXY', '0') == '1'
SKIP_CF = os.environ.get('E2E_SKIP_CF', '0') == '1'
CF_URL = os.environ.get('CF_URL', '').rstrip('/')
CF_EDGE_HOST = os.environ.get('CF_EDGE_HOST', 'edge-cf-m6web.live.staging.6cloud.fr')
CF_SNAPSHOT = os.environ.get('CF_SNAPSHOT', os.path.join(FIXTURES, 'cloudfront'))
# A VoD edge pair (default: rtlde staging), replayed by run.sh from the $VOD_PROFILE delivery bundle
VOD_CF_URL = os.environ.get('VOD_CF_URL', '').rstrip('/')
VOD_CF_EDGE_HOST = os.environ.get('VOD_CF_EDGE_HOST', 'edge-cf.vod.staging.rtlde.bedrock.tech')
VOD_FALCO_URL = os.environ.get('VOD_FALCO_URL', '').rstrip('/')
VOD_FALCO_GEO_URL = os.environ.get('VOD_FALCO_GEO_URL', '').rstrip('/')
VOD_EDGE_HOST = os.environ.get('VOD_EDGE_HOST', 'edge-fastly.vod.staging.rtlde.bedrock.tech')
VOD_PATH = os.environ.get('VOD_PATH', '/rtlde/output/a/5/2/a523e0418f6765a51af578f415399e90cce63131/static/'
                          '1156136_5e999d23cd286d4ff62f6b5101eeb565_hbbtv_dash_upTo1080p_1080p_vbr_cae_drm_software.mpd')
BFF_DIR = os.path.expanduser(os.environ.get('BFF_DIR', '~/Documents/service-bedrock-bff'))
PHP_MINTER = os.path.join(FIXTURES, 'bff-minter', 'mint_bff_token.php')
SECRET_STORE = os.environ.get('SECRET_STORE', os.path.join(FIXTURES, 'secret_store.json'))
CDN_HOSTS_FILE = os.environ.get('CDN_HOSTS_FILE', os.path.join(FIXTURES, 'configs', 'cfg_cdnHosts.json'))
ARTIFACT_DIR = os.environ.get('ARTIFACT_DIR', os.path.join(HERE, '.local'))
SID_KEY_REF = os.environ.get('SID_KEY_REF', 'sid_key_bedrock_v1')
SID_TTL = int(os.environ.get('SID_TTL', '28800'))
try:   # the run settings run.sh chose, stamped into every result record
    SETTINGS = json.loads(os.environ.get('E2E_SETTINGS') or '{}')
except ValueError:
    SETTINGS = {}

REJECT_STATUSES = (401, 403, 498)
CONTENT_ID = PATH.split('/')[4]  # /out/v1/{customer}/{contentId}/... (cfg_urlFormats live_mpv2)

bff.SECRET_STORE = SECRET_STORE


def php_minter_ready():
    """The real builder needs php, its composer deps, and a service-bedrock-bff checkout."""
    return bool(shutil.which('php')
                and os.path.exists(os.path.join(FIXTURES, 'bff-minter', 'vendor', 'autoload.php'))
                and os.path.isdir(os.path.join(BFF_DIR, 'src')))


# Which minter produced the srtokens is part of what a green run means, so run.sh decides it and
# stamps it into the settings; unset, we work it out ourselves.
MINTER = os.environ.get('E2E_MINTER') or ('php' if php_minter_ready() else 'python')


# ---------------------------------------------------------------- helpers
def b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def unb64url(seg):
    return base64.urlsafe_b64decode(seg + '=' * (-len(seg) % 4))


def secret(name):
    with open(SECRET_STORE) as f:
        return json.load(f)[name]


def sid_key():
    """Stream Router base64-decodes the stored SID secret before signing (sid.go handleSid)."""
    return base64.b64decode(secret(SID_KEY_REF))


def php_mint(args):
    """Ask the BFF's own StreamRouterTokenBuilder for a token."""
    flags = [args.path, '--ip', args.ip, '--ttl', str(args.ttl), '--cc', args.cc,
             '--asn', args.asn, '--auth-method', args.auth_method, '--deviceid', args.deviceid,
             '--accountid', args.accountid, '--profileid', args.profileid,
             '--secret-store', SECRET_STORE, '--bff', BFF_DIR]
    if args.anonymous:
        flags.append('--anonymous')
    done = subprocess.run([PHP_MINTER] + flags, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise AssertionError(f'the BFF minter failed: {(done.stderr or done.stdout).strip()}')
    return done.stdout.strip()


def mint_srtoken(**overrides):
    """Mint a BFF srtoken (HS512) bound to PATH and CLIENT_IP unless overridden.

    Minted by the BFF's own builder when it is installed, by the stdlib reimplementation
    otherwise. Passing `key` forges the signature, which only the fallback can do.
    """
    args = SimpleNamespace(path=PATH, ip=CLIENT_IP, ttl=28800, asn='', cc='FR', anonymous=False,
                           auth_method='timestamp', deviceid='m6group_web|_luid_e2e-harness',
                           accountid='e2e-account', profileid='e2e-profile')
    key = overrides.pop('key', None)
    for k, v in overrides.items():
        setattr(args, k, v)
    if key is None and MINTER == 'php':
        return php_mint(args), vars(args)
    return bff.sign(bff.build_claims(args), key or bff.load_key('frontauth')), vars(args)


def jwt_parts(token):
    h, p, s = token.split('.')
    return json.loads(unb64url(h)), json.loads(unb64url(p)), s


def sign_hs256(claims, key):
    header = b64url(json.dumps({'alg': 'HS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
    payload = b64url(json.dumps(claims, separators=(',', ':')).encode())
    sig = hmac.new(key, f'{header}.{payload}'.encode(), hashlib.sha256).digest()
    return f'{header}.{payload}.{b64url(sig)}'


def mint_srtoken_hs256():
    """The claims of a valid srtoken, re-signed HS256 with the real frontauth key.

    The source declares algo HS512; this is the downgrade the validator does not refuse.
    """
    srtoken, _ = mint_srtoken()
    _, claims, _ = jwt_parts(srtoken)
    return sign_hs256(claims, bff.load_key('frontauth'))


def tamper(token):
    """Corrupt the first signature character. (The last one only carries base64 padding bits
    for 32- and 64-byte HMACs, so changing it would decode to the very same signature.)"""
    head, sig = token.rsplit('.', 1)
    return f"{head}.{'A' if sig[0] != 'A' else 'B'}{sig[1:]}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get(url, headers=None):
    """GET without following redirects. Returns (status, lowercase-header dict, body bytes)."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=30) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


def stream_router(srtoken=None, path=PATH):
    url = f'{SR_URL}{path}'
    if srtoken is not None:
        url += '?' + urllib.parse.urlencode({'srtoken': srtoken})
    return http_get(url)


def decision(headers):
    return headers.get('x-streamrouter-decision', '')


def falco(path_with_token, base=None, host=None, headers=None):
    """Ask the VCL simulator. Returns (edge status, list of subroutines traversed, body).

    Without --proxy falco answers 200 with a JSON trace; the edge decision is
    client_response.status_code. With --proxy the HTTP response is the real one.
    """
    status, headers, body = http_get(f'{base or FALCO_URL}{path_with_token}', {'Host': host or EDGE_HOST, **(headers or {})})
    if PROXY:
        return status, None, body
    trace = json.loads(body)
    subs = [flow['subroutine'] for flow in trace.get('flows', [])]
    return trace['client_response']['status_code'], subs, trace


def cloudfront(path_with_token, headers=None, base=None, host=None):
    """Ask the CloudFront simulator. Returns (edge status, trace or None, body).

    Symmetrical with falco(): without --proxy cf-simulate answers 200 with a JSON trace whose
    client_response.status_code is the edge decision, and contacts no origin. With --proxy the
    HTTP response is the real one, from whichever origin the matched behavior targets.
    """
    status, resp_headers, body = http_get(f'{base or CF_URL}{path_with_token}',
                                          dict({'Host': host or CF_EDGE_HOST}, **(headers or {})))
    if PROXY:
        # The body is the origin's; the routing decision rides in x-cf-simulate.
        return status, json.loads(resp_headers.get('x-cf-simulate', '{}')), body
    trace = json.loads(body)
    return trace['client_response']['status_code'], trace, body


_LIVE = {}


def live_sid(path=None):
    """The real srtoken -> 302 -> SID round-trip, minted on first use and shared afterwards.

    Every test that needs a genuine SID calls this instead of relying on another test having run
    first, so any single test is runnable alone. The canonical path's result is also written to
    .local/sid_fixture.json for the Jest test and for manual curls; it is never read back, since a
    SID minted by an earlier run would fail this run's iat assertion.
    """
    path = path or PATH
    if path not in _LIVE:
        srtoken, claims = mint_srtoken(path=path)
        status, headers, _ = stream_router(srtoken, path)
        v = {'status': status, 'headers': headers, 'srtoken': srtoken, 'srtoken_args': claims,
             'path': path}
        location = headers.get('location', '')
        loc_path = urllib.parse.urlsplit(location).path
        if status == 302 and loc_path.endswith(path):
            v['location'] = location
            v['edge_host'] = urllib.parse.urlsplit(location).hostname
            v['sid'] = loc_path[1:len(loc_path) - len(path)]
            if path == PATH:
                v['fixture'] = write_fixture(v)
        _LIVE[path] = v
    return _LIVE[path]


def require_sid(path=None):
    """live_sid() or fail the caller: no edge assertion means anything without a genuine SID."""
    v = live_sid(path)
    if 'sid' not in v:
        raise AssertionError('no SID available: stream-router answered '
                             f"{v['status']} {decision(v['headers'])}")
    return v


def write_fixture(v):
    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    path = os.path.join(ARTIFACT_DIR, 'sid_fixture.json')
    with open(path, 'w') as f:
        json.dump({'sid': v['sid'], 'key_b64': secret(SID_KEY_REF), 'key_ref': SID_KEY_REF,
                   'path': v['path'], 'content_id': CONTENT_ID, 'client_ip': CLIENT_IP,
                   'edge_host': v['edge_host'], 'location': v['location'],
                   'srtoken': v['srtoken']}, f, indent=2)
    os.chmod(path, 0o600)
    return path


def other_customer_path(path=None):
    """A manifest path on another customer, outside the distribution's 6play behavior pattern."""
    path = path or PATH
    segments = path.split('/')
    segments[3] = 'rtlhu' if segments[3] != 'rtlhu' else '6play'
    segments[4] = 'rtlhu-rtl' if segments[3] == 'rtlhu' else '6play-m6'
    return '/'.join(segments)


def kvs_signing_keys():
    """The SID keys the CloudFront store actually offers, as {name: key bytes}.

    Read from the snapshot rather than from secret_store.json: which keys the edge will accept is
    the edge's business, and the two stores are allowed to differ during a rotation.
    """
    with open(os.path.join(CF_SNAPSHOT, 'snapshot.json')) as f:
        snapshot = json.load(f)
    store_file = next(iter(snapshot['stores'])).rsplit('/', 1)[-1] + '.json'
    with open(os.path.join(CF_SNAPSHOT, 'kvs', store_file)) as f:
        store = json.load(f)
    token_config = json.loads(store['token_config'])
    if 'keys' in token_config:                   # synced: the keys sit in token_config, read once (cdn-video #340)
        return {name: base64.b64decode(k['key']) for name, k in token_config['keys'].items()}
    names = token_config.get('tokens', [])
    return {name: base64.b64decode(json.loads(store[name])['key']) for name in names if name in store}


def other_path(path=None):
    """A sibling manifest path on another channel, for the r_hash and sub binding cases.

    Derived from the path under test so it is always a different resource, whichever path was
    chosen (hardcoding one would silently become a same-path case when that path is the one
    configured).
    """
    path = path or PATH
    segments = path.split('/')
    segments[4] = '6play-w9' if segments[4] != '6play-w9' else '6play-m6'
    return '/'.join(segments)


def scope_dir(path=None):
    """The directory a SID minted for path opens: its scope (the manifest path) minus the file."""
    return (path or PATH).rsplit('/', 1)[0] + '/'


def other_endpoint_path(path=None):
    """The same channel's manifest under another endpoint: same customer and content id (so the
    same sub), another scope directory."""
    segments = (path or PATH).split('/')
    segments[5] = 'cmaf_other' if segments[5] != 'cmaf_other' else 'cmaf_q2hyb21h'
    return '/'.join(segments)


# Paths that start with the scope directory and climb out of it, plain and percent-encoded
DOT_SEGMENT_ESCAPES = ('../../6play-w9/cmaf_q2hyb21h/x.m3u8', '%2e%2e/%2e%2e/6play-w9/cmaf_q2hyb21h/x.m3u8')

# A media segment in the manifest's directory; no such file exists, so only the edge decision is
# asserted (trace mode)
SEGMENT = 'segment_1700000000_1.mp4'

NOT_DEPLOYED_NOTE = ('fails against an edge that still binds on sub vs the 4th path segment; run '
                     'it with --snippet / --cf-function on a local cdn-video build')
SCOPE2_NOTE = ('Stream Router signs scope2 from stream-router #123 on; fails against an edge without '
               'cdn-video #337: run it with --snippet / --cf-function on a local cdn-video build')
SCOPE2_CF_NOTE = (SCOPE2_NOTE + '. The m6web staging edge runs the pivot-token-e2e build, and its store does not '
                  'verify a SID with the protected build (segment in scope fails the same way): the CloudFront '
                  'proof is scenarios/yospace-scope2.yaml, on the videoland prod protected store')


def yospace_claims(claims, scope2=None):
    """The claims of a Yospace SID: scope is its /csm/ manifest, scope2 the folder of its segments."""
    return dict(claims, scope=f'/csm/extlive/m6web,{CONTENT_ID}-dash.mpd', scope2=scope2 or scope_dir())


# ---------------------------------------------------------------- 0: where the srtoken comes from
@unittest.skipUnless(php_minter_ready(), 'the BFF minter is not installed (make e2e-minter)')
class BffMinter(unittest.TestCase):
    """The real StreamRouterTokenBuilder, run out of a service-bedrock-bff checkout.

    Everything downstream is only as good as the token it is fed. This group is what stops the
    harness from testing a token shape the BFF stopped producing."""

    @case(token=SRTOKEN, fault=VALID, validator=BFF_MINTER, origin=MINTED,
          expect=accept(),
          proves="the stdlib fallback rebuilds the BFF builder's own token byte for byte, so a "
                 'change to the PHP breaks the harness here rather than silently downstream')
    def test_bff_srtoken_valid(self):
        args = SimpleNamespace(path=PATH, ip=CLIENT_IP, ttl=28800, asn='', cc='FR', anonymous=False,
                               auth_method='timestamp', deviceid='m6group_web|_luid_e2e-harness',
                               accountid='e2e-account', profileid='e2e-profile')
        real = php_mint(args)
        header, claims, _ = jwt_parts(real)
        self.assertEqual(header, {'typ': 'JWT', 'alg': 'HS512'}, 'header shape changed')

        # geo is filtered by the builder to exactly these keys; the minter feeds it an extra one.
        self.assertEqual(set(claims['geo']), {'asn', 'country_code', 'ip', 'is_anonymous'},
                         f"geo claim shape changed: {sorted(claims['geo'])}")
        self.assertEqual(claims['r_hash'], hashlib.sha1(PATH.encode()).hexdigest())

        # Build the claims the fallback's own way from the same inputs — not from the real
        # token's claims, which would prove only that re-signing works and would miss a change
        # of claim set or order. Only the clock is borrowed.
        real_claims = json.loads(unb64url(real.split('.')[1]), object_pairs_hook=OrderedDict)
        mine = bff.build_claims(args)
        mine['iat'], mine['exp'] = real_claims['iat'], real_claims['exp']
        rebuilt = bff.sign(mine, bff.load_key('frontauth'))
        self.assertEqual(rebuilt, real,
                         'the stdlib minter no longer reproduces the BFF builder byte for byte.\n'
                         f'  builder: {json.dumps(real_claims)}\n'
                         f'  fallback: {json.dumps(mine)}\n'
                         '  compare fixtures/mint_bff_token.py with StreamRouterTokenBuilder.php')
        print(f'\n  minted by the BFF builder, reproduced byte for byte '
              f"({', '.join(claims)})", file=sys.stderr)


# ---------------------------------------------------------------- 0: the whole chain in one test
class FullChain(unittest.TestCase):
    """One request walked end to end: mint -> Stream Router -> the edge the redirect actually named
    -> manifest body. The step-by-step groups below prove each validator in isolation; this proves
    they compose, on the real hosts, and is the test to run when you want a yes/no on the pipeline."""

    @case(token=SRTOKEN, fault=VALID, validator=CHAIN, origin=MINTED,
          expect=accept(status=200, body='manifest'),
          proves='a minted srtoken reaches a real manifest through whichever edge the redirect named')
    def test_chain_bff_to_manifest(self):
        srtoken, _ = mint_srtoken()
        status, headers, _ = stream_router(srtoken)
        self.assertEqual(status, 302, f'stream-router refused the token: {decision(headers)}')

        location = headers.get('location', '')
        split = urllib.parse.urlsplit(location)
        edge_host, sid_path = split.hostname, split.path
        self.assertTrue(sid_path.endswith(PATH), f'unexpected redirect target: {location}')
        sid = sid_path[1:len(sid_path) - len(PATH)]
        self.assertTrue(sid.count('.') == 2, f'the redirect carries no path SID: {location}')

        if PROXY:
            where, url, host = f'falco proxying the m6web VCL (redirect named {edge_host})', f'{FALCO_URL}{sid_path}', EDGE_HOST
        else:
            where, url, host = f'the staging edge {edge_host}', f'https://{edge_host}{sid_path}', edge_host

        edge_status, edge_headers, body = http_get(url, {'Host': host})
        self.assertEqual(edge_status, 200, f'{where} answered {edge_status}: {body[:200]!r}')
        self.assertTrue(body.startswith(b'#EXTM3U') or body.lstrip()[:5] in (b'<?xml', b'<MPD '),
                        f'{where} returned no manifest: {body[:120]!r}')
        print(f'\n  chain OK: srtoken -> 302 {edge_host} -> SID -> {where} -> '
              f'{edge_headers.get("content-type", "?")} ({len(body)} bytes)', file=sys.stderr)


# ---------------------------------------------------------------- 1+3: BFF token -> Stream Router
class StreamRouterInbound(unittest.TestCase):
    """srtoken validation: signature, expiry, r_hash, geo.ip; then the SID redirect."""

    def assertRejected(self, srtoken, reason, path=PATH):
        status, headers, _ = stream_router(srtoken, path)
        self.assertIn(status, REJECT_STATUSES, f'expected a rejection, got {status} {decision(headers)}')
        self.assertNotIn('location', headers)
        self.assertEqual(decision(headers).split('|')[:2], ['Unauthorized', reason], decision(headers))

    @case(token=SRTOKEN, fault=VALID, validator=STREAM_ROUTER, origin=MINTED,
          expect=accept(status=302),
          proves='a valid srtoken becomes a 302 whose SID is HS256-signed with the real key and bound '
                 'to this request (iss, sub, scope, ip, exp and the propagated account/device claims)')
    def test_sr_srtoken_valid(self):
        v = live_sid()
        self.assertEqual(v['status'], 302, f"{v['status']} {decision(v['headers'])}")
        self.assertTrue(decision(v['headers']).startswith('Redirect|'), decision(v['headers']))
        self.assertIn('sid', v, f"Location does not embed a path SID: {v['headers'].get('location')}")

        with open(CDN_HOSTS_FILE) as f:
            sid_hosts = {h['host'] for h in json.load(f).values() if h.get('sid')}
        self.assertIn(v['edge_host'], sid_hosts, 'redirected to a CDN host without SID config')

        header, claims, sig = jwt_parts(v['sid'])
        self.assertEqual(header['alg'], 'HS256')
        expected = sign_hs256(claims, sid_key()).rsplit('.', 1)[1]
        # Re-sign the exact payload bytes stream-router emitted, not our own serialization.
        signing_input = v['sid'].rsplit('.', 1)[0].encode()
        ours = b64url(hmac.new(sid_key(), signing_input, hashlib.sha256).digest())
        self.assertTrue(hmac.compare_digest(ours, sig), f'SID not signed with {SID_KEY_REF}')
        del expected

        now = int(time.time())
        self.assertEqual(claims['iss'], urllib.parse.urlsplit(SR_URL).netloc)
        self.assertEqual(claims['sub'], CONTENT_ID)
        self.assertEqual(claims['scope'], PATH)
        self.assertEqual(claims['ip'], CLIENT_IP)
        self.assertTrue(now - 120 <= claims['iat'] <= now + 5, claims['iat'])
        self.assertTrue(now < claims['exp'] <= now + SID_TTL + 5, claims['exp'])
        for name in ('accountid', 'deviceid', 'auth_method'):
            self.assertEqual(claims[name], v['srtoken_args'][name], name)

        print(f"\n  SID fixture -> {v['fixture']}\n  redirect  -> {v['edge_host']}", file=sys.stderr)

    @case(token=SRTOKEN, fault=VALID, validator=STREAM_ROUTER, origin=MINTED, variant='same /24',
          expect=accept(status=302),
          proves='an srtoken minted for a neighbour address in the same /24 is still accepted, so NAT '
                 'and mobile re-addressing do not break playback')
    def test_sr_srtoken_valid_same_subnet(self):
        parts = CLIENT_IP.split('.')
        sibling = '.'.join(parts[:3] + [str((int(parts[3]) + 1) % 254 + 1)])
        srtoken, _ = mint_srtoken(ip=sibling)
        status, headers, _ = stream_router(srtoken)
        self.assertEqual(status, 302, f'/24 sibling {sibling} rejected: {decision(headers)}')

    @case(token=SRTOKEN, fault=ABSENT, validator=STREAM_ROUTER, origin=OMITTED,
          expect=reject(reason='token:frontauth:missing'),
          proves='strict mode refuses a request carrying no srtoken at all')
    def test_sr_srtoken_absent(self):
        status, headers, _ = stream_router(None)
        self.assertIn(status, REJECT_STATUSES)
        self.assertEqual(decision(headers).split('|')[:2], ['Unauthorized', 'token:frontauth:missing'])

    @case(token=SRTOKEN, fault=SIG_TAMPERED, validator=STREAM_ROUTER, origin=FORGED,
          expect=reject(reason='token:bff-jwt:invalid_signature'),
          note='a corrupt signature is not something the BFF minter can emit',
          proves='an srtoken with one corrupted signature character is refused')
    def test_sr_srtoken_sig_tampered(self):
        srtoken, _ = mint_srtoken()
        self.assertRejected(tamper(srtoken), 'token:bff-jwt:invalid_signature')

    @case(token=SRTOKEN, fault=UNKNOWN_KEY, validator=STREAM_ROUTER, origin=FORGED,
          expect=reject(reason='token:bff-jwt:invalid_signature'),
          note='signing with a foreign key is by definition not what the BFF minter does',
          proves='an srtoken signed with a key Stream Router does not know is refused')
    def test_sr_srtoken_unknown_key(self):
        srtoken, _ = mint_srtoken(key=os.urandom(64))
        self.assertRejected(srtoken, 'token:bff-jwt:invalid_signature')

    @case(token=SRTOKEN, fault=EXPIRED, validator=STREAM_ROUTER, origin=MINTED,
          expect=reject(reason='token:bff-jwt:expired'),
          proves='an srtoken past its exp is refused before any SID is issued')
    def test_sr_srtoken_expired(self):
        srtoken, _ = mint_srtoken(ttl=-60)
        self.assertRejected(srtoken, 'token:bff-jwt:expired')

    @case(token=SRTOKEN, fault=WRONG_RESOURCE, validator=STREAM_ROUTER, origin=MINTED,
          expect=reject(reason='token:bff-jwt:invalid'),
          proves='an srtoken minted for another manifest path is refused through r_hash, so a URL '
                 'cannot be reused for another stream')
    def test_sr_srtoken_wrong_resource(self):
        srtoken, _ = mint_srtoken(path=other_path())
        self.assertRejected(srtoken, 'token:bff-jwt:invalid')

    @case(token=SRTOKEN, fault=WRONG_CLIENT, validator=STREAM_ROUTER, origin=MINTED,
          expect=reject(reason='token:bff-jwt:invalid'),
          proves='an srtoken minted for an address outside the client /24 is refused through geo.ip, '
                 'so a URL cannot be shared with another network')
    def test_sr_srtoken_wrong_client(self):
        other = '10.99.99.1' if not CLIENT_IP.startswith('10.99.99.') else '172.31.0.1'
        srtoken, _ = mint_srtoken(ip=other)
        self.assertRejected(srtoken, 'token:bff-jwt:invalid')
    @case(token=SRTOKEN, fault=WRONG_CLIENT, validator=STREAM_ROUTER, origin=MINTED,
          variant='address family switch', status=FINDING,
          expect=reject(reason='token:bff-jwt:invalid'),
          note='prod 2026-12-09: the BFF copies geo.ip from the login token, so a viewer whose login and '
               'playback use two address families gets 498 (87 % of the Hisense TVs on IPv6). Fails when '
               'the SR accepts the ISP (ASN) of the claim: then flip expect to accept',
          proves='an srtoken whose geo.ip is IPv6 is refused from an IPv4 client of the same home: the SR '
                 'compares /24 and /64 only within one address family')
    def test_sr_srtoken_wrong_client_family_switch(self):
        srtoken, _ = mint_srtoken(ip='2001:db8:6:1::1' if ':' not in CLIENT_IP else '192.0.2.10')
        self.assertRejected(srtoken, 'token:bff-jwt:invalid')

    @case(token=SRTOKEN, fault=ALG_CONFUSION, validator=STREAM_ROUTER, origin=FORGED,
          status=FINDING, expect=accept(status=302),
          note='the BFF minter only ever emits HS512',
          proves='an srtoken signed HS256 with the frontauth key is accepted although the source '
                 'declares algo HS512: the declared algorithm is logged, not enforced')
    def test_sr_srtoken_alg_confusion(self):
        status, headers, _ = stream_router(mint_srtoken_hs256())
        self.assertEqual(status, 302, f'HS256 srtoken refused: {decision(headers)}')


# ---------------------------------------------------------------- 4a: SID -> Fastly VCL (falco)
@unittest.skipUnless(FALCO_URL, 'FALCO_URL not set')
class FastlyVCL(unittest.TestCase):
    """The generated m6web VCL (jwt-recv snippet) validating the SID in the path."""

    def setUp(self):
        self.sid = require_sid()['sid']
        _, self.claims, _ = jwt_parts(self.sid)

    def assertEdgeStatus(self, path_with_token, expected):
        status, subs, body = falco(path_with_token)
        self.assertEqual(status, expected, f'edge answered {status}; subs={subs}')
        return subs, body

    def assertVclRefused(self, path_with_token):
        """A 403 from the VCL itself. falco fetches accepted requests from the origin, whose own
        403 (no such channel, endpoint or segment on staging) would otherwise pass for a refusal."""
        subs, _ = self.assertEdgeStatus(path_with_token, 403)
        if not PROXY:
            self.assertIn('vcl_error', subs, f'the 403 came from the origin, not the VCL; subs={subs}')

    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=MINTED,
          expect=accept(status=200),
          proves='the SID Stream Router issued passes the m6web VCL and is stripped before the '
                 'origin fetch')
    def test_fastly_sid_valid(self):
        subs, body = self.assertEdgeStatus(f'/{self.sid}{PATH}', 200)
        if PROXY:
            head = body[:64]
            self.assertTrue(head.startswith(b'#EXTM3U') or b'<MPD' in body[:512] or head.startswith(b'<?xml'),
                            f'origin did not return a manifest: {head!r}')
        else:
            self.assertNotIn('vcl_error', subs)
            self.assertIn('vcl_hash', subs)
            self.assertEqual(body['flows'][-1]['req']['url'], PATH, 'token was not stripped before the origin fetch')

    @case(token=SID, fault=SIG_TAMPERED, validator=FASTLY_VCL, origin=FORGED,
          expect=reject(status=403), note='Stream Router always signs with the real key',
          proves='a SID with one corrupted signature character gets a 403')
    def test_fastly_sid_sig_tampered(self):
        self.assertEdgeStatus(f'/{tamper(self.sid)}{PATH}', 403)

    @case(token=SID, fault=UNKNOWN_KEY, validator=FASTLY_VCL, origin=FORGED,
          expect=reject(status=403), note='the signing key is not ours to choose',
          proves='a SID signed with a key absent from the edge dictionary (jwt_keys) gets a 403')
    def test_fastly_sid_unknown_key(self):
        forged = sign_hs256(self.claims, os.urandom(32))
        self.assertEdgeStatus(f'/{forged}{PATH}', 403)

    @case(token=SID, fault=EXPIRED, validator=FASTLY_VCL, origin=FORGED,
          expect=reject(status=403),
          note='the SID TTL is eight hours, so an expired SID cannot be obtained from Stream Router '
               'inside a test run',
          proves='a correctly signed SID past its exp gets a 403, so the VCL checks expiry and not '
                 'only the signature')
    def test_fastly_sid_expired(self):
        expired = dict(self.claims, exp=int(time.time()) - 60)
        self.assertEdgeStatus(f'/{sign_hs256(expired, sid_key())}{PATH}', 403)

    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED,
          expect=reject(status=403),
          proves='a manifest URL with no token segment gets a 403')
    def test_fastly_sid_absent(self):
        self.assertEdgeStatus(PATH, 403)

    @case(token=SID, fault=ALG_CONFUSION, validator=FASTLY_VCL, origin=FORGED,
          expect=reject(status=403), note='an alg:none token cannot come out of Stream Router',
          proves='an alg:none SID is refused: the VCL always recomputes an HMAC and compares')
    def test_fastly_sid_alg_confusion(self):
        header = b64url(b'{"alg":"none","typ":"JWT"}')
        payload = b64url(json.dumps(self.claims, separators=(',', ':')).encode())
        self.assertEdgeStatus(f'/{header}.{payload}.AAAA{PATH}', 403)
    @case(token=SID, fault=WRONG_RESOURCE, validator=FASTLY_VCL, origin=MINTED,
          expect=reject(status=403),
          proves="a SID legitimately minted for another channel is refused on this channel's "
                 "path: the path is outside the SID's scope directory, as on CloudFront")
    def test_fastly_sid_wrong_resource(self):
        elsewhere = require_sid(other_path())
        _, claims, _ = jwt_parts(elsewhere['sid'])
        self.assertNotEqual(claims['sub'], CONTENT_ID, 'the two paths name the same channel')
        self.assertEdgeStatus(f"/{elsewhere['sid']}{PATH}", 403)

    @case(token=SID, fault=WRONG_RESOURCE, validator=FASTLY_VCL, origin=MINTED,
          variant='other endpoint', expect=reject(status=403), note=NOT_DEPLOYED_NOTE,
          proves="a SID minted for the same channel's manifest under another endpoint is refused: "
                 'the binding is the scope directory (customer, content id and endpoint), not sub')
    def test_fastly_sid_wrong_resource_other_endpoint(self):
        elsewhere = require_sid(other_endpoint_path())
        _, claims, _ = jwt_parts(elsewhere['sid'])
        self.assertEqual(claims['sub'], CONTENT_ID, 'the two paths should name the same channel')
        self.assertVclRefused(f"/{elsewhere['sid']}{PATH}")

    @case(token=SID, fault=WRONG_RESOURCE, validator=FASTLY_VCL, origin=MINTED,
          variant='dot segment', expect=reject(status=403),
          note=NOT_DEPLOYED_NOTE + '. Encoded form only: falco\'s HTTP server redirects a plain .. '
               'path before the VCL sees it, and decodes %2e, so the VCL meets a raw ..',
          proves="a path that starts in the SID's scope directory and climbs out of it with "
                 '%2e%2e is refused')
    def test_fastly_sid_wrong_resource_dot_segment(self):
        self.assertVclRefused(f'/{self.sid}{scope_dir()}{DOT_SEGMENT_ESCAPES[1]}')

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=MINTED, variant='segment in scope',
          expect=accept(), note=NOT_DEPLOYED_NOTE,
          proves="a media segment in the manifest's directory passes with the SID issued for the "
                 'manifest, cached without the SID in its key while the origin still gets ?token=')
    def test_fastly_sid_valid_segment_in_scope(self):
        # The status is the origin's (the segment does not exist there): assert the VCL decision
        segment = f'{scope_dir()}{SEGMENT}'
        _, subs, body = falco(f'/{self.sid}{segment}')
        self.assertNotIn('vcl_error', subs, f'the VCL refused the segment; subs={subs}')
        self.assertNotIn('vcl_pass', subs, 'a segment carrying a SID should be cacheable')
        url_at = {f['subroutine']: f for f in body['flows']}
        self.assertEqual(url_at['vcl_hash']['req']['url'], segment, 'the SID is in the cache key')
        self.assertEqual(url_at['vcl_fetch']['bereq']['url'], f'{segment}?token={self.sid}',
                         'the origin did not get the SID as ?token=')

    def sid_headers(self, flow, part='req'):
        """The X-Sid-* headers (jwt_recv.vcl, logged as sid_*) of one falco flow, by lowercase name."""
        return {k.lower(): v for k, v in ((flow.get(part) or {}).get('headers') or {}).items()
                if k.lower().startswith('x-sid-')}

    @unittest.skipIf(PROXY, 'the trace of the flows is only in the simulator answer')
    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=MINTED, variant='log fields',
          expect=accept(status=200),
          proves="the SID's accountid, deviceid and iat reach the access log (X-Sid-*, checked true) "
                 'and not the origin')
    def test_fastly_sid_valid_log_fields(self):
        _, subs, body = falco(f'/{self.sid}{PATH}')
        self.assertNotIn('vcl_error', subs, f'the VCL refused the SID; subs={subs}')
        logged = self.sid_headers(body['flows'][-1])
        self.assertEqual(logged.get('x-sid-accountid', ''), str(self.claims.get('accountid', '')))
        self.assertEqual(logged.get('x-sid-deviceid', ''), str(self.claims.get('deviceid', '')))
        self.assertEqual(logged.get('x-sid-iat', ''), str(self.claims.get('iat', '')))
        self.assertEqual(logged.get('x-sid-checked'), 'true')
        # vcl_fetch: the request the origin gets (a vcl_miss / vcl_pass flow is taken before its snippets run)
        fetch = {f['subroutine']: f for f in body['flows']}.get('vcl_fetch')
        self.assertIsNotNone(fetch, f'no origin fetch in the trace; subs={subs}')
        self.assertEqual(self.sid_headers(fetch, 'bereq'), {}, 'X-Sid-* headers reached the origin')

    @unittest.skipIf(PROXY, 'the trace of the flows is only in the simulator answer')
    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='log fields sent by the viewer',
          expect=reject(status=403),
          proves='X-Sid-* headers a viewer sends never reach the access log: no SID, no account logged')
    def test_fastly_sid_absent_log_fields_forged(self):
        _, subs, body = falco(PATH, headers={'X-Sid-Accountid': 'forged', 'X-Sid-Checked': 'true'})
        self.assertIn('vcl_error', subs, f'a manifest without SID should get the VCL 403; subs={subs}')
        self.assertEqual(self.sid_headers(body['flows'][-1]), {})

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='segment in scope2',
          expect=accept(), note=SCOPE2_NOTE,
          proves="a segment outside a Yospace SID's scope (its /csm/ manifest) passes when it sits in "
                 'the folder of its scope2 claim')
    def test_fastly_sid_valid_segment_in_scope2(self):
        sid = sign_hs256(yospace_claims(self.claims), sid_key())
        _, subs, _ = falco(f'/{sid}{scope_dir()}{SEGMENT}')
        self.assertNotIn('vcl_error', subs, f'the VCL refused a segment in scope2; subs={subs}')

    @case(token=SID, fault=WRONG_RESOURCE, validator=FASTLY_VCL, origin=FORGED, variant='scope2 other channel',
          expect=reject(status=403), note=SCOPE2_NOTE,
          proves="scope2 opens its own folder only: a Yospace SID is refused on another channel's segment")
    def test_fastly_sid_wrong_resource_scope2(self):
        sid = sign_hs256(yospace_claims(self.claims), sid_key())
        self.assertVclRefused(f'/{sid}{scope_dir(other_path())}{SEGMENT}')

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='media segment',
          expect=reject(status=403), note=NOT_DEPLOYED_NOTE,
          proves='a media segment with no SID gets a 403: segments are validated like manifests, '
                 'as on CloudFront')
    def test_fastly_sid_absent_media_segment(self):
        self.assertVclRefused(f'{scope_dir()}{SEGMENT}')

    @unittest.skipIf(PROXY, 'the VCL decision is hidden behind the origin response in proxy mode')
    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='no scope claim',
          expect=accept(),
          note='Stream Router always stamps scope, so a token without one has to be built by hand',
          proves='a SID carrying no scope is not bound to a path: the resource check fails open, as '
                 'on CloudFront')
    def test_fastly_sid_valid_no_scope(self):
        without_scope = {k: v for k, v in self.claims.items() if k != 'scope'}
        # The status is the origin's (the other channel may not exist there): assert the VCL let
        # the request through to the cache lookup instead
        _, subs, _ = falco(f'/{sign_hs256(without_scope, sid_key())}{other_path()}')
        self.assertNotIn('vcl_error', subs, f'the VCL refused a SID with no scope; subs={subs}')
        self.assertIn('vcl_hash', subs, f'the request did not reach the cache lookup; subs={subs}')

    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='no sub claim',
          expect=accept(status=200),
          note='Stream Router always stamps sub, so a token without one has to be built by hand',
          proves='a SID carrying no sub is served: the binding reads scope, not sub, so a token '
                 'shape without sub keeps playing')
    def test_fastly_sid_valid_no_sub(self):
        without_sub = {k: v for k, v in self.claims.items() if k != 'sub'}
        subs, _ = self.assertEdgeStatus(f'/{sign_hs256(without_sub, sid_key())}{PATH}', 200)
        if not PROXY:
            self.assertNotIn('vcl_error', subs, 'the VCL refused a SID with no sub')

    @unittest.skipIf(PROXY, 'the VCL decision is hidden behind the origin response in proxy mode')
    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='short path',
          expect=accept(),
          note='no real manifest path is this short; the point is that the binding reads no '
               'content id segment from the path',
          proves='a path with no content id segment is served when it sits in the scope directory: '
                 'the binding only compares the path with the scope claim')
    def test_fastly_sid_valid_short_path(self):
        short = '/short/path.m3u8'
        status, subs, _ = falco(f'/{sign_hs256(dict(self.claims, scope=short), sid_key())}{short}')
        self.assertNotEqual(status, 403, f'the VCL refused a token-bearing short path; subs={subs}')
        self.assertNotIn('vcl_error', subs, f'the VCL raised an error; subs={subs}')

    @case(token=SID, fault=WRONG_CLIENT, validator=FASTLY_VCL, origin=FORGED,
          expect=accept(status=200),
          note="Stream Router only ever stamps the requester's own address into ip, so a claim "
               'naming another network has to be built by hand. Deliberate, not a gap: a viewer on '
               'a train or switching between mobile cells changes address mid-stream, and the SID '
               'has to survive that. The ip claim is there for analytics and forensics, and the '
               'binding that does hold is on the way in, where the srtoken is checked against the '
               "client's /24 (test_sr_srtoken_wrong_client).",
          proves='a SID whose ip claim names another network is still served, so a viewer whose '
                 'address changes mid-stream is not cut off')
    def test_fastly_sid_wrong_client(self):
        elsewhere = '10.99.99.1' if self.claims.get('ip') != '10.99.99.1' else '172.31.0.1'
        foreign = dict(self.claims, ip=elsewhere)
        self.assertEdgeStatus(f'/{sign_hs256(foreign, sid_key())}{PATH}', 200)

    # Validation off: the same VCL with token_config.enabled=false, served by the second falco
    # run.sh starts when the VCL has that switch (deployed, or swapped in with --snippet).
    def assertOffStatus(self, path_with_token, expected):
        if not FALCO_OFF_URL:
            self.skipTest('the VCL has no token_config switch; swap one in with '
                          '--snippet jwt-recv=<cdn-video>/.cloud/terraform/60_fastly/vcl/jwt_recv.vcl')
        status, subs, body = falco(path_with_token, base=FALCO_OFF_URL)
        self.assertEqual(status, expected, f'edge answered {status}; subs={subs}')
        if PROXY:
            self.assertTrue(body[:7] == b'#EXTM3U' or b'<MPD' in body[:512],
                            f'origin did not return a manifest: {body[:64]!r}')
        else:
            self.assertEqual(body['flows'][-1]['req']['url'], PATH, 'the SID reached the origin path')

    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=MINTED, variant='validation off',
          expect=accept(status=200),
          proves='with token_config.enabled false the VCL still strips the SID from the path')
    def test_fastly_sid_valid_validation_off(self):
        self.assertOffStatus(f'/{self.sid}{PATH}', 200)

    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='validation off',
          expect=accept(status=200),
          proves='with token_config.enabled false a manifest without a SID is served')
    def test_fastly_sid_absent_validation_off(self):
        self.assertOffStatus(PATH, 200)

    @case(token=SID, fault=SIG_TAMPERED, validator=FASTLY_VCL, origin=FORGED, variant='validation off',
          expect=accept(status=200), note='Stream Router always signs with the real key',
          proves='with token_config.enabled false the signature is not checked, and the SID is '
                 'still stripped')
    def test_fastly_sid_sig_tampered_validation_off(self):
        self.assertOffStatus(f'/{tamper(self.sid)}{PATH}', 200)

    # Geo-blocking: the same VCL with geo_config on, served by the falcos run.sh starts when the VCL
    # has the recv-geoblock snippet. falco reports every client's country as "unknown": the third
    # falco whitelists FR (viewer outside), the fourth whitelists "unknown" (viewer inside).
    def assertGeoStatus(self, path_with_token, expected, base=FALCO_GEO_URL):
        if not base:
            self.skipTest('the VCL has no recv-geoblock snippet reading geo_config; swap one in with '
                          '--vcl-snippet recv-geoblock:recv:5=<cdn-video>/.cloud/terraform/60_fastly/vcl/live/recv_geoblock.vcl '
                          '--vcl-snippet jwt-recv:recv:6=<cdn-video>/.cloud/terraform/60_fastly/vcl/jwt_recv.vcl')
        status, subs, _ = falco(path_with_token, base=base)
        self.assertEqual(status, expected, f'edge answered {status}; subs={subs}')

    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=MINTED, variant='geo-blocked country',
          expect=reject(status=403),
          note='falco reports every client as country "unknown", so a geo_config whitelist of FR '
               'leaves the viewer outside it; the main falco serves the same SID with a 200',
          proves='a viewer outside the geo_config whitelist is refused even with a valid SID: '
                 'recv-geoblock runs before jwt-recv, so a SID never lifts geo-blocking')
    def test_fastly_sid_valid_geo_blocked(self):
        self.assertGeoStatus(f'/{self.sid}{PATH}', 403)

    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=MINTED, variant='geo-allowed country',
          expect=accept(status=200),
          note='falco reports every client as country "unknown"; a geo_config whitelist of '
               '"unknown" puts the viewer inside it, through the same country rule as FR in prod',
          proves='a viewer inside the geo_config whitelist with a valid SID is served: geo-blocking '
                 'on does not get in the way of a valid request')
    def test_fastly_sid_valid_geo_allowed(self):
        self.assertGeoStatus(f'/{self.sid}{PATH}', 200, base=FALCO_GEO_IN_URL)

    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='geo-allowed country',
          expect=reject(status=403),
          proves='an allowed country does not lift the SID check: with no SID the request is '
                 'still refused')
    def test_fastly_sid_absent_geo_allowed(self):
        self.assertGeoStatus(PATH, 403, base=FALCO_GEO_IN_URL)


# ---------------------------------------------------------------- 4b: SID -> CloudFront (cf-simulate)
@unittest.skipUnless(CF_URL, 'CF_URL not set')
class CloudFrontEdge(unittest.TestCase):
    """The published edge function, behind the distribution's real cache behaviors and stores."""

    def setUp(self):
        self.sid = require_sid()['sid']
        _, self.claims, _ = jwt_parts(self.sid)

    def assertEdgeStatus(self, path_with_token, expected, headers=None):
        status, trace, body = cloudfront(path_with_token, headers)
        self.assertEqual(status, expected, f'edge answered {status}; {trace or body[:200]}')
        return trace, body

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED,
          expect=accept(status=200),
          proves='the SID Stream Router issued passes the published CloudFront function and is '
                 'moved from the path to ?token= before the origin request, as on Fastly')
    def test_cf_sid_valid(self):
        trace, body = self.assertEdgeStatus(f'/{self.sid}{PATH}', 200)
        self.assertEqual(trace['request']['querystring'].get('token'), self.sid,
                         'the SID was not handed to the origin as ?token=')
        if PROXY:
            head = body[:64]
            self.assertTrue(head.startswith(b'#EXTM3U') or b'<MPD' in body[:512] or head.startswith(b'<?xml'),
                            f'origin did not return a manifest: {head!r}')
        else:
            self.assertEqual(trace['request']['uri'], PATH, 'token was not stripped before the origin fetch')
            self.assertEqual(trace['function']['returned'], 'request')

    @case(token=SID, fault=SIG_TAMPERED, validator=CLOUDFRONT_FN, origin=FORGED,
          expect=reject(status=403), note='Stream Router always signs with the real key',
          proves='a SID with one corrupted signature character gets a 403')
    def test_cf_sid_sig_tampered(self):
        self.assertEdgeStatus(f'/{tamper(self.sid)}{PATH}', 403)

    @case(token=SID, fault=UNKNOWN_KEY, validator=CLOUDFRONT_FN, origin=FORGED,
          expect=reject(status=403), note='the signing key is not ours to choose',
          proves='a SID signed with a key absent from the key-value store gets a 403')
    def test_cf_sid_unknown_key(self):
        self.assertEdgeStatus(f'/{sign_hs256(self.claims, os.urandom(32))}{PATH}', 403)

    @case(token=SID, fault=EXPIRED, validator=CLOUDFRONT_FN, origin=FORGED,
          expect=reject(status=403),
          note='the SID TTL is eight hours, so an expired SID cannot be obtained from Stream '
               'Router inside a test run',
          proves='a correctly signed SID past its exp gets a 403')
    def test_cf_sid_expired(self):
        expired = dict(self.claims, exp=int(time.time()) - 60)
        self.assertEdgeStatus(f'/{sign_hs256(expired, sid_key())}{PATH}', 403)

    @case(token=SID, fault=ABSENT, validator=CLOUDFRONT_FN, origin=OMITTED,
          expect=reject(status=403),
          proves='a manifest URL with no token segment gets a 403')
    def test_cf_sid_absent(self):
        self.assertEdgeStatus(PATH, 403)

    @case(token=SID, fault=ALG_CONFUSION, validator=CLOUDFRONT_FN, origin=FORGED,
          expect=reject(status=403), note='an alg:none token cannot come out of Stream Router',
          proves='an alg:none SID is refused: the function always recomputes an HMAC and compares')
    def test_cf_sid_alg_confusion(self):
        header = b64url(b'{"alg":"none","typ":"JWT"}')
        payload = b64url(json.dumps(self.claims, separators=(',', ':')).encode())
        self.assertEdgeStatus(f'/{header}.{payload}.AAAA{PATH}', 403)

    @case(token=SID, fault=WRONG_RESOURCE, validator=CLOUDFRONT_FN, origin=MINTED,
          expect=reject(status=403),
          proves="a SID legitimately minted for another channel is refused on this channel's "
                 "path: the path is outside the SID's scope directory, as on Fastly")
    def test_cf_sid_wrong_resource(self):
        elsewhere = require_sid(other_path())
        _, claims, _ = jwt_parts(elsewhere['sid'])
        self.assertNotEqual(claims['sub'], CONTENT_ID, 'the two paths name the same channel')
        self.assertEdgeStatus(f"/{elsewhere['sid']}{PATH}", 403)

    @case(token=SID, fault=WRONG_RESOURCE, validator=CLOUDFRONT_FN, origin=MINTED,
          variant='other endpoint', expect=reject(status=403), note=NOT_DEPLOYED_NOTE,
          proves="a SID minted for the same channel's manifest under another endpoint is refused: "
                 'the binding is the scope directory (customer, content id and endpoint), not sub')
    def test_cf_sid_wrong_resource_other_endpoint(self):
        elsewhere = require_sid(other_endpoint_path())
        _, claims, _ = jwt_parts(elsewhere['sid'])
        self.assertEqual(claims['sub'], CONTENT_ID, 'the two paths should name the same channel')
        self.assertEdgeStatus(f"/{elsewhere['sid']}{PATH}", 403)

    @case(token=SID, fault=WRONG_RESOURCE, validator=CLOUDFRONT_FN, origin=MINTED,
          variant='dot segment', expect=reject(status=403),
          note="cf-simulate resolves .. and %2e%2e before the function runs, so the function meets "
               "the resolved path, another channel's; its own dot-segment check is covered by "
               "cdn-video's Jest tests",
          proves="a path that starts in the SID's scope directory and climbs out of it with .. or "
                 '%2e%2e ends up refused')
    def test_cf_sid_wrong_resource_dot_segment(self):
        for escape in DOT_SEGMENT_ESCAPES:
            with self.subTest(escape=escape):
                self.assertEdgeStatus(f'/{self.sid}{scope_dir()}{escape}', 403)

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='segment in scope',
          expect=accept(status=200),
          proves="a media segment in the manifest's directory passes with the SID issued for the "
                 'manifest, the SID moved to ?token=')
    def test_cf_sid_valid_segment_in_scope(self):
        trace, _ = self.assertEdgeStatus(f'/{self.sid}{scope_dir()}{SEGMENT}', 200)
        self.assertEqual(trace['request']['uri'], f'{scope_dir()}{SEGMENT}')
        self.assertEqual(trace['request']['querystring'].get('token'), self.sid)

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='segment in scope2',
          expect=accept(status=200), note=SCOPE2_CF_NOTE,
          proves="a segment outside a Yospace SID's scope (its /csm/ manifest) passes when it sits in "
                 'the folder of its scope2 claim, the SID moved to ?token=')
    def test_cf_sid_valid_segment_in_scope2(self):
        sid = sign_hs256(yospace_claims(self.claims), sid_key())
        trace, _ = self.assertEdgeStatus(f'/{sid}{scope_dir()}{SEGMENT}', 200)
        self.assertEqual(trace['request']['uri'], f'{scope_dir()}{SEGMENT}')

    @case(token=SID, fault=WRONG_RESOURCE, validator=CLOUDFRONT_FN, origin=FORGED, variant='scope2 other channel',
          expect=reject(status=403), note=SCOPE2_CF_NOTE,
          proves="scope2 opens its own folder only: a Yospace SID is refused on another channel's segment")
    def test_cf_sid_wrong_resource_scope2(self):
        sid = sign_hs256(yospace_claims(self.claims), sid_key())
        self.assertEdgeStatus(f'/{sid}{scope_dir(other_path())}{SEGMENT}', 403)

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=ABSENT, validator=CLOUDFRONT_FN, origin=OMITTED, variant='media segment',
          expect=reject(status=403),
          proves='a media segment with no SID gets a 403: the function validates every request on '
                 'the 6play behavior, segments included')
    def test_cf_sid_absent_media_segment(self):
        self.assertEdgeStatus(f'{scope_dir()}{SEGMENT}', 403)

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='no scope claim',
          expect=accept(status=200),
          note='Stream Router always stamps scope, so a token without one has to be built by hand',
          proves='a SID carrying no scope is not bound to a path: the resource check fails open, as '
                 'on Fastly')
    def test_cf_sid_valid_no_scope(self):
        without_scope = {k: v for k, v in self.claims.items() if k != 'scope'}
        self.assertEdgeStatus(f'/{sign_hs256(without_scope, sid_key())}{other_path()}', 200)

    @case(token=SID, fault=WRONG_CLIENT, validator=CLOUDFRONT_FN, origin=FORGED,
          expect=accept(status=200),
          note='same deliberate portability as the Fastly edge: neither validator reads ip, so a '
               'changing viewer address never interrupts playback. Forged because Stream Router '
               "only ever stamps the requester's own address into the claim.",
          proves='the same address change is tolerated at the CloudFront edge, so portability does '
                 'not depend on which CDN the hash picked')
    def test_cf_sid_wrong_client(self):
        elsewhere = '10.99.99.1' if self.claims.get('ip') != '10.99.99.1' else '172.31.0.1'
        foreign = dict(self.claims, ip=elsewhere)
        self.assertEdgeStatus(f'/{sign_hs256(foreign, sid_key())}{PATH}', 200)


    # Geo-blocking switched on for one request through the store override, with the viewer's
    # country sent as the header CloudFront would add.
    @staticmethod
    def geo(country, **kvs):
        return {'x-cf-simulate-kvs': json.dumps(dict(geo_filter_enabled='true', **kvs)),
                'cloudfront-viewer-country': country}

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='geo-blocked country',
          expect=reject(status=403),
          note='fails against a function that only geo-blocks when token validation is off; run '
               'it with --cf-function on a local build',
          proves='a viewer outside whitelist_countries is refused even with a valid SID: '
                 'geo-blocking runs before the SID check, as on Fastly')
    def test_cf_sid_valid_geo_blocked(self):
        self.assertEdgeStatus(f'/{self.sid}{PATH}', 403, self.geo('US', whitelist_countries='FR'))

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='geo-allowed country',
          expect=accept(status=200),
          proves='a viewer inside whitelist_countries with a valid SID is served: geo-blocking '
                 'on does not get in the way of a valid request')
    def test_cf_sid_valid_geo_allowed(self):
        self.assertEdgeStatus(f'/{self.sid}{PATH}', 200, self.geo('FR', whitelist_countries='FR'))

    @case(token=SID, fault=ABSENT, validator=CLOUDFRONT_FN, origin=OMITTED, variant='geo-allowed country',
          expect=reject(status=403),
          proves='an allowed country does not lift the SID check: with no SID the request is '
                 'still refused')
    def test_cf_sid_absent_geo_allowed(self):
        self.assertEdgeStatus(PATH, 403, self.geo('FR', whitelist_countries='FR'))

    # token_config switched off for one request only, through cf-simulate's per-request store
    # override: the rest of the run still sees the store as staging has it.
    VALIDATION_OFF = {'x-cf-simulate-kvs': json.dumps({'token_config': {'enabled': False, 'tokens': []}})}

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='validation off',
          expect=accept(status=200),
          note='fails against a function that drops the SID instead of moving it to ?token=; '
               'run it with --cf-function on a local build',
          proves='with token_config.enabled false the function still moves a path SID to ?token=, '
                 'so the origin never sees /<SID>/out/v1/... but can still log the SID')
    def test_cf_sid_valid_validation_off(self):
        trace, body = self.assertEdgeStatus(f'/{self.sid}{PATH}', 200, self.VALIDATION_OFF)
        self.assertEqual(trace['request']['uri'], PATH, 'the SID reached the origin path')
        self.assertEqual(trace['request']['querystring'].get('token'), self.sid, 'the SID was not moved to ?token=')
        if PROXY:
            self.assertTrue(body[:7] == b'#EXTM3U' or b'<MPD' in body[:512],
                            f'origin did not return a manifest: {body[:64]!r}')

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED,
          variant='validation off, query', expect=accept(status=200),
          note='same as the path case, for a SID carried as ?jwt=',
          proves='with token_config.enabled false the function still renames ?jwt= to ?token= and '
                 'keeps the other query parameters')
    def test_cf_sid_valid_validation_off_query(self):
        trace, _ = self.assertEdgeStatus(f'{PATH}?jwt={self.sid}&e2e=1', 200, self.VALIDATION_OFF)
        self.assertEqual(trace['request']['uri'], PATH)
        self.assertEqual(trace['request']['querystring'], {'e2e': '1', 'token': self.sid},
                         'the SID was not renamed to ?token=')

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='KVS reads',
          expect=accept(status=200),
          note='cdn-video #340, once the sync has written token_config.keys; fails against a function published '
               'before it (ban keys read with get()): run it with --cf-function on a local build',
          proves='a valid SID costs one SID read (token_config) and no failed KVS read: ban keys are checked '
                 'with exists(), so an absent ban key raises no error')
    def test_cf_sid_valid_kvs_reads(self):
        trace, _ = self.assertEdgeStatus(f'/{self.sid}{PATH}', 200, {'x-cf-simulate-mode': 'trace'})
        read = [r['key'] for r in trace['kvs']]
        self.assertEqual([r['key'] for r in trace['kvs'] if r.get('op') != 'exists' and not r['found']], [],
                         'a get() on an absent key: CloudFront logs it as a KVS read error')
        self.assertIn('token_config', read)
        self.assertEqual([k for k in kvs_signing_keys() if k in read], [],
                         'a SID key read on its own: token_config.keys was not used')

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='key in token_config',
          expect=accept(status=200),
          note='a key of our own, so that only token_config.keys holds it (cdn-video #340); fails against a '
               'function published before it: run it with --cf-function on a local build',
          proves='the function verifies a SID with a key held in token_config.keys alone, with no KVS key of '
                 'its own: the keys and the switch come from one read')
    def test_cf_sid_valid_key_in_token_config(self):
        key = os.urandom(32)
        store = {'token_config': {'enabled': True, 'tokens': [],
                                  'keys': {'sid_key_e2e': {'key': base64.b64encode(key).decode(), 'version': 1}}}}
        self.assertEdgeStatus(f'/{sign_hs256(self.claims, key)}{PATH}', 200,
                              {'x-cf-simulate-kvs': json.dumps(store), 'x-cf-simulate-mode': 'trace'})


# ---------------------------------------------------------------- 4b bis: the distribution itself
@unittest.skipUnless(CF_URL, 'CF_URL not set')
class CloudFrontBehaviors(unittest.TestCase):
    """What the distribution does around the function: which behavior matches, which origin it
    targets, and which key-value store the function reads. None of this is visible to a test that
    calls the function directly, and all of it decides what a viewer actually gets."""

    def behavior(self, path_with_token):
        """(status, routing facts). The facts are the same in both modes: a trace without
        --proxy-origin, the x-cf-simulate header with it."""
        status, trace, body = cloudfront(path_with_token)
        self.assertTrue(trace.get('behavior'), f'cf-simulate reported no behavior: {body[:200]}')
        return status, trace

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='behavior match',
          expect=accept(status=200),
          proves='a token-prefixed manifest path matches the 6play behavior and is sent to the '
                 'middle-CDN origin, not to the catch-all one')
    def test_cf_sid_valid_behavior_match(self):
        status, trace = self.behavior(f"/{require_sid()['sid']}{PATH}")
        self.assertEqual(status, 200, 'the provisioned 6play origin should answer')
        self.assertFalse(trace['behavior']['is_default'], 'fell through to the default behavior')
        self.assertIn('6play', trace['behavior']['path_pattern'])
        self.assertEqual(trace['origin']['id'], 'middle-cdn', trace['origin'])

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED,
          variant='off-pattern path', expect=accept(status=200),
          proves='a valid SID on a path outside the 6play pattern still passes the function, but '
                 'the default behavior sends it to the empty catch-all origin, so the request '
                 'fails for a routing reason and not a token one')
    def test_cf_sid_valid_off_pattern_path(self):
        elsewhere = other_customer_path()
        forged = sign_hs256(dict(self.claims_for(elsewhere)), sid_key())
        status, trace = self.behavior(f'/{forged}{elsewhere}')
        self.assertEqual(trace['function']['returned'], 'request', 'the function itself refused it')
        self.assertTrue(trace['behavior']['is_default'], trace['behavior'])
        self.assertNotEqual(trace['origin']['id'], 'middle-cdn')
        if PROXY:   # the catch-all origin is an empty bucket: not a token verdict, a routing one
            self.assertNotEqual(status, 200, 'the catch-all origin served something')

    def claims_for(self, path):
        now = int(time.time())
        return {'iss': 'e2e', 'sub': path.split('/')[4], 'scope': path, 'ip': CLIENT_IP,
                'iat': now, 'exp': now + 600, 'accountid': 'e2e-account',
                'deviceid': 'm6group_web|_luid_e2e-harness', 'auth_method': 'timestamp'}

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=MINTED, variant='key rotation',
          expect=accept(status=200),
          proves='the function accepts a SID signed with any key of token_config, not only '
                 'the one Stream Router currently signs with, which is what makes a rotation '
                 'survivable')
    def test_cf_sid_valid_key_rotation(self):
        keys = kvs_signing_keys()
        self.assertGreater(len(keys), 1, f'token_config offers {len(keys)} key(s), nothing to rotate to')
        for name, key in keys.items():
            with self.subTest(key=name):
                status, trace = self.behavior(f'/{sign_hs256(self.claims_for(PATH), key)}{PATH}')
                self.assertEqual(trace['function']['returned'], 'request', f'{name} was refused')
                self.assertEqual(status, 200, f'{name} accepted but the origin answered {status}')


# ---------------------------------------------------------------- 4c: the VoD edges, held to live's guarantees
# The VoD edges of $VOD_PROFILE (cdn-video .knowledge/token-security-prod-readiness.md, V rows). Every
# case asserts what the live edge already does, and fails until the VoD tier catches up: no VoD
# distribution attaches the edge function, the /<customer>/* edge behavior has no leading * for a
# path SID, the VoD behaviors forward no query string, and the Fastly VoD service has no jwt-recv.
# `--vod-candidate CDN_VIDEO_DIR` replays a cdn-video checkout's VoD edge change on the bundle.
def vod_note(*rows):
    """The gap rows of cdn-video .knowledge/token-security-prod-readiness.md a VoD case covers."""
    return ('the VoD stores define no sidConfig yet (V1, config only), so the SID is signed by hand; fails until '
            f"{', '.join(rows)} close (cdn-video .knowledge/token-security-prod-readiness.md)")


def vod_claims(path=VOD_PATH):
    """The claims Stream Router stamps on a live SID, for a VoD manifest: scope is the manifest
    path, sub the content id (/{customer}/output/{h1}/{h2}/{h3}/{contentId}/static/...)."""
    now = int(time.time())
    return {'iss': 'e2e', 'sub': path.split('/')[6], 'scope': path, 'ip': CLIENT_IP,
            'iat': now, 'exp': now + 600, 'accountid': 'e2e-account',
            'deviceid': 'e2e_web|_luid_e2e-harness', 'auth_method': 'timestamp'}


@unittest.skipUnless(VOD_CF_URL, 'VOD_CF_URL not set: no VoD delivery bundle for $VOD_PROFILE '
                                 '(tiktok autoconfig --profile <it>)')
class CloudFrontVod(unittest.TestCase):
    """A VoD edge distribution, behind its real behaviors, with the store a VoD
    edge function would read passed per request: validation on, and a signing key of our own."""

    KEY_NAME = 'sid_key_vod_e2e'

    def setUp(self):
        self.key = os.urandom(32)
        self.sid = sign_hs256(vod_claims(), self.key)

    def store(self, **entries):
        store = {'token_config': {'enabled': True, 'tokens': [self.KEY_NAME]},
                 self.KEY_NAME: {'key': base64.b64encode(self.key).decode()}}
        return {'x-cf-simulate-kvs': json.dumps(dict(store, **entries))}

    def edge(self, path_with_token, headers=None):
        status, trace, body = cloudfront(path_with_token, headers, base=VOD_CF_URL, host=VOD_CF_EDGE_HOST)
        self.assertTrue(trace.get('behavior'), f'cf-simulate reported no behavior: {body[:200]}')
        return status, trace

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='VoD behavior match',
          expect=accept(status=200), note=vod_note('V2', 'V3'),
          proves='a SID-prefixed VoD manifest matches the /<customer>/* behavior, runs the edge function '
                 'and is sent to the middle, as a live manifest matches the 6play behavior')
    def test_cf_sid_valid_vod_behavior_match(self):
        _, trace = self.edge(f'/{self.sid}{VOD_PATH}', self.store())
        self.assertFalse(trace['behavior']['is_default'],
                         'a path SID falls through to the default behavior (the nothing bucket): '
                         'the VoD behavior pattern has no leading * for it')
        # The edge's own customer goes to middle-cdn; a customer routed to its own middle
        # (cdn-video edge_routes, e.g. /rtlde/ on the rtlb2b edges) goes to middle-<customer>
        self.assertIn(trace['origin']['id'], ('middle-cdn', f'middle-{VOD_PATH.split("/")[1]}'), trace['origin'])
        self.assertTrue(trace['function']['name'], 'no edge function on the VoD behavior')

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='VoD',
          expect=accept(status=200), note=vod_note('V2', 'V4'),
          proves='a valid SID on a VoD manifest is moved from the path to ?token= and reaches the '
                 'middle, which can log it, as on live')
    def test_cf_sid_valid_vod(self):
        status, trace = self.edge(f'/{self.sid}{VOD_PATH}', self.store())
        self.assertEqual(status, 200, f"edge answered {status}; function={trace['function']}")
        self.assertEqual(trace['request']['uri'], VOD_PATH, 'the SID was left in the path')
        self.assertEqual(trace['request']['querystring'].get('token'), self.sid,
                         'the SID was not moved to ?token=')
        self.assertIn(f'token={self.sid}', (trace.get('origin_request') or {}).get('url', ''),
                      "the middle does not receive ?token=: the behavior's cache and origin request "
                      'policies forward no token')

    @case(token=SID, fault=ABSENT, validator=CLOUDFRONT_FN, origin=OMITTED, variant='VoD',
          expect=reject(status=403), note=vod_note('V2'),
          proves='with validation on, a VoD manifest with no SID gets a 403, as a live one does')
    def test_cf_sid_absent_vod(self):
        status, trace = self.edge(VOD_PATH, self.store())
        self.assertEqual(status, 403, f"served without a SID; function={trace['function']['name']}")

    @case(token=SID, fault=ABSENT, validator=CLOUDFRONT_FN, origin=OMITTED, variant='VoD, validation off',
          expect=accept(status=200), note=vod_note('V2', 'V3'),
          proves='with validation off, a tokenless VoD manifest still matches the VoD behavior and '
                 'reaches the middle: token_config.enabled alone switches the SID requirement')
    def test_cf_sid_absent_vod_validation_off(self):
        status, trace = self.edge(VOD_PATH, self.store(token_config={'enabled': False, 'tokens': []}))
        self.assertFalse(trace['behavior']['is_default'],
                         'a tokenless VoD path falls through to the default behavior (the nothing '
                         'bucket): CloudFront matches without the leading "/", so */<customer>/* misses it')
        self.assertEqual(status, 200, f"edge answered {status}; origin={trace['origin']}")

    @case(token=SID, fault=DENYLISTED, validator=CLOUDFRONT_FN, origin=FORGED, variant='VoD',
          expect=reject(status=403), note=vod_note('V2'),
          proves='a viewer whose IP is in bl_ip is refused on the VoD edge before the SID check, '
                 'as on live')
    def test_cf_sid_denylisted_vod(self):
        banned = '203.0.113.7'
        headers = dict(self.store(**{f'bl_ip_{banned}': '0|0'}),
                       **{'cloudfront-viewer-address': f'{banned}:443'})
        status, trace = self.edge(f'/{self.sid}{VOD_PATH}', headers)
        self.assertEqual(status, 403, f"a banned IP was served; function={trace['function']['name']}")

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='VoD, segment in scope',
          expect=accept(status=200), note=vod_note('V2', 'V3'),
          proves="a media segment in the VoD manifest's directory, prefixed with the manifest's SID, "
                 'matches the VoD behavior and passes, as on live')
    def test_cf_sid_valid_vod_segment_in_scope(self):
        segment = f'{scope_dir(VOD_PATH)}{SEGMENT}'
        status, trace = self.edge(f'/{self.sid}{segment}', self.store())
        self.assertFalse(trace['behavior']['is_default'], 'the segment fell through to the nothing bucket')
        self.assertEqual(status, 200, f"edge answered {status}; function={trace['function']}")
        self.assertEqual(trace['request']['uri'], segment, 'the SID was left in the path')
        self.assertEqual(trace['request']['querystring'].get('token'), self.sid)

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='VoD, query',
          expect=accept(status=200), note=vod_note('V2', 'V4'),
          proves='a SID carried as ?jwt= on a VoD manifest is validated, renamed to ?token= and '
                 'reaches the middle, as on live')
    def test_cf_sid_valid_vod_query(self):
        status, trace = self.edge(f'{VOD_PATH}?jwt={self.sid}', self.store())
        self.assertEqual(status, 200, f"edge answered {status}; function={trace['function']}")
        self.assertNotIn('jwt', trace['request']['querystring'], '?jwt= was not renamed')
        self.assertEqual(trace['request']['querystring'].get('token'), self.sid,
                         'the SID was not moved to ?token=')
        self.assertIn(f'token={self.sid}', (trace.get('origin_request') or {}).get('url', ''),
                      'the middle does not receive ?token=: no origin request policy forwards it')

    @case(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED,
          variant='VoD, geo-blocked country', expect=reject(status=403), note=vod_note('V2'),
          proves='a viewer outside whitelist_countries is refused on VoD even with a valid SID, as '
                 'on live')
    def test_cf_sid_valid_vod_geo_blocked(self):
        headers = dict(self.store(geo_filter_enabled='true', whitelist_countries='DE'),
                       **{'cloudfront-viewer-country': 'US'})
        status, trace = self.edge(f'/{self.sid}{VOD_PATH}', headers)
        self.assertEqual(status, 403, f"a US viewer was served; function={trace['function']['name']}")


@unittest.skipUnless(VOD_FALCO_URL, 'VOD_FALCO_URL not set: no VoD delivery bundle for $VOD_PROFILE '
                                    '(tiktok autoconfig --profile <it>)')
class FastlyVod(unittest.TestCase):
    """A VoD Fastly service (falco on its real VCL), held to the live VCL's checks."""

    def edge(self, path_with_token, base=VOD_FALCO_URL):
        return falco(path_with_token, base=base, host=VOD_EDGE_HOST)

    def assertVclRefused(self, path_with_token, base=VOD_FALCO_URL, why='served'):
        status, subs, trace = self.edge(path_with_token, base)
        self.assertEqual(status, 403, f'{why}; subs={subs}')
        if not PROXY:
            self.assertIn('vcl_error', subs, f'the 403 came from the origin, not the VCL; subs={subs}')
        return trace

    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='VoD',
          expect=reject(status=403), note=vod_note('V8'),
          proves='a VoD manifest with no SID gets a 403 from the VCL itself, as a live one does')
    def test_fastly_sid_absent_vod(self):
        status, subs, _ = self.edge(VOD_PATH)
        self.assertEqual(status, 403, f'served without a SID; subs={subs}')
        if not PROXY:
            self.assertIn('vcl_error', subs, f'the 403 came from the origin, not the VCL; subs={subs}')

    @unittest.skipIf(PROXY, 'the origin fetch is not under test; only the URL the VCL hands it is')
    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='VoD',
          expect=accept(status=200),
          note=vod_note('V8', 'V9') + '; signed with the SID key the live jwt-recv reads',
          proves='a valid SID on a VoD manifest is taken out of the path and out of the cache key, '
                 'as on live (jwt-recv moves it to ?token=, recv-init filters that out of the key)')
    def test_fastly_sid_valid_vod(self):
        sid = sign_hs256(vod_claims(), sid_key())
        status, subs, trace = self.edge(f'/{sid}{VOD_PATH}')
        url = trace['flows'][-1]['req']['url']
        self.assertEqual(urllib.parse.urlsplit(url).path, VOD_PATH,
                         'the SID reached the origin in the path: the VoD VCL has no jwt-recv')
        self.assertEqual(url, VOD_PATH, '?token= stays in req.url, so in the cache key: one cache entry '
                                        'per viewer (the VoD VCL has no recv-init token filter)')
        self.assertEqual(status, 200, f'edge answered {status}; subs={subs}')

    @unittest.skipIf(PROXY, 'no such segment exists at the origin; only the edge decision is asserted')
    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='VoD, media segment',
          expect=reject(status=403), note=vod_note('V8', 'V20'),
          proves='a VoD media segment with no SID is refused: jwt-recv protects every path under '
                 '/<customer>/, not only /out/v1/ and manifests')
    def test_fastly_sid_absent_vod_segment(self):
        self.assertVclRefused(f'{scope_dir(VOD_PATH)}{SEGMENT}', why='a tokenless VoD segment was served')

    @unittest.skipIf(PROXY, 'the response headers are asserted on the VCL trace')
    @case(token=SID, fault=ABSENT, validator=FASTLY_VCL, origin=OMITTED, variant='VoD, CORS',
          expect=reject(status=403), note=vod_note('V8', 'V21'),
          proves="the VoD VCL's synthetic 403 carries the CORS headers a web player needs to read it")
    def test_fastly_sid_absent_vod_cors(self):
        trace = self.assertVclRefused(VOD_PATH, why='served without a SID')
        headers = {k.lower(): v for k, v in (trace['client_response'].get('headers') or {}).items()}
        self.assertIn('access-control-allow-origin', headers,
                      'the synthetic 403 has no CORS headers: cors-error runs after jwt-error returns')

    @case(token=SID, fault=DENYLISTED, validator=FASTLY_VCL, origin=FORGED, variant='VoD',
          expect=reject(status=403), note=vod_note('V6', 'V8') + '; run.sh bans e2e-banned-account in bl_acct',
          proves='a SID whose account is in bl_acct is refused by the VoD VCL, as on live')
    def test_fastly_sid_denylisted_vod(self):
        sid = sign_hs256(dict(vod_claims(), accountid='e2e-banned-account'), sid_key())
        self.assertVclRefused(f'/{sid}{VOD_PATH}', why='a banned account was served')

    @case(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='VoD, geo-blocked country',
          expect=reject(status=403), note=vod_note('V7'),
          proves='a viewer outside the geo_config whitelist is refused by the VoD VCL even with a '
                 'valid SID, as on live')
    def test_fastly_sid_valid_vod_geo_blocked(self):
        if not VOD_FALCO_GEO_URL:
            self.fail('the VoD VCL reads no geo_config: it has no recv-geoblock snippet')
        sid = sign_hs256(vod_claims(), sid_key())
        self.assertVclRefused(f'/{sid}{VOD_PATH}', base=VOD_FALCO_GEO_URL,
                              why='a viewer outside the whitelist was served')


class RecordingResult(unittest.TextTestResult):
    """TextTestResult that also records every outcome so run.sh/cli.py can render a summary
    and a future web view can consume it (written to $E2E_RESULT_JSON when set)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []
        self._start = {}

    def startTest(self, test):
        self._start[test.id()] = time.time()
        super().startTest(test)

    def _record(self, test, status, message=''):
        cls = test.__class__
        declared = (getattr(getattr(test, test._testMethodName), '_cases', None) or [{}])[0]
        self.records.append({
            'id': test.id(), 'group': cls.__name__, 'name': test._testMethodName,
            'validator': declared.get('validator', ''), 'token': declared.get('token', ''),
            'fault': declared.get('fault', ''), 'origin': declared.get('origin', ''),
            'variant': declared.get('variant', ''),
            'case_status': declared.get('status', ''), 'proves': declared.get('proves', ''),
            'status': status, 'message': message, 'settings': dict(SETTINGS, minter=MINTER),
            'duration_ms': int((time.time() - self._start.get(test.id(), time.time())) * 1000),
        })

    def addSuccess(self, test):
        super().addSuccess(test); self._record(test, 'pass')

    def addFailure(self, test, err):
        super().addFailure(test, err); self._record(test, 'fail', str(err[1]))

    def addError(self, test, err):
        super().addError(test, err); self._record(test, 'error', str(err[1]))

    def addSubTest(self, test, subtest, err):
        # A failing subtest never reaches addFailure/addSuccess for its test: record it here, or
        # the test vanishes from the summary instead of showing as failed
        super().addSubTest(test, subtest, err)
        if err is not None:
            failed = issubclass(err[0], test.failureException)
            self._record(test, 'fail' if failed else 'error', f'{subtest._subDescription()}: {err[1]}')

    def addSkip(self, test, reason):
        super().addSkip(test, reason); self._record(test, 'skip', reason)

    def stopTestRun(self):
        super().stopTestRun()
        out = os.environ.get('E2E_RESULT_JSON')
        if out:
            with open(out, 'w') as f:
                json.dump({'finished_at': int(time.time()), 'path': PATH, 'client_ip': CLIENT_IP,
                           'proxy': PROXY, 'sr_url': SR_URL, 'falco_url': FALCO_URL,
                           'settings': dict(SETTINGS, minter=MINTER), 'tests': self.records}, f, indent=2)


if __name__ == '__main__':
    unittest.main(verbosity=2, testRunner=unittest.TextTestRunner(resultclass=RecordingResult, verbosity=2))
