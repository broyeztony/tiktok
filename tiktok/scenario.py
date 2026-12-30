"""Declarative Tracer scenarios: real local engines, assertions, and optional UI GIFs.

No shell commands or Python expressions are accepted in YAML. All runs are isolated
from the interactive Tracer; replay retains its documented cache prediction semantics.
"""
import argparse
import base64
import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = PROJECT_ROOT
ROOT = HERE
ACTIONS = {
    'start': {'profile', 'delivery_profile', 'cf_function', 'vcl', 'edge_snapshot', 'middle_snapshot',
              'sr_config', 'sr_overrides', 'secret_store', 'wasm', 'edge_overlay', 'middle_overlay', 'middle_origin', 'proxy_recv'},
    'restart': {'profile', 'delivery_profile', 'cf_function', 'vcl', 'edge_snapshot', 'middle_snapshot',
                'sr_config', 'sr_overrides', 'secret_store', 'wasm', 'edge_overlay', 'middle_overlay', 'middle_origin', 'proxy_recv'},
    'request': {'path', 'query', 'overrides', 'route', 'viewer_ip', 'token_ip', 'headers', 'segment'},
    'replay': {'query', 'delay', 'overrides'},
    'assert': {'equals', 'contains', 'not_contains', 'absent_hops', 'absent_steps'},
    'inspect': {'edge', 'hop', 'part', 'title', 'occurrence', 'capture', 'expect', 'contains', 'not_contains', 'caption', 'duration', 'show_body'},
}


def load_scenario(path):
    try:
        import yaml
    except ImportError:
        raise ValueError('Install requirements-scenario.txt in your Python environment') from None
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict) or set(data) - {'version', 'name', 'variables', 'steps'}:
        raise ValueError('Scenario must contain version, name, optional variables, and steps')
    if data.get('version') != 1 or not isinstance(data.get('name'), str):
        raise ValueError('Scenario requires version: 1 and a name')
    if not isinstance(data.get('variables', {}), dict):
        raise ValueError('variables must be a mapping')
    steps = data.get('steps')
    if not isinstance(steps, list) or not steps or len(steps) > 200:
        raise ValueError('Provide between 1 and 200 steps')
    for number, step in enumerate(steps, 1):
        if not isinstance(step, dict) or len(step) != 1:
            raise ValueError(f'Step {number}: expected one action')
        action, args = next(iter(step.items()))
        if action not in ACTIONS or not isinstance(args, dict) or set(args) - ACTIONS[action]:
            raise ValueError(f'Step {number}: unknown action or fields in {action}')
    if next(iter(steps[0])) != 'start':
        raise ValueError('First step must be start')
    return data


def expand(value, variables):
    if isinstance(value, dict):
        return {k: expand(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v, variables) for v in value]
    if not isinstance(value, str):
        return value
    def get(match):
        name = match.group(1)
        if name not in variables:
            raise ValueError(f'Unknown variable: {name}')
        return variables[name]
    exact = re.fullmatch(r'\$\{([\w-]+)\}', value)
    if exact:
        return copy.deepcopy(get(exact))
    return re.sub(r'\$\{([\w-]+)\}', lambda m: str(get(m)), value)


