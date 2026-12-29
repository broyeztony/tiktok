#!/usr/bin/env python3
"""server.py — `tiktok trace`: a local debugger for what happens to a request across the live chain.

Starts the tiktok engines on ports of their own (so a `tiktok run` can go on next to it), a stub
origin, and a small HTTP API serving the page in static/. Both CloudFront hops (the edge and the
middle) run the same engine, cf-simulate.js, each on its own snapshot: edge -> middle -> stub.

  GET  /api/meta    presets, engine state, artifact freshness, warnings
  GET  /api/stores  the edge stores (CloudFront KVS, Fastly tables); secret values withheld
  POST /api/trace   {"path", "query", "origin": "stub"|"real", "overrides", "srtoken"|"sid": {fault: value}, "bff_go": sha}
                    segment: a path the edges get instead, under the SID Stream Router issued (a manifest's segment)
                    -> a recorded trace (bff_go: the srtoken is minted by that bff-go commit's TokenBuilder)
                    overrides: {"cloudfront": {kvs}, "fastly": {table: {k}}, "stream_router": {store key: merge patch}}
  POST /api/replay  same input plus {"query2", "delay"} -> viewer 2's trace against the last one

Usage: server.py [--port 7691] [--bind 127.0.0.1] [--open] [--no-real] [--cf-function FILE] [--edge-overlay FILE] [--middle-overlay FILE]
                 [--middle-origin stub|real] [--vod-candidate CDN_VIDEO_DIR]
  --bind ADDR listens on ADDR (0.0.0.0 to reach the page from the LAN; no auth, trusted networks only).
  --delivery-profile FILE selects a complete delivery bundle (use an absolute path with tiktok).
  --cf-function runs local JavaScript on the edge; the middle keeps its snapshot function.
  --edge-overlay / --middle-overlay patch the CloudFront snapshot with what is not deployed yet
  (behaviors, origins, policies, function code): see cf-engine.js.
  --middle-origin real: the simulated middle fetches the real origins instead of the stub, so its
  Lambda@Edge works on the real manifests.
  --vod-candidate replays a cdn-video checkout's VoD changes on a VoD delivery profile, validation as
  deployed (vod-candidate.py --validation-off): the VCL, and both CloudFront overlays.
Environment: UI_SR_PORT, UI_FALCO_PORT, UI_FALCO_REAL_PORT, UI_FALCO_OVR_PORT, UI_CF_PORT,
             UI_CF_PROXY_PORT, UI_STUB_PORT, UI_MIDDLE_PORT, CDN_VIDEO_DIR, BFF_DIR (as for run.sh), CF_SNAPSHOT,
             CF_MIDDLE_SNAPSHOT, CF_OVERLAY, CF_MIDDLE_OVERLAY.
             SR_CONFIG_STORE: complete flat JSON config-store snapshot for Stream Router only;
             CDN snapshots and token-minter keys are NOT switched by this option.
"""
import atexit
import http.client
import json
import mimetypes
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UI = os.path.dirname(os.path.realpath(__file__))
HERE = os.path.dirname(UI)                                  # the tiktok checkout
SR_ROOT = os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router'))
FIXTURES = os.path.join(SR_ROOT, 'integration-tests', 'fixtures')
LOCAL = os.path.join(HERE, '.local')
WORK = os.environ.get('UI_WORK_DIR', os.path.join(LOCAL, 'ui'))
STATIC = os.path.join(UI, 'static')
sys.path.insert(0, HERE)
sys.path.insert(0, UI)

import instrument  # noqa: E402
import recorder  # noqa: E402
import delivery  # noqa: E402
import proxylegacy  # noqa: E402

CLIENT_IP = '127.0.0.1'
PORTS = {
    'sr': int(os.environ.get('UI_SR_PORT', '7677')),
    'falco': int(os.environ.get('UI_FALCO_PORT', '3184')),
    'falco-real': int(os.environ.get('UI_FALCO_REAL_PORT', '3187')),
    'falco-ovr': int(os.environ.get('UI_FALCO_OVR_PORT', '3190')),     # falco on a VCL with table overrides
    'cf': int(os.environ.get('UI_CF_PORT', '3185')),
    'cf-proxy': int(os.environ.get('UI_CF_PROXY_PORT', '3188')),
    'stub': int(os.environ.get('UI_STUB_PORT', '3186')),
    'middle': int(os.environ.get('UI_MIDDLE_PORT', '3189')),
    # the legacy edges (SR's legacyHosts), started on the first trace Stream Router redirects there
    'falco-legacy': int(os.environ.get('UI_FALCO_LEGACY_PORT', '3191')),
    'falco-legacy-real': int(os.environ.get('UI_FALCO_LEGACY_REAL_PORT', '3192')),
    'falco-legacy-ovr': int(os.environ.get('UI_FALCO_LEGACY_OVR_PORT', '3193')),
    'cf-legacy': int(os.environ.get('UI_CF_LEGACY_PORT', '3194')),
    'cf-legacy-proxy': int(os.environ.get('UI_CF_LEGACY_PROXY_PORT', '3195')),
}
CDN_VIDEO = os.path.expanduser(os.environ.get('CDN_VIDEO_DIR', '~/Documents/cdn-video'))
VCL_FILE = os.environ.get('VCL_FILE', os.path.join(LOCAL, 'm6web-generated.vcl'))
CF_SNAPSHOT = os.environ.get('CF_SNAPSHOT', os.path.join(FIXTURES, 'cloudfront'))
CF_MIDDLE_SNAPSHOT = os.environ.get('CF_MIDDLE_SNAPSHOT', os.path.join(FIXTURES, 'cloudfront-middle'))
OVERLAYS = {'edge': os.environ.get('CF_OVERLAY') or None, 'middle': os.environ.get('CF_MIDDLE_OVERLAY') or None}
CF_SIMULATE = os.path.join(HERE, 'cf-simulate.js')
CF_FUNCTION = None
DELIVERY_PROFILE = None
MIDDLE_ORIGIN = 'stub'
VOD_CANDIDATE = None
# Store entries whose value is key material: listed, never sent to the page.
SECRET_KEY_RE = re.compile(r'key|secret|auth|rng|jwt_input', re.I)
SECRET_TABLES = ('jwt_keys',)
WASM = os.environ.get('SR_WASM', os.path.join(SR_ROOT, 'src', 'bin', 'main.wasm'))


def log(msg):
    print(f'\033[1;34m[ui]\033[0m {msg}', file=sys.stderr, flush=True)


def port_open(port, host='127.0.0.1'):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def free_port(port, name, host='127.0.0.1'):
    """Stop whatever holds a Tracer port: the ports are reserved for tiktok trace (UI_*_PORT moves them)."""
    if not port_open(port, host):
        return
    pids = subprocess.run(['lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-t'], capture_output=True, text=True).stdout.split()
    for pid in map(int, pids):
        command = subprocess.run(['ps', '-o', 'command=', '-p', str(pid)], capture_output=True, text=True).stdout.split()
        shown = ' '.join([os.path.basename(command[0])] + command[1:])[:100] if command else '?'
        log(f'stopping pid {pid} ({shown}) holding port {port} ({name}), reserved for tiktok trace')
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                break
            for _ in range(30):
                if not port_open(port, host):
                    break
                time.sleep(0.1)
            else:
                continue
            break
    if port_open(port, host):
        raise RuntimeError(f'port {port} ({name}) is still in use after stopping pid {", ".join(pids) or "?"} '
                           '(another user\'s process?): set UI_*_PORT')


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def prepare_sr_config():
    """Use an explicit complete store, or retain the existing live fixture builder."""
    source = os.environ.get('SR_CONFIG_STORE')
    if not source:
        output = os.path.join(WORK, 'config_store.json') if os.environ.get('UI_WORK_DIR') else None
        subprocess.run([sys.executable, os.path.join(FIXTURES, 'build_config_store.py')],
                       check=True, capture_output=True,
                       env=dict(os.environ, CONFIG_STORE_OUTPUT=output) if output else None)
        return output
    with open(source) as f:
        store = json.load(f)
    required = {'cfg', 'cfg:urlFormats', 'cfg:cdnHosts'}
    if not isinstance(store, dict) or not required.issubset(store):
        raise ValueError('SR_CONFIG_STORE must contain cfg, cfg:urlFormats and cfg:cdnHosts')
    # Viceroy's flat store format contains JSON strings, not nested objects.
    if not all(isinstance(value, str) for value in store.values()):
        raise ValueError('SR_CONFIG_STORE values must be JSON strings')
    decoded = {key: json.loads(value) for key, value in store.items()}
    for fmt in decoded['cfg:urlFormats'].get('formats', []):
        service = fmt['serviceType']
        if not all(f'{prefix}:{service}' in store for prefix in ('cfg', 'map', 'routing')):
            raise ValueError(f'SR_CONFIG_STORE is missing configuration for {service}')
    if not DELIVERY_PROFILE and not os.environ.get('UI_WORK_DIR'):
        with open(os.path.join(FIXTURES, 'config_store.json'), 'w') as f:
            json.dump(store, f)
    return os.path.abspath(source)


