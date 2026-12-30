"""Execute local proxy recv snippets in Falco, forwarding to the actual SR WASM.

Viewer IP is a Falco request fixture; the Compute peer remains loopback. No
Python implementation of the proxy trust decision is used here.
"""
import atexit
import ipaddress
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request


# Second local peers a direct request can come from (viewer 2): loopback aliases in another /24 than 127.0.0.1.
VIEWER_ALIASES = ('127.0.2.2', '127.0.2.3')


def alias_ready(ip):
    """The loopback alias exists: a socket binds to it."""
    with socket.socket() as s:
        try:
            s.bind((ip, 0))
            return True
        except OSError:
            return False


def request_options(inp):
    route = inp.get('route', 'direct')
    if route not in ('direct', 'proxylegacy', 'dns_failover'):
        raise ValueError('route must be direct, proxylegacy or dns_failover')
    viewer = str(ipaddress.ip_address(inp.get('viewer_ip', '127.0.0.1')))
    if route == 'direct' and viewer != '127.0.0.1':
        if viewer not in VIEWER_ALIASES:
            raise ValueError(f'Direct requests come from 127.0.0.1 or a loopback alias ({", ".join(VIEWER_ALIASES)}); '
                             'use proxylegacy to emulate another viewer')
        if not alias_ready(viewer):
            raise ValueError(f'No loopback alias {viewer}: create it once with sudo ifconfig lo0 alias {viewer}')
    headers = inp.get('headers', {})
    if not isinstance(headers, dict) or len(headers) > 50:
        raise ValueError('headers must be a mapping with at most 50 entries')
    for key, value in headers.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                or not isinstance(value, str) or '\r' in value or '\n' in value
                or key.lower() in ('connection', 'content-length', 'transfer-encoding')):
            raise ValueError('Invalid request header')
    token_ip = str(ipaddress.ip_address(inp.get('token_ip', viewer)))
    return route, viewer, headers, token_ip