def merge(base, patch):
    """patch merged into base: mappings recursively, null deletes, anything else replaces."""
    out = dict(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def apply_sr_overrides(profile, overrides, work, keys_given=False):
    """Patch the profile's Stream Router config store ({store key: mapping merged into it}) into
    a private copy. When the patch switches token security on for a profile without signing keys,
    minting is turned on with keys generated for this run only: never a real secret. With
    keys_given (start set secret_store) those keys sign instead, e.g. to match a candidate VCL."""
    if not isinstance(overrides, dict):
        raise ValueError('sr_overrides must map config store keys to mappings')
    with open(profile['sr_config']) as f:
        store = json.load(f)
    for key, patch in overrides.items():
        if patch is None:
            store.pop(key, None)
            continue
        if not isinstance(patch, dict):
            raise ValueError(f'sr_overrides {key}: expected a mapping')
        store[key] = json.dumps(merge(json.loads(store.get(key, '{}')), patch))
    path = work / 'sr-config.json'
    path.write_text(json.dumps(store, indent=2) + '\n')
    profile['sr_config'] = str(path)
    cfg = json.loads(store.get(f"cfg:{profile['service']}", '{}'))
    hosts = json.loads(store.get('cfg:cdnHosts', '{}'))
    secured = (cfg.get('tokensConfig', {}).get('mode') != 'disabled' or cfg.get('sidConfigs')
               or any(h.get('sid') for h in hosts.values()))
    if not secured or profile['token_mode'] != 'none':
        return 'Stream Router config patched by sr_overrides.'
    if keys_given:
        profile.update(token_mode='bff-kvs')
        return 'Stream Router config patched by sr_overrides: token security on, signed with secret_store.'
    from tiktok.ui import delivery
    refs, front, _ = delivery.signing_plan(cfg, hosts)
    keys = {ref: base64.b64encode(os.urandom(64)).decode() for ref in sorted(refs)}
    if front:
        keys['frontauth'] = keys[front]
    secrets = work / 'secrets.json'
    secrets.write_text(json.dumps(keys))
    os.chmod(secrets, 0o600)
    profile.update(token_mode='bff-kvs' if front else 'none', secret_store=str(secrets))
    return 'Stream Router config patched by sr_overrides: token security on, signing keys generated for this run.'


def field(value, path):
    """Dot paths only: no eval, wildcards, or implicit missing values."""
    for part in path.split('.'):
        try:
            value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, TypeError, ValueError):
            raise ValueError(f'No field: {path}') from None
    return value


def assert_trace(trace, args):
    for path, expected in args.get('equals', {}).items():
        if field(trace, path) != expected:
            raise AssertionError(f'{path}: equality assertion failed')
    for path, expected in args.get('contains', {}).items():
        if expected not in field(trace, path):
            raise AssertionError(f'{path}: containment assertion failed')
    for path, unexpected in args.get('not_contains', {}).items():
        if unexpected in field(trace, path):
            raise AssertionError(f'{path}: exclusion assertion failed')
    for edge, hops in args.get('absent_hops', {}).items():
        if any(step['hop'] in hops for step in trace['timelines'][edge]):
            raise AssertionError(f'{edge}: unexpected downstream hop')
    for edge, titles in args.get('absent_steps', {}).items():
        if any(step['title'] in titles for step in trace['timelines'][edge]):
            raise AssertionError(f'{edge}: unexpected executed step')


def select_step(trace, view):
    edge = view.get('edge', trace.get('chosen') or 'cloudfront')
    if edge not in ('fastly', 'cloudfront'):
        raise ValueError('inspect.edge must be fastly or cloudfront')
    matches = [(i, step) for i, step in enumerate(trace['timelines'][edge])
               if all(step.get(k) == view[k] for k in ('hop', 'part', 'title') if k in view)]
    occurrence = view.get('occurrence')
    if occurrence is None and len(matches) != 1:
        raise ValueError(f'inspect matched {len(matches)} steps; refine selector or set occurrence')
    occurrence = occurrence or 0
    if not isinstance(occurrence, int) or occurrence < 0 or occurrence >= len(matches):
        raise ValueError('inspect step does not exist')
    return edge, *matches[occurrence]


def public_trace(value, bodies=False):
    """Allowlist headers for exported traces; never export claims, bodies or source snippets.
    bodies: keep response bodies (tokens still masked), for a GIF frame that asked for them."""
    allowed_headers = {'host', 'content-type', 'cache-control', 'age', 'vary', 'x-cache',
                       'cloudfront-viewer-country', 'x-cdn-edge-host', 'location'}
    def clean(item, parent=''):
        if isinstance(item, list):
            return [clean(v, parent) for v in item]
        if isinstance(item, dict):
            if parent in ('claims', 'artifacts', 'sources', 'overrides'):
                return {}
            return {k: ('[redacted]' if (parent.endswith('headers') and k.lower() not in allowed_headers)
                        or k in ('code', 'snippet', 'source') or (k == 'body' and not bodies)
                        or re.search(r'secret|password|authorization|cookie|api.?key', k, re.I)
                        else clean(v, k)) for k, v in item.items()}
        if isinstance(item, str):
            item = re.sub(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '⟨token⟩', item)
            item = re.sub(r'((?:^|[?&])(?:srtoken|sid|jwt|cwt|token|signature|sig|key|auth|x-amz-[\w-]+)=)[^&\s]*',
                          r'\1[redacted]', item, flags=re.I)
            return item.replace(str(Path.home()), '~')
        return item
    return clean(value)