def http_get(url, headers=None, timeout=40, source=None):
    """GET without following redirects: (status, lowercase headers, body bytes). source: the local address the
    request comes from (a loopback alias: viewer 2), else 127.0.0.1."""
    if source and source != CLIENT_IP:
        parts = urllib.parse.urlsplit(url)
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout, source_address=(source, 0))
        try:
            conn.request('GET', parts.path + (f'?{parts.query}' if parts.query else ''), headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


# ---------------------------------------------------------------- stub origin
class StubOrigin:
    """Answers like a packager would, and remembers what it was asked: that is what the middle
    receives from the edge."""

    TYPES = {'.m3u8': 'application/vnd.apple.mpegurl', '.mpd': 'application/dash+xml',
             '.mp4': 'video/mp4', '.m4s': 'video/iso.segment', '.ts': 'video/mp2t'}

    def __init__(self, port):
        self.port, self.seen, self.lock = port, [], threading.Lock()
        self.fault = None                           # the origin state of the current trace (origin_fault)
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = stub.answer(self.path, self.headers.get('host'))
                # An edge's catch-all bucket is not the origin behind the middle: not recorded.
                if not stub.nothing_bucket(self.headers.get('host')):
                    with stub.lock:
                        stub.seen.append({'url': self.path, 'host': self.headers.get('host'),
                                          'headers': {k.lower(): v for k, v in self.headers.items()}})
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            do_HEAD = do_GET

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    HLS_MASTER = (
        '#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-INDEPENDENT-SEGMENTS\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",LANGUAGE="fr",NAME="Français",DEFAULT=YES,AUTOSELECT=YES,URI="{stem}_audio.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="fr",NAME="Français",DEFAULT=NO,AUTOSELECT=YES,URI="{stem}_subs.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="audio",SUBTITLES="subs"\n{stem}_360.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="audio",SUBTITLES="subs"\n{stem}_720.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="audio",SUBTITLES="subs"\n{stem}_1080.m3u8\n')
    HLS_MEDIA = (
        '#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:1000\n'
        '#EXT-X-MAP:URI="{stem}_init.mp4"\n'
        + ''.join(f'#EXT-X-PROGRAM-DATE-TIME:2026-10-09T12:00:{4 * i:02d}Z\n#EXTINF:4.000,\n{{stem}}_{1000 + i}.mp4\n'
                  for i in range(3)))
    MPD = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic" profiles="urn:mpeg:dash:profile:isoff-live:2011" '
        'availabilityStartTime="2026-10-09T00:00:00Z" minimumUpdatePeriod="PT4S" minBufferTime="PT4S" '
        'publishTime="2026-10-09T12:00:00Z" timeShiftBufferDepth="PT60S">\n'
        ' <Period id="1" start="PT0S">\n'
        '  <AdaptationSet id="1" contentType="video" mimeType="video/mp4" segmentAlignment="true">\n'
        '   <SegmentTemplate timescale="90000" media="{stem}_$RepresentationID$_$Number$.mp4" '
        'initialization="{stem}_$RepresentationID$_init.mp4" duration="360000" startNumber="1000"/>\n'
        '   <Representation id="v360" bandwidth="900000" codecs="avc1.4d401e" width="640" height="360"/>\n'
        '   <Representation id="v720" bandwidth="3000000" codecs="avc1.4d401f" width="1280" height="720"/>\n'
        '   <Representation id="v1080" bandwidth="6000000" codecs="avc1.640028" width="1920" height="1080"/>\n'
        '  </AdaptationSet>\n'
        '  <AdaptationSet id="2" contentType="audio" mimeType="audio/mp4" lang="fr">\n'
        '   <SegmentTemplate timescale="48000" media="{stem}_$RepresentationID$_$Number$.mp4" '
        'initialization="{stem}_$RepresentationID$_init.mp4" duration="192000" startNumber="1000"/>\n'
        '   <Representation id="a1" bandwidth="128000" codecs="mp4a.40.2" audioSamplingRate="48000"/>\n'
        '  </AdaptationSet>\n'
        '  <AdaptationSet id="3" contentType="text" mimeType="application/mp4" lang="fr">\n'
        '   <Role schemeIdUri="urn:mpeg:dash:role:2011" value="subtitle"/>\n'
        '   <SegmentTemplate timescale="1000" media="{stem}_$RepresentationID$_$Number$.mp4" '
        'initialization="{stem}_$RepresentationID$_init.mp4" duration="4000" startNumber="1000"/>\n'
        '   <Representation id="t1" bandwidth="1000" codecs="stpp"/>\n'
        '  </AdaptationSet>\n'
        ' </Period>\n</MPD>\n')

    YOSPACE_EDGE = 'edge-stub.yospace.com'

    @staticmethod
    def nothing_bucket(host):
        """The empty catch-all bucket a default behavior targets (<tenant>-nothing-<env>)."""
        name = (host or '').split(':')[0]
        return name.endswith('.s3.amazonaws.com') and '-nothing' in name.split('.')[0]

    def answer(self, url, host=None):
        """A small but realistic manifest, so a rewriter in front has something to work on: an HLS
        master (or media playlist for a rendition) and a live DASH MPD, each with audio and subtitles.
        Under /csm/ it plays Yospace: the Edge Balancer redirects to an Edge, the Edge to a session
        (;jsessionid=), and the session answers the MPD with its URLs on yo.aas.hn."""
        parts = urllib.parse.urlsplit(url)
        path = parts.path
        fault = self.fault
        if fault and not self.nothing_bucket(host):
            if fault.get('delay_ms'):
                time.sleep(fault['delay_ms'] / 1000)
            if fault.get('status'):
                body = f'<Error><Code>{fault["status"]}</Code><Message>origin_fault</Message></Error>'.encode()
                return fault['status'], {'content-type': 'application/xml', 'content-length': str(len(body)),
                                         'cache-control': fault.get('cache_control') or 'no-store',
                                         'x-tiktok-stub': 'origin-fault'}, body
        if self.nothing_bucket(host):   # empty: each of the 6 buckets answered a real GET with 404 NoSuchKey (2026-12-13)
            body = b'<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>NoSuchKey</Code><Message>The specified key does not exist.</Message></Error>'
            return 404, {'content-type': 'application/xml', 'content-length': str(len(body)),
                         'x-tiktok-stub': 'nothing-bucket'}, body
        if '/csm/' in path:
            return self.yospace(parts, host or '')
        stem, ext = os.path.splitext(os.path.basename(path))
        if ext == '.mpd':
            body = self.MPD.format(stem=stem).encode()
        elif ext == '.m3u8':
            media = re.search(r'_(\d+|audio|subs)$', stem) or stem.startswith('index-')
            body = (self.HLS_MEDIA if media else self.HLS_MASTER).format(stem=stem).encode()
        else:
            body = b'\0' * 16
        return 200, {'content-type': self.TYPES.get(ext, 'application/octet-stream'),
                     'cache-control': (fault or {}).get('cache_control') or 'max-age=2', 'content-length': str(len(body)),
                     'x-tiktok-stub': 'origin'}, body

    def yospace(self, parts, host):
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        no_store = {'cache-control': 'no-store', 'x-tiktok-stub': 'yospace'}
        if ';jsessionid=' not in parts.path:
            if host.split(':')[0] != self.YOSPACE_EDGE:      # the Edge Balancer: off to an Edge
                location = f'https://{self.YOSPACE_EDGE}{parts.path}' + (f'?{parts.query}' if parts.query else '')
            else:                                             # the Edge: mint a session
                location = (f'https://{self.YOSPACE_EDGE}{parts.path};jsessionid=S1.{self.YOSPACE_EDGE}'
                            + (f'?{parts.query}' if parts.query else ''))
            return 302, dict(no_store, location=location, **{'content-length': '0'}), b''
        hn = dict(query).get('yo.aas.hn') or self.YOSPACE_EDGE
        stem = os.path.splitext(os.path.basename(parts.path.split(';')[0]))[0]
        body = self.MPD.format(stem=stem).replace(
            ' <Period', f' <BaseURL>https://{hn}/csm/session/S1/</BaseURL>\n <Period', 1).encode()
        return 200, dict(no_store, **{'content-type': self.TYPES['.mpd'], 'content-length': str(len(body))}), body

    def take(self):
        with self.lock:
            seen, self.seen = self.seen, []
        return seen


def prepare_profile_runtime(profile, directory=None):
    """Keep per-tenant secrets/config out of the shared legacy test fixtures."""
    directory = directory or os.path.join(WORK, 'sr-project')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    secret_store = profile.get('secret_store')
    if not secret_store:
        secret_store = os.path.join(directory, 'empty-secrets.json')
        with open(secret_store, 'w') as f:
            f.write('{}\n')
        os.chmod(secret_store, 0o600)
    geo = read_json(os.path.join(FIXTURES, 'geolocation.json'), {})
    if CLIENT_IP in geo:                            # viewer 2 (a loopback alias) is where viewer 1 is
        geo.update({ip: geo[CLIENT_IP] for ip in proxylegacy.VIEWER_ALIASES})
    geolocation = os.path.join(directory, 'geolocation.json')
    with open(geolocation, 'w') as f:
        json.dump(geo, f)
    manifest = ('manifest_version = 3\nname = "tiktok-local"\nlanguage = "go"\n'
                '[local_server.config_stores.config_store]\nformat = "json"\n'
                f'file = {json.dumps(profile["sr_config"])}\n'
                '[local_server.secret_stores.secret_store]\nformat = "json"\n'
                f'file = {json.dumps(secret_store)}\n'
                '[local_server.geolocation]\nformat = "json"\n'
                f'file = {json.dumps(geolocation)}\n')
    filename = os.path.join(directory, 'fastly.toml')
    with open(filename, 'w') as f:
        f.write(manifest)
    os.chmod(filename, 0o600)
    return directory


