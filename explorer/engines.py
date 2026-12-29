"""Private Tracer engines, one per configuration: a profile, optional branch artifacts, stub or real origin.

Each engine is a `ui/server.py` the scenario runner starts on free ports (scenario.Session): the Explorer never
touches the Tracer of `tiktok trace` nor the matrix runs. An engine starts in about 6 s and then traces in about 0.2 s.
"""
import json
import os
import tempfile
import threading
import time

ARTIFACTS = ('wasm', 'vcl', 'cf_function', 'edge_overlay', 'middle_overlay', 'proxy_recv', 'sr_config')
MAX_ALIVE = 6                    # compare A/B, each with its protected twin, plus one spare


def config_of(profile, variant=None, origin='stub'):
    """The scenario.Session config of an engine: the profile, the artifacts of a branch, the origin mode."""
    config = {'profile': profile}
    for key, value in (variant or {}).items():
        if key not in ARTIFACTS:
            raise ValueError(f'unknown variant artifact {key}: use {", ".join(ARTIFACTS)}')
        if value:
            path = os.path.abspath(os.path.expanduser(value))
            if not os.path.exists(path):
                raise ValueError(f'{key}: no file {path}')
            config[key] = path
    if origin not in ('stub', 'real'):
        raise ValueError('origin must be stub or real')
    if origin == 'real':
        config['middle_origin'] = 'real'
    return config


class Engines:
    def __init__(self, root, work):
        self.root, self.work = root, work
        self.alive = {}                  # key -> {session, config, used, started}
        self.lock = threading.Lock()
        self.starting = {}               # key -> threading.Lock, one start per key

    def get(self, config):
        """A ready engine for this config; starts it (and stops the least recently used one) when needed."""
        import sys
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        import scenario
        key = json.dumps(config, sort_keys=True)
        with self.lock:
            gate = self.starting.setdefault(key, threading.Lock())
        with gate:
            with self.lock:
                hit = self.alive.get(key)
                if hit and hit['session'].process and hit['session'].process.poll() is None:
                    hit['used'] = time.time()
                    return hit['session']
            self._evict()
            os.makedirs(self.work, mode=0o700, exist_ok=True)
            session = scenario.Session(tempfile.mkdtemp(prefix='engine-', dir=self.work), self.root)
            started = time.time()
            info = session.start(dict(config))
            with self.lock:
                self.alive[key] = {'session': session, 'config': config, 'used': time.time(),
                                   'started': round(time.time() - started, 1), 'notes': info.get('notes', [])}
            return session

    def _evict(self):
        with self.lock:
            if len(self.alive) < MAX_ALIVE:
                return
            key = min(self.alive, key=lambda k: self.alive[k]['used'])
            victim = self.alive.pop(key)
        victim['session'].stop()

    def state(self):
        with self.lock:
            return [{'config': e['config'], 'url': e['session'].url, 'idle_s': round(time.time() - e['used']),
                     'start_s': e['started']} for e in self.alive.values()]

    def stop_all(self):
        with self.lock:
            alive, self.alive = list(self.alive.values()), {}
        for e in alive:
            e['session'].stop()