def fingerprint(path):
    path = Path(path)
    files = sorted(p for p in path.rglob('*') if p.is_file()) if path.is_dir() else [path]
    digest = hashlib.sha256()
    for file in files:
        digest.update((str(file.relative_to(path)) if path.is_dir() else file.name).encode())
        digest.update(file.read_bytes())
    return {'name': path.name, 'sha256': digest.hexdigest()}


class Session:
    def __init__(self, output, base):
        self.output, self.base = Path(output), Path(base)
        self.process = None
        self.number = 0
        self.url = None

    def resolve(self, value):
        return str((self.base / os.path.expanduser(value)).resolve())

    def start(self, config):
        self.stop()
        self.number += 1
        work = self.output / f'session-{self.number}'
        work.mkdir(mode=0o700)
        # Reserve distinct ports together; startup detects any race after release.
        sockets = [socket.socket() for _ in range(14)]
        try:
            for sock in sockets:
                sock.bind(('127.0.0.1', 0))
            ports = [sock.getsockname()[1] for sock in sockets]
        finally:
            for sock in sockets:
                sock.close()
        env = dict(os.environ)
        # Each restart is a complete configuration, never inherited from the previous session.
        for key in ('SR_CONFIG_STORE', 'SECRET_STORE', 'VCL_FILE', 'CF_SNAPSHOT',
                    'CF_MIDDLE_SNAPSHOT', 'CF_OVERLAY', 'CF_MIDDLE_OVERLAY', 'SR_WASM', 'PROXY_RECV_FILE'):
            env.pop(key, None)
        env['UI_WORK_DIR'] = str(work)
        names = ('UI_PORT', 'UI_SR_PORT', 'UI_FALCO_PORT', 'UI_FALCO_REAL_PORT',
                 'UI_FALCO_OVR_PORT', 'UI_CF_PORT', 'UI_CF_PROXY_PORT', 'UI_STUB_PORT', 'UI_MIDDLE_PORT',
                 'UI_FALCO_LEGACY_PORT', 'UI_FALCO_LEGACY_REAL_PORT', 'UI_FALCO_LEGACY_OVR_PORT', 'UI_CF_LEGACY_PORT',
                 'UI_CF_LEGACY_PROXY_PORT')
        env.update({k: str(v) for k, v in zip(names, ports)})
        config = dict(config)
        real = config.pop('real', False)             # True: a trace may ask for the real origins (tiktok incident)
        command = [sys.executable, str(HERE / 'ui/server.py'), '--port', str(ports[0])] + ([] if real else ['--no-real'])
        if 'profile' in config and 'delivery_profile' in config:
            raise ValueError('Use profile or delivery_profile, not both')
        if 'sr_overrides' in config and not ('profile' in config or 'delivery_profile' in config):
            raise ValueError('sr_overrides needs profile or delivery_profile')
        notes = []
        if 'profile' in config:
            from tiktok import autoconfig
            config = dict(config, delivery_profile=autoconfig.selected_profile(config['profile']))
        if 'delivery_profile' in config:
            # Merge local overrides into a private profile before server validation. Otherwise
            # server --delivery-profile would silently override VCL/config environment values.
            from tiktok.ui import delivery
            profile = delivery.load_profile(self.resolve(config['delivery_profile']))
            config = dict(config)
            keys_given = 'secret_store' in config
            for key in ('vcl', 'sr_config', 'secret_store', 'edge_snapshot', 'middle_snapshot'):
                if key in config:
                    profile[key] = self.resolve(config.pop(key))
            if 'sr_overrides' in config:
                notes.append(apply_sr_overrides(profile, config.pop('sr_overrides'), work, keys_given))
            merged = work / 'delivery-profile.json'
            merged.write_text(json.dumps(profile))
            config['delivery_profile'] = str(merged)
        flags = {'delivery_profile': '--delivery-profile', 'cf_function': '--cf-function',
                 'edge_overlay': '--edge-overlay', 'middle_overlay': '--middle-overlay'}
        variables = {'vcl': 'VCL_FILE', 'edge_snapshot': 'CF_SNAPSHOT', 'middle_snapshot': 'CF_MIDDLE_SNAPSHOT',
                     'sr_config': 'SR_CONFIG_STORE', 'secret_store': 'SECRET_STORE', 'wasm': 'SR_WASM',
                     'proxy_recv': 'PROXY_RECV_FILE'}
        inputs = {}
        # real: the simulated middle (and its Lambda@Edge) fetches the real origins, not the stub
        config = dict(config)
        origin = config.pop('middle_origin', 'stub')
        if origin not in ('stub', 'real'):
            raise ValueError(f'middle_origin must be stub or real, not {origin}')
        if origin == 'real':
            command += ['--middle-origin', 'real']
        for key, value in config.items():
            if key == 'profile':
                continue
            path = self.resolve(value)
            if not Path(path).exists():
                raise ValueError(f'Missing {key}: {path}')
            inputs[key] = fingerprint(path)
            if key in flags:
                command += [flags[key], path]
            else:
                env[variables[key]] = path
        self.url = f'http://127.0.0.1:{ports[0]}'
        with open(work / 'server.log', 'w') as log:
            self.process = subprocess.Popen(command, env=env, cwd=HERE, stdout=log,
                                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f'Tracer exited; inspect private {work.name}/server.log')
            try:
                meta = self.api('/api/meta')
                if meta.get('failed'):
                    raise RuntimeError(f'Tracer startup failed; inspect private {work.name}/server.log')
                if meta.get('ready'):
                    for key, artifact in meta.get('artifacts', {}).items():
                        if artifact.get('path'):
                            inputs[key] = fingerprint(artifact['path'])
                    return {'inputs': inputs, 'notes': notes + public_trace(meta.get('notes', []))}
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            time.sleep(.2)
        raise RuntimeError('Tracer startup timed out')

    def api(self, route, data=None):
        request = urllib.request.Request(self.url + route,
            data=json.dumps(data).encode() if data is not None else None,
            headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f'{route} returned HTTP {error.code}; see private server.log') from None

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None


