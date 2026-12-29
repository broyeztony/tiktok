"""tiktok explore: the Explorer in the browser (default http://127.0.0.1:7690), with the matrix and canary screens.

    python explorer/server.py [--port 7690]
"""
import argparse
import json
import os
import re
import signal
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from explorer.core import Explorer  # noqa: E402
from matrix import ruletable  # noqa: E402
from ui import canary_api, jobs, matrix_api  # noqa: E402

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
         '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png'}
STATE = os.path.join(ROOT, '.local', 'explorer', 'server.json')
LOCAL = os.path.join(ROOT, '.local')
RUNS, CANARY = os.path.join(LOCAL, 'matrix'), os.path.join(LOCAL, 'canary')
ALIASES = {'ui.css': os.path.join(ROOT, 'ui', 'static', 'style.css')}    # the matrix and canary screens' styles
JWT = re.compile(r'[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-.]+')


def smoke(body):
    token = body.get('srtoken')
    if not set(body) <= {'name', 'srtoken'} or not isinstance(body.get('name'), str) \
            or (token and not (isinstance(token, str) and JWT.fullmatch(token) and len(token) < 8192)):
        raise ValueError('Expected {name, srtoken?}: srtoken is a JWT (base64url parts, dots)')
    return canary_api.smoke(CANARY, body['name'], token or None)


def job(runner, body):
    if not set(body) <= {'kind', 'bases', 'profiles'}:
        raise ValueError('Expected {kind: run|refresh, bases, profiles}')
    return runner.start(body.get('kind'), body)


def make_handler(explorer):
    runner = jobs.Jobs(LOCAL)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload, ctype='application/json'):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, default=str).encode()
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _guard(self, fn):
            try:
                return self._send(200, fn())
            except KeyError as err:
                return self._send(400, {'error': f'missing {err}'})
            except (ValueError, TypeError) as err:
                return self._send(400, {'error': str(err)})
            except Exception as err:                          # an engine that failed to start, a crashed run
                return self._send(500, {'error': f'{type(err).__name__}: {err}'})

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            routes = {
                '/api/profiles': lambda: explorer.profiles(),
                '/api/topology': lambda: explorer.topology(q['profile']),
                '/api/trace': lambda: explorer.trace(q['id']),
                '/api/engines': lambda: explorer.engines.state(),
                '/api/stores': lambda: explorer.stores(q['profile']),
                '/api/config': lambda: explorer.config(q['base'], json.loads(q.get('aspects') or '{}')),
                '/api/custom': lambda: explorer.custom.get(q['name']) if q.get('name') else explorer.custom.list(),
                '/api/rules': ruletable.table,
                '/api/matrix/runs': lambda: {'runs': matrix_api.runs(RUNS)},
                '/api/matrix/run': lambda: matrix_api.summary(RUNS, q.get('name', '')),
                '/api/matrix/cluster': lambda: matrix_api.cluster(RUNS, q.get('name', ''), q.get('index', '0')),
                '/api/matrix/legend': matrix_api.legend,
                '/api/matrix/material': matrix_api.material,
                '/api/matrix/gap': lambda: matrix_api.gap(q.get('reference'), q.get('target')),
                '/api/matrix/jobs': runner.status,
                '/api/canary': lambda: canary_api.screen(CANARY, q.get('name', canary_api.DEFAULT), force='force' in q),
                '/api/canary/series': lambda: canary_api.series(q.get('name', canary_api.DEFAULT), int(q.get('hours', '1'))),
            }
            if url.path in routes:
                return self._guard(routes[url.path])
            name = 'index.html' if url.path in ('/', '') else url.path.lstrip('/')
            path = ALIASES.get(name) or os.path.realpath(os.path.join(STATIC, name))
            if name not in ALIASES and not path.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(path):
                return self._send(404, {'error': 'not found'})
            with open(path, 'rb') as f:
                return self._send(200, f.read(), TYPES.get(os.path.splitext(path)[1], 'application/octet-stream'))

        def do_POST(self):
            route = urllib.parse.urlsplit(self.path).path
            # a job runs commands and the smoke test sends requests to prod: never from another site's page
            host, port = self.headers.get('Host'), self.server.server_port
            if route in ('/api/matrix/jobs', '/api/canary/smoke') and (
                    host not in (f'127.0.0.1:{port}', f'localhost:{port}')
                    or self.headers.get('Origin') not in (None, f'http://{host}')):
                return self._send(403, {'error': 'cross-origin requests are not allowed'})
            try:
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}') if length < 1_000_000 else None
                if not isinstance(body, dict):
                    raise ValueError('the body must be a JSON object')
            except ValueError as err:
                return self._send(400, {'error': str(err)})
            routes = {
                '/api/run': lambda: explorer.run(body, follow=body.get('follow', True), twin=body.get('twin', True)),
                '/api/compare': lambda: explorer.compare(body),
                '/api/replay': lambda: explorer.replay(body),
                '/api/warm': lambda: explorer.warm(body.get('setup') or {}),
                '/api/custom': lambda: explorer.save_custom(body),
                '/api/custom/delete': lambda: explorer.custom.delete(body.get('name') or ''),
                '/api/vector': lambda: explorer.vector(body['vector']),
                '/api/engines/stop': lambda: explorer.engines.stop_all() or {'stopped': True},
                '/api/matrix/jobs': lambda: job(runner, body),
                '/api/canary/smoke': lambda: smoke(body),
            }
            if route not in routes:
                return self._send(404, {'error': 'not found'})
            return self._guard(routes[route])
    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=int(os.environ.get('EXPLORER_PORT', 7690)))
    args = parser.parse_args(argv)
    explorer = Explorer(ROOT)
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(explorer))
    os.makedirs(os.path.dirname(STATE), mode=0o700, exist_ok=True)
    with open(STATE, 'w') as f:
        json.dump({'pid': os.getpid(), 'port': args.port, 'url': f'http://127.0.0.1:{args.port}'}, f)

    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print(f'Explorer on http://127.0.0.1:{args.port}', flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()                       # free the port first: stopping the engines takes seconds
        explorer.stop()
        try:
            os.remove(STATE)
        except OSError:
            pass


if __name__ == '__main__':
    main()