# ---------------------------------------------------------------- engines
class Engine:
    def __init__(self, real=True):
        self.real = real
        self.procs, self.ready, self.failed = {}, threading.Event(), None
        self.lock = threading.Lock()                # one trace at a time: the stub log is shared
        self.notes, self.sources, self.hosts = [], {}, {}
        self.stub = None
        self.last = None                            # viewer 1 of the next replay
        self.ovr_key = {}                           # which overrides falco-ovr / falco-legacy-ovr is running
        self.legacy = None                          # the legacy edges of the profile, when its bundle has them
        self.sr_key = json.dumps([{}, {}, None])    # which Stream Router overrides viceroy is running
        self.sr_secrets = None                      # the secret store it runs on (None: the launch one)

    # ---- lifecycle
    def boot(self):
        try:
            self._prepare()
            self.stub = StubOrigin(PORTS['stub'])
            # The middle first: the edge's origin fetches land on it.
            self._start_cf('middle')
            sr_dir = os.path.join(SR_ROOT, 'src')
            sr_args = ['--env', 'test', '--skip-build']
            if DELIVERY_PROFILE:
                sr_dir = prepare_profile_runtime(DELIVERY_PROFILE)
                sr_args = ['--file', WASM]
            elif os.environ.get('UI_WORK_DIR'):
                sr_dir = prepare_profile_runtime({
                    'sr_config': os.environ.get('SR_CONFIG_STORE') or os.path.join(WORK, 'config_store.json'),
                    'secret_store': os.environ.get('SECRET_STORE') or os.path.join(FIXTURES, 'secret_store.json'),
                })
                sr_args = ['--file', WASM]
            self.sr_launch = (['fastly', 'compute', 'serve', *sr_args, '--addr', f'{CLIENT_IP}:{PORTS["sr"]}'], sr_dir)
            self._start('sr', self.sr_launch[0], cwd=sr_dir, host=CLIENT_IP, wait=120)
            self._start_falco('falco', self.vcl_stub)
            self._start_cf('cf')
            self.ready.set()
            log(f'ready on {", ".join(f"{k}:{v}" for k, v in PORTS.items())}')
        except Exception as err:                    # surfaced to the page, not just the terminal
            self.failed = str(err)
            log(f'engine failed: {err}')
            self.ready.set()

    def stop(self):
        proxylegacy.stop_all()
        for name, proc in list(self.procs.items()):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
        for proc in self.procs.values():
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        self.procs.clear()
        if self.stub:
            self.stub.server.shutdown()
            self.stub.server.server_close()
            self.stub = None

    def _prepare(self):
        os.makedirs(WORK, exist_ok=True)
        os.chmod(LOCAL, 0o700)
        for name, port in PORTS.items():
            free_port(port, name, CLIENT_IP if name == 'sr' else '127.0.0.1')
        if not DELIVERY_PROFILE and not os.path.exists(os.environ.get('SECRET_STORE') or os.path.join(FIXTURES, 'secret_store.json')):
            raise RuntimeError('fixtures/secret_store.json is missing (the real staging keys, never committed)')
        if not os.path.exists(WASM):
            raise RuntimeError('src/bin/main.wasm is missing: run `tiktok run` once to build it')
        if not os.path.exists(VCL_FILE):
            raise RuntimeError(f'{VCL_FILE} is missing: fetch the deployed VCL with `tiktok refresh`')
        if not os.path.exists(os.path.join(CF_SNAPSHOT, 'snapshot.json')):
            raise RuntimeError('no CloudFront snapshot: fetch it with `tiktok refresh`')
        sr_config = prepare_sr_config()
        if sr_config and not DELIVERY_PROFILE and os.environ.get('SR_CONFIG_STORE'):
            self.notes.append(f'Stream Router config: {sr_config}. CDN snapshots and token-minter '
                              'keys are unchanged; downstream results do not validate this tenant.')
        self._check_wasm()

        vcl = open(VCL_FILE).read()
        self.vcl_text, self.vcl_tables = vcl, instrument.tables(vcl)
        self.vcl_stub = os.path.join(WORK, 'edge-stub.vcl')
        self.vcl_real = os.path.join(WORK, 'edge-real.vcl')
        for path, port in ((self.vcl_stub, PORTS['middle']), (self.vcl_real, None)):
            with open(path, 'w') as f:
                f.write(instrument.instrument(vcl, port))
            os.chmod(path, 0o600)

        if not os.path.exists(os.path.join(CF_MIDDLE_SNAPSHOT, 'snapshot.json')):
            raise RuntimeError('no middle CloudFront snapshot: fetch it with `tiktok refresh`')
        for hop, overlay in OVERLAYS.items():
            if overlay and not os.path.exists(overlay):
                raise RuntimeError(f'{hop} overlay {overlay} does not exist')
            if overlay:
                self.notes.append(f'The {hop} CloudFront runs with the overlay {overlay}: what it patches is '
                                  'not deployed.')
        if VOD_CANDIDATE:
            self.notes.append(f'VoD candidate: the Fastly VCL and both CloudFront hops are what {VOD_CANDIDATE} '
                              'would deploy, validation off as deployed.')
        if MIDDLE_ORIGIN == 'real':
            self.notes.append('The simulated middle fetches the real origins: its manifest rewriter works on the '
                              'real manifests.')
        snapshot = read_json(os.path.join(CF_SNAPSHOT, 'snapshot.json'), {})
        middle = read_json(os.path.join(CF_MIDDLE_SNAPSHOT, 'snapshot.json'), {})
        self.middle_host = (middle.get('aliases') or [''])[0]
        if DELIVERY_PROFILE:
            self.middle_host = DELIVERY_PROFILE['hosts']['middle']
            self.notes.append(f'Delivery profile: {DELIVERY_PROFILE["name"]}. '
                              + ('BFF token minting uses this bundle’s signing keys.'
                                 if DELIVERY_PROFILE['token_mode'] == 'bff-kvs' else
                                 'Token minting is disabled, matching this Stream Router snapshot.'))
        for name, snap in (('edge', snapshot), ('middle', middle)):
            for meta in (snap.get('lambdas') or {}).values():
                if not os.path.exists(os.path.join(CF_MIDDLE_SNAPSHOT if name == 'middle' else CF_SNAPSHOT,
                                                   meta.get('dir') or '', 'index.js')):
                    self.notes.append(f'Lambda@Edge {meta.get("name")}:{meta.get("version")} has no code in the '
                                      f'{name} snapshot: refresh it.')

        hosts = read_json(os.path.join(FIXTURES, 'configs', 'cfg_cdnHosts.json'), {})
        live = [h['host'] for h in hosts.values() if h.get('sid')]
        self.hosts = {
            'fastly': next((h for h in live if 'fastly' in h), os.environ.get('EDGE_HOST', 'edge-fastly-m6web.live.staging.6cloud.fr')),
            'cloudfront': next((h for h in live if '-cf-' in h), (snapshot.get('aliases') or [''])[-1]),
        }
        if DELIVERY_PROFILE:
            self.hosts = {edge: DELIVERY_PROFILE['hosts'][edge] for edge in ('fastly', 'cloudfront')}
        self.fastly_backends = instrument.backends(vcl)
        self.kvs = {}
        for arn in (snapshot.get('stores') or {}):
            self.kvs.update(read_json(os.path.join(CF_SNAPSHOT, 'kvs', arn.rsplit('/', 1)[-1] + '.json'), {}))
        self.sources = {
            'vcl': VCL_FILE,
            'snippet_lines': instrument.snippet_lines(vcl),
            'snippets': fastly_snippet_files(CDN_VIDEO),
            'edge_function': _exists(os.path.join(CDN_VIDEO, 'packages', 'edge-function', 'edge-function.js')),
            'edge_module': _exists(os.path.join(CDN_VIDEO, '.cloud', 'terraform', 'modules', 'edge-distribution', 'main.tf')),
            'middle_module': _exists(os.path.join(CDN_VIDEO, '.cloud', 'terraform', 'modules', 'video-distribution', 'main.tf')),
            'rewriter': _exists(os.path.join(CDN_VIDEO, 'packages', 'lambda-video-manifest-rewriter-mpv2', 'src', 'index.ts')),
            'packages': os.path.join(CDN_VIDEO, 'packages') if os.path.isdir(CDN_VIDEO) else None,
        }
        if not os.path.isdir(CDN_VIDEO):
            self.notes.append(f'No cdn-video checkout at {CDN_VIDEO} (set CDN_VIDEO_DIR): source links to '
                              'the Terraform and VCL templates are off.')
        self.artifacts = {
            'vcl': {'path': VCL_FILE, 'mtime': int(os.path.getmtime(VCL_FILE))},
            'cloudfront': {'path': CF_SNAPSHOT, 'distribution': snapshot.get('distribution_id'),
                           'stage': snapshot.get('stage'),
                           'mtime': int(os.path.getmtime(os.path.join(CF_SNAPSHOT, 'snapshot.json')))},
            'wasm': {'path': WASM, 'mtime': int(os.path.getmtime(WASM))},
        }
        self.artifacts['middle'] = {'path': CF_MIDDLE_SNAPSHOT, 'distribution': middle.get('distribution_id'),
                                    'mtime': int(os.path.getmtime(os.path.join(CF_MIDDLE_SNAPSHOT, 'snapshot.json')))}
        if DELIVERY_PROFILE and DELIVERY_PROFILE.get('legacy_vcl'):
            self._prepare_legacy(DELIVERY_PROFILE)
        if CF_FUNCTION:
            self.sources['edge_function'] = CF_FUNCTION
            self.artifacts['edge_function'] = {'path': CF_FUNCTION, 'mtime': int(os.path.getmtime(CF_FUNCTION))}
            self.notes.append(f'CloudFront edge runs local function {CF_FUNCTION}; this is a simulation, not a deployment.')

    def _prepare_legacy(self, profile):
        """The legacy Fastly and CloudFront edges: their own deployed VCL and snapshot. Prod chains them edge -> edge
        (the legacy Fastly's backend is the legacy CloudFront edge), staging sends the legacy Fastly to the middle."""
        vcl, hosts = open(profile['legacy_vcl']).read(), profile['legacy_hosts']
        backends = set(instrument.backends(vcl).values())
        to_cf = hosts['cloudfront'] in backends or any('legacy-edge-cf' in (h or '') for h in backends)
        self.legacy = {'hosts': dict(hosts), 'vcl_text': vcl, 'tables': instrument.tables(vcl), 'to_cf': to_cf,
                       'snapshot': profile['legacy_edge_snapshot'], 'stub_port': PORTS['cf-legacy' if to_cf else 'middle'],
                       'vcl_stub': os.path.join(WORK, 'edge-legacy-stub.vcl'),
                       'vcl_real': os.path.join(WORK, 'edge-legacy-real.vcl')}
        for path, port in ((self.legacy['vcl_stub'], self.legacy['stub_port']), (self.legacy['vcl_real'], None)):
            with open(path, 'w') as f:
                f.write(instrument.instrument(vcl, port))
            os.chmod(path, 0o600)
        legacy_snapshot = read_json(os.path.join(profile['legacy_edge_snapshot'], 'snapshot.json'), {})
        self.artifacts['legacy'] = {'vcl': profile['legacy_vcl'], 'cloudfront': profile['legacy_edge_snapshot'],
                                    'distribution': legacy_snapshot.get('distribution_id'), 'hosts': hosts,
                                    'chain': 'legacy fastly -> legacy cloudfront -> middle' if to_cf else 'legacy fastly -> middle'}

    def _check_wasm(self):
        if os.path.realpath(WASM) != os.path.realpath(os.path.join(SR_ROOT, 'src', 'bin', 'main.wasm')):
            # another revision's build (SR_WASM): the checkout's sources say nothing about it
            self.notes.append(f'Stream Router runs {os.path.realpath(WASM)}.')
            return
        stamp = WASM + '.sources'
        try:
            done = subprocess.run(
                f"find '{os.path.join(SR_ROOT, 'src')}' \\( -name '*.go' -o -name 'go.mod' -o -name 'go.sum' -o -name 'fastly*.toml' \\) "
                "-print0 | sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -d' ' -f1",
                shell=True, capture_output=True, text=True, timeout=30)
            if not os.path.exists(stamp) or open(stamp).read().strip() != done.stdout.strip():
                self.notes.append('Stream Router sources changed since main.wasm was built: the trace runs the '
                                  'old binary. `tiktok run --build` rebuilds it.')
        except (OSError, subprocess.SubprocessError):
            pass

    def _start(self, name, cmd, cwd, host='127.0.0.1', wait=30):
        logfile = open(os.path.join(WORK, f'{name}.log'), 'w')
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=logfile, stderr=subprocess.STDOUT, start_new_session=True)
        self.procs[name] = proc
        port = PORTS[name]
        deadline = time.time() + wait
        while time.time() < deadline:
            if port_open(port, host):
                log(f'{name} up on {host}:{port}')
                return
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        tail = open(os.path.join(WORK, f'{name}.log')).read()[-600:]
        raise RuntimeError(f'{name} did not come up on {port}:\n{tail}')

    def _start_falco(self, name, vcl):
        work = os.path.join(WORK, name)
        os.makedirs(work, exist_ok=True)
        viewer = viewer_geo()
        with open(os.path.join(work, '.falco.yaml'), 'w') as f:
            f.write(f'simulator:\n  port: {PORTS[name]}\n  overrides:\n'
                    f'    client.geo.country_code: {json.dumps(viewer["country_code"])}\n'
                    f'    client.as.number: {int(viewer["as_number"])}\n')
        self._start(name, ['falco', 'simulate', vcl], cwd=work)

    def _start_cf(self, name):
        """One CloudFront hop on cf-simulate. cf: the edge, whose origin is the middle simulator;
        cf-proxy: the edge towards the real origins; middle: the middle, whose origin is the stub
        (the real origins with --middle-origin real)."""
        hop = 'middle' if name == 'middle' else 'edge'
        legacy = name.startswith('cf-legacy')       # cf-legacy, cf-legacy-proxy: the legacy CloudFront edge
        snapshot = CF_MIDDLE_SNAPSHOT if hop == 'middle' else self.legacy['snapshot'] if legacy else CF_SNAPSHOT
        host = (self.middle_host if hop == 'middle' else
                self.legacy['hosts']['cloudfront'] if legacy else self.hosts['cloudfront'])
        cmd = ['node', CF_SIMULATE, '--snapshot', snapshot, '--port', str(PORTS[name]), '--host', host,
               '--work-dir', os.path.join(WORK, name), '--proxy']
        if hop == 'middle':
            if MIDDLE_ORIGIN != 'real':
                cmd += ['--origin', f'http://127.0.0.1:{PORTS["stub"]}']
        elif name not in ('cf-proxy', 'cf-legacy-proxy'):
            # Only the middle origin is the middle simulator; any other edge origin (the nothing
            # bucket of the default behavior) is the stub, which answers it as S3 would.
            cmd += ['--origin-map', f'{self.middle_host}=http://127.0.0.1:{PORTS["middle"]}',
                    '--origin', f'http://127.0.0.1:{PORTS["stub"]}']
        if OVERLAYS[hop]:
            cmd += ['--overlay', OVERLAYS[hop]]
        if hop == 'edge' and CF_FUNCTION:
            cmd += ['--function', CF_FUNCTION]
        self._start(name, cmd, cwd=HERE)

    def _cf_traces(self, name):
        """The full traces cf-simulate kept since the last call."""
        try:
            _, _, body = http_get(f'http://127.0.0.1:{PORTS[name]}/__cf-simulate/traces', timeout=5)
            return json.loads(body)
        except (OSError, ValueError):
            return []

    def _middle_record(self, mode, trace=None, answer=None):
        """What the middle did: its own trace (sim) or the one predicted from its snapshot (real),
        plus what reached the stub origin, which a Lambda@Edge fetching for itself does not report."""
        record = {'mode': mode, 'trace': trace, 'answer': answer, 'origin_seen': []}
        if mode == 'sim' and MIDDLE_ORIGIN == 'real':
            seen = real_origin_seen(trace)
            if seen:
                record['origin_seen'].append(seen)
        elif mode == 'sim':
            for seen in self.stub.take():
                status, headers, body = self.stub.answer(seen['url'], seen.get('host'))
                record['origin_seen'].append(dict(seen, status=status, resp_headers=headers,
                                                  body=body.decode('utf-8', 'replace'), mode='stub'))
        return record

    def _predict_middle(self, url, headers, answer):
        """Real mode: the real middle answered. What it did is predicted by the middle simulator in
        trace mode, from what the edge sent it."""
        headers = {k: v for k, v in (headers or {}).items() if k.lower() != 'host'}
        try:
            _, _, body = http_get(f'http://127.0.0.1:{PORTS["middle"]}{url or "/"}',
                                  dict(headers, **{'x-cf-simulate-mode': 'trace'}))
            self._cf_traces('middle')
            return self._middle_record('predicted', json.loads(body), answer)
        except (OSError, ValueError) as err:
            return self._middle_record('predicted', {'error': f'middle simulator: {err}'}, answer)

    def ensure(self, name):
        """Start an engine only some traces need (the real-origin ones) on first use."""
        if name in self.procs and self.procs[name].poll() is None:
            return
        if name == 'falco-real':
            self._start_falco(name, self.vcl_real)
        elif name in ('falco-legacy', 'falco-legacy-real'):
            if self.legacy['to_cf'] and name == 'falco-legacy':
                self.ensure('cf-legacy')            # its stub backend is the legacy CloudFront edge
            self._start_falco(name, self.legacy['vcl_stub' if name == 'falco-legacy' else 'vcl_real'])
        elif name in ('cf-proxy', 'cf-legacy', 'cf-legacy-proxy'):
            self._start_cf(name)

    # ---- stores
    def stores(self):
        """The edge stores as the page lists them. Key material is withheld: only its key shows."""
        token_keys = set()
        try:
            token_keys = set(json.loads(self.kvs.get('token_config') or '{}').get('tokens') or [])
        except ValueError:
            pass

        def entry(key, value, secret):
            return {'key': key, 'value': None if secret else value, 'secret': secret}
        return {
            'cloudfront': {'label': 'CloudFront KVS (edge function)', 'entries': [
                entry(k, v, k in token_keys or bool(SECRET_KEY_RE.search(k))) for k, v in sorted(self.kvs.items())]},
            'fastly': {'label': 'Fastly dictionaries (VCL tables)', 'tables': {
                name: [entry(k, v, name in SECRET_TABLES) for k, v in sorted(items.items())]
                for name, items in self.vcl_tables.items()}},
        }

    @staticmethod
    def _overrides(inp):
        """{'cloudfront': {k: v|None}, 'fastly': {table: {k: v|None}}}, validated."""
        raw = inp.get('overrides') or {}
        def clean(d):
            if not isinstance(d, dict):
                raise ValueError('overrides must be objects')
            for k, v in d.items():
                if v is not None and not isinstance(v, str):
                    raise ValueError(f'override {k}: the value must be a string or null')
            return d
        fastly = {t: clean(items) for t, items in clean_tables(raw.get('fastly') or {}).items()}
        sr = raw.get('stream_router') or {}
        if not isinstance(sr, dict) or not all(isinstance(v, dict) for v in sr.values()):
            raise ValueError('stream_router overrides must be {store key: JSON merge patch object}')
        wasm = raw.get('stream_router_wasm')
        if wasm is not None and not (isinstance(wasm, str) and wasm.endswith('.wasm') and os.path.isfile(wasm)
                                     and os.path.realpath(wasm).startswith(os.path.realpath(LOCAL) + os.sep)):
            raise ValueError('stream_router_wasm must be a .wasm file under the tiktok .local/')
        return {'cloudfront': clean(raw.get('cloudfront') or {}), 'fastly': {t: i for t, i in fastly.items() if i},
                'stream_router': sr, 'stream_router_secrets': clean(raw.get('stream_router_secrets') or {}),
                'stream_router_wasm': wasm and os.path.realpath(wasm)}     # Viceroy runs in another directory

    def _sr_for(self, patch, secrets=None, wasm=None):
        """Restart Stream Router on its config store with these JSON merge patches (RFC 7386), secret store
        entries ({name: value|null}) and binary (another revision's build), or back without."""
        secrets = secrets or {}
        key = json.dumps([patch, secrets, wasm], sort_keys=True)
        if key == self.sr_key:
            return
        proc = self.procs.pop('sr', None)
        if proc and proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        deadline = time.time() + 10
        while port_open(PORTS['sr'], CLIENT_IP) and time.time() < deadline:
            time.sleep(0.1)
        self.sr_key = None
        cmd, cwd = self.sr_launch
        self.sr_secrets = sr_secret_path()
        if patch or secrets or wasm:
            store = read_json(sr_store_path())
            unknown = set(patch) - set(store)
            if unknown:
                raise ValueError(f'no Stream Router config key {", ".join(sorted(unknown))}')
            for name, change in patch.items():
                store[name] = json.dumps(merge_patch(json.loads(store[name]), change))
            directory = os.path.join(WORK, 'sr-override')
            os.makedirs(directory, mode=0o700, exist_ok=True)
            path = os.path.join(directory, 'config_store.json')
            with open(path, 'w') as f:
                json.dump(store, f)
            os.chmod(path, 0o600)
            secret_store = sr_secret_path()
            if secrets:
                merged = dict(read_json(secret_store, {}) if secret_store else {}, **secrets)
                secret_store = os.path.join(directory, 'secret_store.json')
                with open(secret_store, 'w') as f:
                    json.dump({k: v for k, v in merged.items() if v is not None}, f)
                os.chmod(secret_store, 0o600)
            self.sr_secrets = secret_store
            cwd = prepare_profile_runtime({'sr_config': path, 'secret_store': secret_store}, directory)
            cmd = ['fastly', 'compute', 'serve', '--file', wasm or WASM, '--addr', f'{CLIENT_IP}:{PORTS["sr"]}']
        self._start('sr', cmd, cwd=cwd, host=CLIENT_IP, wait=120)
        self.sr_key = key

    def _falco_for(self, mode, overrides, tier='nominal'):
        """The falco to ask: the plain one, or one restarted on a VCL with the table overrides."""
        prefix = 'falco-legacy' if tier == 'legacy' else 'falco'
        vcl, tables = ((self.legacy['vcl_text'], self.legacy['tables']) if tier == 'legacy'
                       else (self.vcl_text, self.vcl_tables))
        fastly = overrides['fastly']
        unknown = set(fastly) - set(tables)
        if unknown and tier == 'nominal':
            raise ValueError(f'no Fastly table {", ".join(sorted(unknown))} in the {tier} VCL')
        # legacy: the overrides target the nominal VCL; a table the legacy VCL lacks is run as deployed (absent), the
        # Oracle judges what that absence means (no token_config: the legacy Fastly validates no SID, R-ED-3/4)
        fastly = {t: v for t, v in fastly.items() if t in tables}
        if not fastly:
            return prefix + '-real' if mode == 'real' else prefix
        name, key = prefix + '-ovr', json.dumps([mode, fastly], sort_keys=True)
        if key != self.ovr_key.get(name):
            proc = self.procs.pop(name, None)
            if proc and proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=5)
            path = os.path.join(WORK, 'edge-legacy-override.vcl' if tier == 'legacy' else 'edge-override.vcl')
            stub_port = self.legacy['stub_port'] if tier == 'legacy' else PORTS['middle']
            with open(path, 'w') as f:
                f.write(instrument.instrument(vcl, stub_port if mode == 'stub' else None, fastly))
            os.chmod(path, 0o600)
            self.ovr_key.pop(name, None)
            deadline = time.time() + 5
            while port_open(PORTS[name]) and time.time() < deadline:
                time.sleep(0.1)
            if tier == 'legacy' and self.legacy['to_cf'] and mode == 'stub':
                self.ensure('cf-legacy')
            self._start_falco(name, path)
            self.ovr_key[name] = key
        return name

    # ---- one trace
    def replay(self, inp):
        """Viewer 2, `delay` seconds after the last trace of the same path (traced first if needed)."""
        delay = float(inp.get('delay', 1))
        if delay < 0:
            raise ValueError('the delay must be positive')
        first = self.last
        if not (first and first.get('key') == _viewer_key(inp)):      # viewer 1 is this very request, not a sibling
            self.trace(inp)
            first = self.last
        second = dict(inp, query=inp.get('query2', inp.get('query')))
        if inp.get('viewer2_ip'):
            second['viewer_ip'] = inp['viewer2_ip']
        trace = self.trace(second, remember=False)
        trace = recorder.second_viewer(first['cache'], trace, delay,
                                       {'path': first['path'], 'query': first['query']})
        trace['replay'].update({'first_query': first['query'], 'first_id': first['id']})
        return trace

    def trace(self, inp, remember=True):
        if not self.ready.wait(timeout=180):
            raise RuntimeError('engines are still starting')
        if self.failed:
            raise RuntimeError(self.failed)
        path, extra = delivery.request_input(inp.get('path') or '', inp.get('query'), DELIVERY_PROFILE)
        # The UI explicitly selects its route; URL inference remains for older YAML scripts.
        inp = dict(inp, route=inp.get('route') if 'route' in inp else
                   delivery.request_route(inp.get('path') or '', DELIVERY_PROFILE))
        mode = 'real' if inp.get('origin') == 'real' and self.real else 'stub'
        overrides = self._overrides(inp)
        with self.lock:
            result = self._trace(path, extra, mode, inp, overrides)
        result['input']['source_url'] = inp.get('path')
        if remember:
            self.last = {'key': _viewer_key(inp), 'id': result['created'], 'path': path, 'origin': mode, 'query': extra,
                         'cache': result['cache']}
        return result

    def _trace(self, path, extra, mode, inp, overrides):
        route, viewer_ip, request_headers, token_ip = proxylegacy.request_options(inp)
        peer = viewer_ip if viewer_ip in proxylegacy.VIEWER_ALIASES else None   # viewer 2: its own local address
        fault = origin_fault(inp.get('origin_fault'))
        if self.stub:
            self.stub.fault = fault
        if inp.get('bff_go') is not None and not re.fullmatch(r'[0-9a-f]{40}', str(inp['bff_go'])):
            raise ValueError('bff_go must be a full commit sha')
        self._sr_for(overrides['stream_router'], overrides['stream_router_secrets'], overrides['stream_router_wasm'])
        notes = list(self.notes)
        if overrides['stream_router']:
            notes.append('Stream Router runs with config overrides: ' + json.dumps(overrides['stream_router']) + '.')
        if overrides['stream_router_secrets']:
            notes.append('Stream Router runs with secret overrides: ' + ', '.join(sorted(overrides['stream_router_secrets'])) + '.')
        srtoken = None
        query = extra
        # srtoken "asis": the URL as given, nothing minted (a URL without srtoken stays without)
        if inp.get('srtoken') != 'asis' and (not DELIVERY_PROFILE or DELIVERY_PROFILE.get('token_mode') == 'bff-kvs'):
            from matrix import srtoken as faulted
            host = request_headers.get('Host') or next(
                (h for h in delivery.entry_points(DELIVERY_PROFILE) if h.startswith(('sr-', 'sr.'))), 'sr-m6web.live.staging.6cloud.fr')
            minted = faulted.mint(path, token_ip, inp.get('srtoken') or {}, inp.get('bff_go'), host)
            if minted:
                name, srtoken, minter = minted
                query = f'{name}={urllib.parse.quote(srtoken, safe="")}' + (f'&{extra}' if extra else '')
                notes.append(f'srtoken minted by {minter}.')
        sr_url = f'http://{CLIENT_IP}:{PORTS["sr"]}{path}' + (f'?{query}' if query else '')
        proxy = None
        sr_log = os.path.join(WORK, 'sr.log')
        offset = os.path.getsize(sr_log) if os.path.exists(sr_log) else 0
        try:
            if route == 'dns_failover':
                # Route 53 secondary: the SR hostname resolves to the CloudFront edge, SR never sees the request
                sr = {'status': None, 'headers': {}, 'error': 'bypassed by the DNS failover'}
            elif route == 'proxylegacy':
                target = urllib.parse.urlsplit(sr_url)
                recv = os.environ.get('PROXY_RECV_FILE') or (DELIVERY_PROFILE or {}).get('proxy_recv')
                source = inp.get('proxy_recv_source')            # another revision's 35_legacy_vcl_proxy/main.tf
                if source is not None and not (isinstance(source, str) and os.path.isfile(source)
                                               and os.path.realpath(source).startswith(os.path.realpath(LOCAL) + os.sep)):
                    raise ValueError('proxy_recv_source must be a file under the tiktok .local/')
                if source or not recv:
                    recv = proxylegacy.local_recv(WORK, self.sr_secrets or os.environ.get('SECRET_STORE'), source)
                    notes.append(f'Proxylegacy runs recv VCL from {source or "the local Terraform checkout"}, not a deployed snapshot.')
                sr, proxy = proxylegacy.run(recv, PORTS['sr'],
                    target.path + ('?' + target.query if target.query else ''), viewer_ip, request_headers, WORK)
            else:
                status, headers, _ = http_get(sr_url, request_headers, source=peer)
                sr = {'status': status, 'headers': headers}
        except OSError as err:
            sr = {'status': None, 'headers': {}, 'error': str(err)}
        if os.path.exists(sr_log) and route != 'dns_failover':
            sr['observed'] = proxylegacy.observed_request(sr_log, offset, path)

        location = sr['headers'].get('location', '')
        if route == 'dns_failover':
            edge_path = path + (f'?{query}' if query else '')       # the srtoken goes to the edge as is
        elif location:
            parts = urllib.parse.urlsplit(location)
            edge_path = parts.path + (f'?{parts.query}' if parts.query else '')
        else:
            edge_path = path + (f'?{extra}' if extra else '')
            notes.append('Stream Router issued no redirect: both edges are traced with the bare path.')
        # Stream Router may redirect to a legacy edge (the pool's legacyHosts): the legacy pair runs then
        chosen_host = urllib.parse.urlsplit(location).hostname if location and route != 'dns_failover' else None
        tier = 'legacy' if self.legacy and chosen_host in self.legacy['hosts'].values() else 'nominal'
        hosts = self.legacy['hosts'] if tier == 'legacy' else self.hosts
        if tier == 'legacy':
            notes.append(f'Stream Router chose the legacy edge {chosen_host}: both lanes run the legacy edges '
                         f'({self.artifacts["legacy"]["chain"]}).')
        if inp.get('sid'):
            from matrix import sid as faulted_sid
            edge_path = faulted_sid.substitute(edge_path, inp['sid'],
                                                 read_json(self.sr_secrets or sr_secret_path() or '', {}).values())
            notes.append(f'The SID Stream Router issued was replaced before the edges ({json.dumps(inp["sid"])}).')

        if inp.get('segment') is not None:
            edge_path = delivery.segment_path(edge_path, inp['segment'])
            notes.append(f'The edges get the next request of the player: {inp["segment"]}, under the SID of the redirect.')

        raw = {'srtoken': srtoken, 'sr_url': sr_url, 'sr': sr, 'proxy': proxy, 'hosts': hosts, 'tier': tier,
               'edge_url': {'fastly': edge_path, 'cloudfront': edge_path},
               'origin': {}, 'middle': {}, 'notes': notes}

        if 'route' in inp and not location and route != 'dns_failover':
            raw['stop_at_router'] = True
            raw['notes'] = ['Router stopped this request; downstream CDNs were not called.']
            return recorder.build({'path': path, 'query': extra, 'client_ip': viewer_ip,
                                   'route': route, 'origin': mode}, raw, self.sources)

        # Fastly: falco runs the instrumented VCL; the middle simulator (or staging) answers its fetch.
        # The DNS failover (Route 53 secondary) only points at CloudFront.
        if route == 'dns_failover':
            raw['falco'] = {'error': 'not on the DNS failover path (Route 53 secondary = CloudFront)', 'flows': []}
        else:
            falco_name = self._falco_for(mode, overrides, tier)
            self.ensure(falco_name)
            self._cf_traces('middle')
            self.stub.take()
            try:
                _, _, body = http_get(f'http://127.0.0.1:{PORTS[falco_name]}{edge_path}', {'Host': hosts['fastly']},
                                      source=peer)
                raw['falco'] = json.loads(body)
            except (OSError, ValueError) as err:
                raw['falco'] = {'error': f'falco: {err}', 'flows': []}
            if mode == 'stub':
                seen = self._cf_traces('middle')
                if seen:
                    raw['middle']['fastly'] = self._middle_record('sim', seen[-1])
            else:
                bereq = [f.get('bereq') for f in raw['falco'].get('flows', []) if f.get('bereq')]
                fetch = [f.get('beresp') for f in raw['falco'].get('flows', []) if f.get('beresp')]
                if bereq:
                    answer = None
                    if fetch:
                        answer = {'status': fetch[-1].get('status_code') or fetch[-1].get('status'),
                                  'headers': fetch[-1].get('headers')}
                    raw['middle']['fastly'] = self._predict_middle(bereq[-1].get('url'), bereq[-1].get('headers'), answer)

        # CloudFront: the edge simulator runs the whole edge; in stub mode its origin is the middle
        # simulator, whose origin is the stub. In real mode the edge fetches the real middle.
        cf_name = ('cf-legacy' if tier == 'legacy' else 'cf') + ('' if mode == 'stub' else '-proxy')
        self.ensure(cf_name)
        viewer = viewer_geo()
        cf_headers = {'Host': request_headers.get('Host', self.hosts['cloudfront']) if route == 'dns_failover'
                      else hosts['cloudfront'], 'cloudfront-viewer-country': viewer['country_code'],
                      'cloudfront-viewer-asn': str(viewer['as_number'])}
        if overrides['cloudfront']:
            cf_headers['x-cf-simulate-kvs'] = json.dumps(overrides['cloudfront'])
        self._cf_traces(cf_name)
        self._cf_traces('middle')
        self.stub.take()
        try:
            http_get(f'http://127.0.0.1:{PORTS[cf_name]}{edge_path}', cf_headers, source=peer)
        except OSError as err:
            notes.append(f'cf-simulate: {err}')
        edge = self._cf_traces(cf_name)
        raw['cf'] = edge[-1] if edge else {'error': 'cf-simulate recorded no trace'}
        if mode == 'stub':
            seen = self._cf_traces('middle')
            if seen:
                raw['middle']['cloudfront'] = self._middle_record('sim', seen[-1])
        elif raw['cf'].get('origin', {}).get('reached'):
            oreq, oresp = raw['cf'].get('origin_request') or {}, raw['cf'].get('origin_response') or {}
            raw['middle']['cloudfront'] = self._predict_middle(
                oreq.get('url'), oreq.get('headers'), {'status': oresp.get('status'), 'headers': oresp.get('headers')})

        if overrides['cloudfront'] or overrides['fastly']:
            n = len(overrides['cloudfront']) + sum(len(i) for i in overrides['fastly'].values())
            notes.append(f'{n} store override(s) apply to this trace: ' + ', '.join(
                [f'kvs {k}' for k in overrides['cloudfront']]
                + [f'{t}.{k}' for t, items in overrides['fastly'].items() for k in items]) + '.')
        shown = dict(overrides, stream_router_secrets=sorted(overrides['stream_router_secrets']))   # names only
        result = recorder.build({'path': path, 'query': extra, 'client_ip': viewer_ip, 'origin': mode, 'route': route,
                                 'overrides': shown}, raw, self.sources)
        result['artifacts'] = self.artifacts
        return result

    def meta(self):
        import cli
        return {
            'ready': self.ready.is_set() and not self.failed, 'failed': self.failed,
            'presets': (DELIVERY_PROFILE.get('presets', []) if DELIVERY_PROFILE else
                        [{'path': p, 'label': label} for p, label in cli.PATHS]),
            'delivery_profile': DELIVERY_PROFILE['name'] if DELIVERY_PROFILE else None,
            'entry_points': delivery.entry_points(DELIVERY_PROFILE),
            'hosts': self.hosts, 'notes': self.notes, 'real': self.real,
            'artifacts': getattr(self, 'artifacts', {}), 'ports': PORTS,
            'cdn_video': CDN_VIDEO if os.path.isdir(CDN_VIDEO) else None,
        }