class Recording:
    def __init__(self):
        from playwright.sync_api import sync_playwright
        self.runtime = sync_playwright().start()
        try:
            self.browser = self.runtime.chromium.launch()
        except Exception:
            self.runtime.stop()
            raise
        self.page = self.browser.new_page(viewport={'width': 1440, 'height': 960}, device_scale_factor=1)
        self.page.route('**/*', lambda route: route.continue_() if
                        urllib.parse.urlsplit(route.request.url).hostname == '127.0.0.1' else route.abort())
        self.frames, self.durations = [], []
        self.url = None

    def capture(self, url, trace, view, first=None):
        from PIL import Image
        if self.url != url:
            self.page.goto(url)
            self.page.wait_for_function('window.tracer && window.tracer.ready')
            self.page.add_style_tag(content='* { animation: none !important; transition: none !important; }')
            self.url = url
        self.page.evaluate('({trace, view, first}) => window.tracer.present(trace, view, first)',
                           {'trace': public_trace(trace, view.get('show_body') is True), 'view': public_trace(view),
                            'first': public_trace(first)})
        self.page.evaluate('() => document.fonts.ready')
        self.frames.append(Image.open(io.BytesIO(self.page.screenshot())).convert('RGB'))
        self.durations.append(round(view.get('duration', 3) * 1000))

    def save(self, path):
        if not self.frames:
            raise ValueError('GIF export needs at least one inspect step')
        self.frames[0].save(path, save_all=True, append_images=self.frames[1:],
                            duration=self.durations, loop=0, optimize=True, disposal=2)

    def close(self):
        self.browser.close()
        self.runtime.stop()