def local_recv(work, secret_store=None, source=None):
    """Use this checkout's proxy logic, with the active SR store's token if required.

    Only backend routing is replaced by the local harness. Never invent a token
    or switch to a different branch's code to make a trace succeed.
    """
    root = Path(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')).expanduser()
    source = Path(source) if source else root / '.cloud/terraform/35_legacy_vcl_proxy/main.tf'
    text = source.read_text()
    pieces = []
    for name in ('x-forwarded-proto', 'sr-client-ip', 'pass-all'):
        match = re.search(r'name\s*=\s*"' + name + r'"[\s\S]*?content\s*=\s*(<<-VCL\n([\s\S]*?)\n\s*VCL|("(?:\\.|[^"\\])*"))', text)
        if match:
            pieces.append(match[2] if match[2] is not None else json.loads(match[3]))
    snippet = '\n'.join(pieces)
    if not pieces or 'return(pass)' not in pieces[-1]:
        raise ValueError('Cannot extract local proxy recv VCL; configure PROXY_RECV_FILE explicitly')
    if '${local.proxy_token}' in snippet:
        store = Path(secret_store) if secret_store else root / 'integration-tests/fixtures/secret_store.json'
        values = json.loads(store.read_text()) if store.is_file() else {}
        token = values.get('proxy_token')
        if not isinstance(token, str) or not token or not re.fullmatch(r'[A-Za-z0-9_./+=:-]+', token):
            raise ValueError('Local proxy VCL requires a valid proxy_token in the active SR secret store')
        snippet = snippet.replace('${local.proxy_token}', token)
    if '${' in snippet:
        raise ValueError('Unsupported Terraform interpolation in proxy VCL; configure PROXY_RECV_FILE explicitly')
    target = Path(work) / 'local-proxy-recv.vcl'
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as output:
        output.write(snippet + '\n')
    return str(target)


class _Proxy:
    """One falco on the proxy recv VCL for one viewer IP, kept up between requests (a start costs ~600 ms)."""

    def __init__(self, snippet, sr_port, viewer, work):
        self.captured = []
        captured = self.captured

        class Bridge(BaseHTTPRequestHandler):
            def do_GET(self):
                # Falco follows backend redirects. Capture Compute's actual answer and
                # acknowledge it to Falco, keeping CDN routing in the tracer itself.
                wire = {k.lower(): v for k, v in self.headers.items()}
                connection = http.client.HTTPConnection('127.0.0.1', sr_port, timeout=40)
                try:
                    connection.request('GET', self.path, headers=wire)
                    response = connection.getresponse()
                    captured.append(({'status': response.status,
                                      'headers': {k.lower(): v for k, v in response.getheaders()}}, wire))
                    response.read()
                    self.send_response(200)
                    self.end_headers()
                finally:
                    connection.close()

            def log_message(self, *args):
                pass
        self.bridge = ThreadingHTTPServer(('127.0.0.1', 0), Bridge)
        self.worker = threading.Thread(target=self.bridge.serve_forever, daemon=True)
        self.worker.start()
        self.directory = Path(tempfile.mkdtemp(prefix='proxylegacy-', dir=work))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        (self.directory / '.falco.yaml').write_text(
            f'simulator:\n  port: {self.port}\n  overrides:\n    client.ip: {json.dumps(viewer)}\n')
        vcl = self.directory / 'proxy.vcl'
        vcl.write_text('backend local_sr {\n .host = "127.0.0.1";\n'
                       f' .port = "{self.bridge.server_port}";\n}}\n'
                       'sub vcl_recv {\n set req.backend = local_sr;\n' + snippet + '\n}\n')
        for file in self.directory.iterdir():
            file.chmod(0o600)
        log = (self.directory / 'falco.log').open('w')
        self.proc = subprocess.Popen(['falco', 'simulate', str(vcl)],
                                     cwd=self.directory, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        deadline = time.monotonic() + 15
        while True:
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=.2):
                    break
            except OSError:
                if self.proc.poll() is not None or time.monotonic() > deadline:
                    self.stop()
                    raise RuntimeError('proxylegacy Falco failed to start; check the recv VCL')
                time.sleep(.05)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.bridge.shutdown()
        self.bridge.server_close()
        self.worker.join()
        shutil.rmtree(self.directory, ignore_errors=True)   # the recv VCL holds the proxy token


_PROXIES = {}
_LOCK = threading.Lock()


def stop_all():
    with _LOCK:
        for proxy in _PROXIES.values():
            proxy.stop()
        _PROXIES.clear()


atexit.register(stop_all)


def run(recv_file, sr_port, path, viewer, headers, work):
    if not recv_file:
        raise ValueError('Proxy VCL is not configured for this delivery setup. Load a proxy-enabled scenario or bundle.')
    snippet = Path(recv_file).read_text()
    # Backend wiring belongs to the harness; only local recv snippets are accepted.
    if re.search(r'\b(?:backend|sub)\s+\w+', snippet):
        raise ValueError('proxy_recv must contain recv snippets, not a complete VCL service')
    key = (snippet, sr_port, viewer, work)
    with _LOCK:
        proxy = _PROXIES.get(key)
        if proxy and proxy.proc.poll() is not None:
            proxy.stop()
            proxy = None
        if not proxy:
            if len(_PROXIES) >= 4:                  # a few viewer IPs at most; drop the oldest
                _PROXIES.pop(next(iter(_PROXIES))).stop()
            proxy = _PROXIES[key] = _Proxy(snippet, sr_port, viewer, work)
        proxy.captured.clear()
        req = urllib.request.Request(f'http://127.0.0.1:{proxy.port}{path}', headers=headers)
        with urllib.request.urlopen(req, timeout=40) as response:
            json.load(response)
        if len(proxy.captured) != 1:
            raise RuntimeError('proxylegacy must forward exactly once to Compute')
        answer, wire = proxy.captured[0]
    # Never export proxy credentials or arbitrary request headers.
    evidence = {'viewer_ip': viewer, 'peer_ip': '127.0.0.1',
                'forwarded_ip': wire.get('x-sr-client-ip'),
                'proxy_token_present': bool(wire.get('x-sr-proxy-token')),
                'backend_reached': True, 'status': answer['status']}
    return answer, evidence


def observed_request(logfile, offset, path):
    """Return only fields actually logged by Compute for this serialized request."""
    deadline = time.monotonic() + 1
    while True:
        with open(logfile) as stream:
            stream.seek(offset)
            lines = stream.readlines()
        for line in reversed(lines):
            try:
                row = json.loads(line[line.index('{'):])
            except (ValueError, TypeError):
                continue
            if row.get('path') == path and row.get('status_code'):
                return {k: row.get(k) for k in ('client_ip', 'token_result', 'token_source', 'cc', 'asn', 'status_code')}
        if time.monotonic() >= deadline:
            return {}
        time.sleep(.02)