def _viewer_key(inp):
    """The request of viewer 1: a trace input without what only viewer 2 changes (a segment or a fault is its own)."""
    return json.dumps({k: v for k, v in inp.items() if k not in ('delay', 'query2', 'viewer2_ip', 'route')},
                      sort_keys=True, default=str)


def origin_fault(value):
    """The origin state of a trace, validated: {status: 400-599, delay_ms: 0-30000, cache_control: str} or None."""
    if not value:
        return None
    if not isinstance(value, dict) or set(value) - {'status', 'delay_ms', 'cache_control'}:
        raise ValueError('origin_fault must be {"status", "delay_ms", "cache_control"}')
    status, delay = value.get('status'), value.get('delay_ms', 0)
    if status is not None and not (isinstance(status, int) and 400 <= status <= 599):
        raise ValueError('origin_fault.status must be an HTTP error status (400-599)')
    if not (isinstance(delay, int) and 0 <= delay <= 30000):
        raise ValueError('origin_fault.delay_ms must be 0-30000')
    if value.get('cache_control') is not None and not isinstance(value['cache_control'], str):
        raise ValueError('origin_fault.cache_control must be a string')
    return dict(value, delay_ms=delay)


def merge_patch(target, patch):
    """RFC 7386: objects merge key by key, null removes, anything else replaces."""
    if not isinstance(patch, dict):
        return patch
    out = dict(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = merge_patch(out.get(k), v)
    return out


def viewer_geo():
    """Where the local viewer is, for all three hops: Stream Router's geolocation fixture for 127.0.0.1."""
    return read_json(os.path.join(FIXTURES, 'geolocation.json'))[CLIENT_IP]


def sr_store_path():
    """The config store Stream Router was started on (see Engine.boot)."""
    if DELIVERY_PROFILE:
        return DELIVERY_PROFILE['sr_config']
    if os.environ.get('UI_WORK_DIR'):
        return os.environ.get('SR_CONFIG_STORE') or os.path.join(WORK, 'config_store.json')
    return os.path.join(FIXTURES, 'config_store.json')


def sr_secret_path():
    if DELIVERY_PROFILE:
        return DELIVERY_PROFILE.get('secret_store')
    return os.environ.get('SECRET_STORE') or os.path.join(FIXTURES, 'secret_store.json')


def clean_tables(d):
    if not isinstance(d, dict):
        raise ValueError('fastly overrides must be {table: {key: value}}')
    return d


def _exists(path):
    return path if os.path.exists(path) else None


def fastly_snippet_files(cdn_video):
    """{snippet name: template path} read off cdn-video's 60_fastly/*.tf snippet declarations."""
    found = {}
    tf_dir = os.path.join(cdn_video, '.cloud', 'terraform', '60_fastly')
    if not os.path.isdir(tf_dir):
        return found
    for tf in sorted(os.listdir(tf_dir)):
        if not tf.endswith('.tf'):
            continue
        text = open(os.path.join(tf_dir, tf)).read()
        names = list(re.finditer(r'name\s*=\s*"([^"]+)"', text))
        for i, m in enumerate(names):
            chunk = text[m.end():names[i + 1].start() if i + 1 < len(names) else len(text)]
            ref = re.search(r'\$\{path\.module\}/(vcl/[^"]+\.vcl)', chunk)
            if ref:
                found.setdefault(m.group(1), os.path.join(tf_dir, ref.group(1)))
    return found


# ---------------------------------------------------------------- delivery selection
def capture_delivery():
    return {'profile': DELIVERY_PROFILE, 'vcl': VCL_FILE, 'edge': CF_SNAPSHOT,
            'middle': CF_MIDDLE_SNAPSHOT, 'function': CF_FUNCTION, 'overlays': dict(OVERLAYS),
            'config': os.environ.get('SR_CONFIG_STORE'), 'secrets': os.environ.get('SECRET_STORE')}


def apply_delivery(config):
    """Called only while the controller holds its lock and every previous engine is stopped."""
    global DELIVERY_PROFILE, VCL_FILE, CF_SNAPSHOT, CF_MIDDLE_SNAPSHOT, CF_FUNCTION
    DELIVERY_PROFILE, VCL_FILE = config['profile'], config['vcl']
    CF_SNAPSHOT, CF_MIDDLE_SNAPSHOT, CF_FUNCTION = config['edge'], config['middle'], config['function']
    OVERLAYS.update(config['overlays'])
    for key, value in (('SR_CONFIG_STORE', config['config']), ('SECRET_STORE', config['secrets'])):
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    # The minter module captures these paths on first import. Never retain another tenant's keys.
    if 'e2e_test' in sys.modules:
        minter = sys.modules['e2e_test']
        minter.SECRET_STORE = config['secrets'] or os.path.join(FIXTURES, 'secret_store.json')
        minter.bff.SECRET_STORE = minter.SECRET_STORE


def real_origin_seen(trace):
    """What a Lambda@Edge that answered for the origin read from it: fetched again, as the lambda
    does (the origin domain, TLS and Host on the viewer host, no ?token=), so the page can show what
    it changed. None when no lambda answered."""
    import http.client
    import ssl
    answered = any(e.get('stage') == 'origin-request' and e.get('returned') == 'response'
                   for e in (trace or {}).get('events') or [])
    oreq = (trace or {}).get('origin_request') or {}
    if not answered or not oreq.get('domain') or not oreq.get('host'):
        return None
    path, _, query = oreq['url'].partition('?')
    query = '&'.join(p for p in query.split('&') if p and not p.startswith('token='))
    url = path + (f'?{query}' if query else '')
    conn = http.client.HTTPSConnection(oreq['domain'], timeout=15)
    try:
        sock = socket.create_connection((oreq['domain'], 443), timeout=15)
        conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=oreq['host'])
        conn.request('GET', url, headers={'Host': oreq['host']})
        resp = conn.getresponse()
        body = resp.read().decode('utf-8', 'replace')
        return {'url': url, 'host': oreq['host'], 'status': resp.status, 'mode': 'real',
                'resp_headers': {k.lower(): v for k, v in resp.getheaders()}, 'body': body}
    except OSError as err:
        return {'url': url, 'host': oreq['host'], 'status': None, 'mode': 'real', 'body': f'origin: {err}'}
    finally:
        conn.close()