def execute(data, base, output, variables=None, gif=None):
    variables = dict(variables or {})
    variables.setdefault('root', str(ROOT))
    variables.setdefault('stream_router', os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')))
    variables.setdefault('scenario', str(Path(base).resolve()))
    for key, value in data.get('variables', {}).items():
        variables.setdefault(key, expand(value, variables))
    session = Session(output, base)
    recording = None
    report = {'version': 1, 'name': data['name'], 'passed': False, 'steps': [],
              'scenario_sha256': hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
              'replay_semantics': 'cold trace plus predicted cache reuse; delay is simulated, not wall time'}
    trace, request, first = None, None, None
    try:
        if gif:
            recording = Recording()
        for number, step in enumerate(data['steps'], 1):
            action, args = next(iter(step.items()))
            args = expand(args, variables)
            entry = {'number': number, 'action': action}
            report['steps'].append(entry)
            print(f'{number}/{len(data["steps"])} {action}', flush=True)
            if action in ('start', 'restart'):
                entry.update(session.start(args))
                trace, request, first = None, None, None
            elif action == 'request':
                if not session.process:
                    raise ValueError('request needs a started session')
                request = dict(args, origin='stub')
                if isinstance(request.get('query'), dict):
                    request['query'] = urllib.parse.urlencode(request['query'])
                trace = session.api('/api/trace', request)
                first = trace
                entry['trace'] = public_trace(trace)
            elif action == 'replay':
                if request is None:
                    raise ValueError('replay needs a request in this session')
                delay = args.get('delay', 1)
                if not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
                    raise ValueError('replay delay must be a finite nonnegative number')
                query = args.get('query', request.get('query', ''))
                query = urllib.parse.urlencode(query) if isinstance(query, dict) else query
                replay = dict(request, query2=query, delay=delay)
                if 'overrides' in args:
                    replay['overrides'] = args['overrides']
                trace = session.api('/api/replay', replay)
                entry['trace'] = public_trace(trace)
            else:
                if trace is None:
                    raise ValueError(f'{action} needs a request in this session')
                if action == 'assert':
                    assert_trace(trace, args)
                else:
                    edge, index, selected = select_step(trace, args)
                    duration = args.get('duration', 3)
                    if not isinstance(duration, (float, int)) or not math.isfinite(duration) or not 0.1 <= duration <= 30:
                        raise ValueError('inspect duration must be 0.1–30 seconds')
                    assert_trace(selected, {'equals': args.get('expect', {}), 'contains': args.get('contains', {}),
                                            'not_contains': args.get('not_contains', {})})
                    for name, path in args.get('capture', {}).items():
                        variables[name] = copy.deepcopy(field(selected, path))
                    entry.update(edge=edge, index=index, step=public_trace(selected))
                    if recording:
                        recording.capture(session.url, trace, dict(args, edge=edge), first)
            entry['passed'] = True
        if recording:
            recording.save(Path(output) / gif)
        report['passed'] = True
    except Exception as err:
        # Do not put arbitrary engine/browser diagnostics (possibly secret-bearing) in public reports.
        report['error'] = f'{type(err).__name__} at step {len(report["steps"])}'
        raise
    finally:
        try:
            session.stop()
            if recording:
                recording.close()
        finally:
            Path(output, 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def command(argv):
    parser = argparse.ArgumentParser(prog='tiktok scenario')
    parser.add_argument('action', choices=['run'])
    parser.add_argument('script', type=Path)
    parser.add_argument('--gif', nargs='?', const='scenario.gif', help='GIF filename within the output directory')
    parser.add_argument('--output', type=Path, help='new output directory (must not already exist)')
    parser.add_argument('--var', action='append', default=[], metavar='NAME=VALUE')
    opts = parser.parse_args(argv)
    output = None
    try:
        data = load_scenario(opts.script)
        variables = dict(value.split('=', 1) for value in opts.var)
        if opts.gif and (Path(opts.gif).name != opts.gif or not opts.gif.endswith('.gif')):
            raise ValueError('--gif must be a .gif filename, not a path')
        if opts.output:
            output = opts.output.resolve()
            output.mkdir(parents=True, mode=0o700, exist_ok=False)
        else:
            parent = HERE / '.local/scenarios'
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            output = Path(tempfile.mkdtemp(prefix='run-', dir=parent))
        execute(data, opts.script.resolve().parent, output, variables, opts.gif)
        print(f'PASS — {output / "report.json"}')
        if opts.gif:
            print(f'GIF — {output / opts.gif}')
        return 0
    except (Exception, KeyboardInterrupt) as err:
        print(f'Scenario failed ({type(err).__name__}): {err}', file=sys.stderr)
        if output:
            print(f'Private diagnostics: {output}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(command(sys.argv[1:]))