def build_vod_candidate(cdn):
    """Point the VCL and both overlays at what the cdn-video checkout would deploy on the selected
    VoD delivery profile."""
    global VCL_FILE
    if not DELIVERY_PROFILE or DELIVERY_PROFILE.get('service') != 'vod':
        raise ValueError('--vod-candidate needs a VoD delivery profile (--profile rtlde-staging-vod)')
    bundle = os.path.dirname(DELIVERY_PROFILE['vcl'])
    customer = (DELIVERY_PROFILE.get('presets') or [{}])[0].get('path', '').split('/')[1]
    out = os.path.join(WORK, 'vod-candidate')
    done = subprocess.run([sys.executable, os.path.join(HERE, 'vod-candidate.py'), '--validation-off',
                           cdn, bundle, out, customer, 'sid_key_bedrock_v1', os.devnull],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise ValueError((done.stderr or done.stdout).strip())
    VCL_FILE = os.path.join(out, 'vod-candidate.vcl')
    OVERLAYS['edge'] = OVERLAYS['edge'] or os.path.join(out, 'vod-candidate-overlay.json')
    OVERLAYS['middle'] = OVERLAYS['middle'] or os.path.join(out, 'vod-candidate-middle-overlay.json')


class ProfileController:
    """Serialize profile changes with requests; validate first and roll back failed startups."""
    def __init__(self, engine, profile_path=None):
        import autoconfig
        self.engine = engine
        self.lock = threading.RLock()
        self.launch = capture_delivery()
        self.active_id = 'launch' if profile_path or CF_FUNCTION or any(OVERLAYS.values()) or self.launch['config'] else 'legacy'
        if profile_path and not CF_FUNCTION and not any(OVERLAYS.values()):
            for key, path in autoconfig.registry()['profiles'].items():
                if os.path.realpath(path) == os.path.realpath(profile_path):
                    self.active_id = key
                    break
        self.launch_id = self.active_id

    @property
    def ready(self):
        return self.engine.ready

    @property
    def failed(self):
        return self.engine.failed

    def boot(self):
        with self.lock:
            self.engine.boot()

    def stop(self):
        with self.lock:
            self.engine.stop()

    def meta(self):
        with self.lock:
            return dict(self.engine.meta(), profile_id=self.active_id)

    def profiles(self):
        import autoconfig
        import cli
        with self.lock:
            entries = []
            for key, entry in autoconfig.read_json(autoconfig.CATALOG)['profiles'].items():
                available = False
                try:
                    delivery.load_profile(autoconfig.selected_profile(key))
                    available = True
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                entries.append({'id': key, 'name': entry['name'], 'available': available,
                                'presets': entry.get('presets', []),
                                'setup': f'tiktok autoconfig --profile {key}'})
            for key, path in autoconfig.registry()['profiles'].items():
                if '+' in key:                  # a bundle a matrix aspect derives (pools): <profile>+<what>
                    try:
                        entries.append({'id': key, 'name': delivery.load_profile(path)['name'], 'available': True,
                                        'presets': [], 'setup': 'tiktok matrix run --aspects=pools=protected'})
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
            legacy = self.legacy_config()
            available = all(os.path.isfile(p) for p in (legacy['vcl'],
                os.path.join(legacy['edge'], 'snapshot.json'), os.path.join(legacy['middle'], 'snapshot.json'),
                os.path.join(FIXTURES, 'secret_store.json')))
            entries.append({'id': 'legacy', 'name': 'M6 live — legacy local fixtures', 'available': available,
                            'presets': [{'path': p, 'label': label} for p, label in cli.PATHS],
                            'setup': 'tiktok refresh'})
            if self.launch_id == 'launch':
                entries.append({'id': 'launch', 'name': 'Launch configuration (custom)', 'available': True,
                                'presets': (self.launch['profile'] or {}).get('presets',
                                    [{'path': p, 'label': label} for p, label in cli.PATHS])})
            return {'selected': self.active_id, 'profiles': entries}

    def legacy_config(self):
        return {'profile': None, 'vcl': os.path.join(LOCAL, 'm6web-generated.vcl'),
                'edge': os.path.join(FIXTURES, 'cloudfront'), 'middle': os.path.join(FIXTURES, 'cloudfront-middle'),
                'function': None, 'overlays': {'edge': None, 'middle': None}, 'config': None, 'secrets': None}

    def select(self, profile_id):
        import autoconfig
        with self.lock:
            if profile_id == self.active_id:
                return self.meta()
            choice = next((p for p in self.profiles()['profiles'] if p['id'] == profile_id), None)
            if not choice or not choice['available']:
                raise ValueError(choice['setup'] if choice else 'Unknown delivery profile')
            if profile_id == 'legacy':
                config = self.legacy_config()
            elif profile_id == 'launch':
                config = self.launch
            else:
                profile = delivery.load_profile(autoconfig.selected_profile(profile_id))
                config = {'profile': profile, 'vcl': profile['vcl'], 'edge': profile['edge_snapshot'],
                          'middle': profile['middle_snapshot'], 'config': profile['sr_config'],
                          'secrets': profile.get('secret_store'), 'function': None,
                          'overlays': {'edge': None, 'middle': None}}
            previous = capture_delivery()
            real = self.engine.real
            self.engine.stop()
            apply_delivery(config)
            self.engine = Engine(real=real)
            self.engine.boot()
            if self.engine.failed:
                self.engine.stop()
                apply_delivery(previous)
                self.engine = Engine(real=real)
                self.engine.boot()
                if self.engine.failed:
                    raise ValueError('Both profile startups failed. Choose another profile or restart; check the local engine logs.')
                raise ValueError('Profile startup failed; previous configuration restored. Check the local engine logs.')
            self.active_id = profile_id
            return self.meta()

    def request(self, method, inp):
        with self.lock:
            if inp.get('profile_id') is not None and inp['profile_id'] != self.active_id:
                raise ValueError('The profile changed in another tab. Reload this page before running.')
            return getattr(self.engine, method)(inp)

    def trace(self, inp):
        return self.request('trace', inp)

    def replay(self, inp):
        return self.request('replay', inp)

    def stores(self):
        with self.lock:
            return self.engine.stores()


# ---------------------------------------------------------------- HTTP
def make_handler(engine):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, payload, ctype='application/json'):
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('content-type', ctype)
            self.send_header('content-length', str(len(body)))
            self.send_header('cache-control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            route = urllib.parse.urlsplit(self.path).path
            if route == '/api/meta':
                return self._send(200, engine.meta())
            if route == '/api/profiles':
                return self._send(200, engine.profiles())
            if route == '/api/stores':
                if not engine.ready.is_set() or engine.failed:
                    return self._send(503, {'error': engine.failed or 'engines are still starting'})
                return self._send(200, engine.stores())
            if route == '/':
                route = '/index.html'
            file = os.path.realpath(os.path.join(STATIC, route.lstrip('/')))
            if not file.startswith(STATIC + os.sep) or not os.path.isfile(file):
                return self._send(404, {'error': 'not found'})
            with open(file, 'rb') as f:
                self._send(200, f.read(), mimetypes.guess_type(file)[0] or 'application/octet-stream')

        def do_POST(self):
            route = urllib.parse.urlsplit(self.path).path
            if route not in ('/api/trace', '/api/replay', '/api/profile', '/api/matrix/trace'):
                return self._send(404, {'error': 'not found'})
            try:
                # these change the selected profile: same-origin only
                if route in ('/api/profile', '/api/matrix/trace'):
                    host = self.headers.get('Host')
                    allowed = (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}')
                    if BIND != '127.0.0.1' and host and re.fullmatch(r'[\d.]+:\d+', host):
                        allowed += (host,)                  # LAN by IP literal: no DNS name, no rebinding
                    if host not in allowed or self.headers.get('Origin') not in (None, f'http://{host}'):
                        return self._send(403, {'error': 'Cross-origin profile changes are not allowed'})
                length = int(self.headers.get('content-length') or 0)
                inp = json.loads(self.rfile.read(length) or b'{}')
                if route == '/api/profile':
                    if not isinstance(inp, dict) or set(inp) != {'profile_id'} or not isinstance(inp['profile_id'], str):
                        raise ValueError('Expected a profile_id from /api/profiles')
                    return self._send(200, engine.select(inp['profile_id']))
                if route == '/api/matrix/trace':
                    if not isinstance(inp, dict) or set(inp) != {'vector'} or not isinstance(inp['vector'], str):
                        raise ValueError('Expected a vector from /api/matrix/run')
                    from ui import matrix_api
                    return self._send(200, matrix_api.trace(inp['vector']))
                self._send(200, engine.trace(inp) if route == '/api/trace' else engine.replay(inp))
            except ValueError as err:
                self._send(400, {'error': str(err)})
            except Exception as err:
                traceback.print_exc()
                self._send(500, {'error': str(err)})

        def log_message(self, *args):
            pass

    return Handler


BIND = '127.0.0.1'


def main(argv):
    global BIND, CF_FUNCTION, DELIVERY_PROFILE, VCL_FILE, CF_SNAPSHOT, CF_MIDDLE_SNAPSHOT, MIDDLE_ORIGIN, VOD_CANDIDATE
    port, open_browser, real = int(os.environ.get('UI_PORT', '7691')), False, True
    profile_path = None
    i = 0
    while i < len(argv):
        if argv[i] == '--port':
            port, i = int(argv[i + 1]), i + 1
        elif argv[i] == '--bind' and i + 1 < len(argv):
            BIND, i = argv[i + 1], i + 1
        elif argv[i] == '--open':
            open_browser = True
        elif argv[i] == '--no-real':
            real = False
        elif argv[i] == '--delivery-profile' and i + 1 < len(argv):
            profile_path = os.path.expanduser(argv[i + 1])
            try:
                DELIVERY_PROFILE = delivery.load_profile(os.path.expanduser(argv[i + 1]))
            except (OSError, ValueError, KeyError) as err:
                print(f'Invalid delivery profile: {err}', file=sys.stderr)
                return 2
            VCL_FILE = DELIVERY_PROFILE['vcl']
            CF_SNAPSHOT = DELIVERY_PROFILE['edge_snapshot']
            CF_MIDDLE_SNAPSHOT = DELIVERY_PROFILE['middle_snapshot']
            os.environ['SR_CONFIG_STORE'] = DELIVERY_PROFILE['sr_config']
            if DELIVERY_PROFILE.get('secret_store'):
                os.environ['SECRET_STORE'] = DELIVERY_PROFILE['secret_store']
            i += 1
        elif argv[i] == '--cf-function' and i + 1 < len(argv):
            CF_FUNCTION = os.path.abspath(os.path.expanduser(argv[i + 1]))
            if not os.path.isfile(CF_FUNCTION):
                print(f'CloudFront function file does not exist: {CF_FUNCTION}', file=sys.stderr)
                return 2
            i += 1
        elif argv[i] in ('--edge-overlay', '--middle-overlay') and i + 1 < len(argv):
            OVERLAYS['edge' if argv[i] == '--edge-overlay' else 'middle'] = os.path.abspath(argv[i + 1])
            i += 1
        elif argv[i] == '--middle-origin' and i + 1 < len(argv) and argv[i + 1] in ('stub', 'real'):
            MIDDLE_ORIGIN, i = argv[i + 1], i + 1
        elif argv[i] == '--vod-candidate' and i + 1 < len(argv):
            VOD_CANDIDATE, i = os.path.abspath(os.path.expanduser(argv[i + 1])), i + 1
        elif argv[i] in ('-h', '--help'):
            print(__doc__.strip())
            return 0
        else:
            print(f'unknown option: {argv[i]}', file=sys.stderr)
            return 2
        i += 1

    if VOD_CANDIDATE:
        try:
            build_vod_candidate(VOD_CANDIDATE)
        except (OSError, ValueError) as err:
            print(f'VoD candidate: {err}', file=sys.stderr)
            return 2
    os.environ.setdefault('UI_WORK_DIR', WORK)
    engine = ProfileController(Engine(real=real), profile_path)
    try:                                         # bind first: a second instance must not start engines
        server = ThreadingHTTPServer((BIND, port), make_handler(engine))
    except OSError as err:
        log(f'cannot listen on {BIND}:{port}: {err.strerror} (another tiktok trace? try --port)')
        return 1
    atexit.register(engine.stop)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    threading.Thread(target=engine.boot, daemon=True).start()
    url = f'http://127.0.0.1:{port}'
    log(f'tiktok trace on {url} (engines starting; Stream Router takes a few seconds)')
    if BIND != '127.0.0.1':
        log(f'listening on {BIND}:{port}: reachable from the network')
    if open_browser:
        subprocess.Popen(['open', url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log('stopping')
    finally:
        engine.stop()
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
