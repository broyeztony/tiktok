"""tiktok explore: one URL -> the status the player gets, the node that decided it, why, and its playback tree.

    tiktok explore URL [--profile BASE | --custom NAME] [--expect 403] [--lane fastly|cloudfront] [--origin real]
                       [--token asis|fresh|unknown_key|tampered|expired|other_ip|other_path|absent]
                       [--entry sr|legacy-sr|proxylegacy-sr|dns_failover] [--segment PATH]... [--no-follow]
                       What-If: [--aspect pools=protected]... [--edge on|off] [--sr-mode strict|optional|disabled]
                       [--overrides JSON] [--vcl F] [--cf-function F] [--wasm F] [--sr-worktree DIR]
                       [--cdn-worktree DIR] [--fastly-version N] [--origin-fault 503[:DELAY_MS]]
                       [--fault sid_scope=sibling]... [--compare [--with BASE|custom:NAME]] [--save NAME]
    tiktok explore --vector V          a matrix vector, judged by the Oracle
    tiktok explore --start | --stop | --status

A run uses one base profile (the 20 deployments: tenant x live/vod x staging/prod) and its What-If; --custom loads
a saved one, --save saves this one. --token: the URL as given (default), or a token tiktok mints now. --compare runs
the same request on A (--with, default: the base without What-If) and B (this setup).
With a running Explorer (--start, http://127.0.0.1:7690) the command asks it (warm engines); otherwise it runs
in this process. --expect makes it a check: exit 0 when the status matches, 1 when not.
"""
import base64
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, '.local', 'explorer', 'server.json')
FLAGS = {'--profile': 'profile', '--custom': 'custom', '--lane': 'lane', '--origin': 'origin', '--expect': 'expect',
         '--edge': 'edge', '--sr-mode': 'sr_mode', '--overrides': 'overrides', '--vector': 'vector', '--port': 'port',
         '--token': 'token', '--entry': 'entry', '--with': 'with', '--save': 'save', '--fastly-version': 'fastly_version',
         '--origin-fault': 'origin_fault', '--vcl': 'vcl', '--cf-function': 'cf_function', '--wasm': 'wasm',
         '--sr-worktree': 'sr_worktree', '--cdn-worktree': 'cdn_worktree'}
REPEATED = ('--segment', '--fault', '--aspect')
GREEN, RED, YELLOW, DIM, BOLD, RESET = '\033[32m', '\033[31m', '\033[33m', '\033[2m', '\033[1m', '\033[0m'


def parse(args):
    opts, segments, rest = {}, [], []
    it = iter(args)
    for a in it:
        key, _, inline = a.partition('=')
        if key in FLAGS or key in REPEATED:
            value = inline or next(it, None)
            if value is None:
                raise ValueError(f'{key} needs a value')
            if key == '--segment':
                segments.append(value)
            elif key in ('--fault', '--aspect'):
                name, _, val = value.partition('=')
                if not val:
                    raise ValueError(f'{key} needs name=value')
                opts.setdefault(key[2:] + 's', {})[name] = val
            else:
                opts[FLAGS[key]] = value
        elif a in ('--start', '--stop', '--status', '--compare', '--no-follow'):
            opts[a[2:].replace('-', '_')] = True
        elif a.startswith('--'):
            raise ValueError(f'unknown option {a}')
        else:
            rest.append(a)
    if rest:
        opts['url'] = rest[0]
    return opts, segments


def setup_of(opts):
    """The setup (base + What-If) the options describe, or {'custom': name}; None: the profile from the URL."""
    if opts.get('custom'):
        return {'custom': opts['custom']}
    setup = {'base': opts['profile']} if opts.get('profile') else {}
    aspects = dict(opts.get('aspects') or {})
    if opts.get('edge') in ('on', 'off'):
        aspects['edge_switch'] = opts['edge']
    if opts.get('sr_mode'):
        aspects['sr_mode'] = opts['sr_mode']
    overrides = json.loads(opts['overrides']) if opts.get('overrides') else {}
    if opts.get('wasm'):
        overrides['stream_router_wasm'] = os.path.abspath(opts['wasm'])
    files = {}
    for key in ('vcl', 'cf_function'):
        if opts.get(key):
            with open(opts[key]) as f:
                files[key] = f.read()
    git = {k: os.path.abspath(opts[o]) for k, o in (('stream_router', 'sr_worktree'), ('cdn_video', 'cdn_worktree'))
           if opts.get(o)}
    fault = None
    if opts.get('origin_fault'):
        status, _, delay = opts['origin_fault'].partition(':')
        fault = {'status': int(status), 'delay_ms': int(delay or 0)}
    for key, value in (('aspects', aspects), ('overrides', overrides), ('files', files), ('git', git),
                       ('origin_fault', fault), ('fastly_version', int(opts['fastly_version']) if opts.get('fastly_version') else None)):
        if value:
            setup[key] = value
    return setup or None


def server_url():
    try:
        with open(STATE) as f:
            state = json.load(f)
        with socket.create_connection(('127.0.0.1', state['port']), timeout=0.5):
            return state['url']
    except (OSError, ValueError, KeyError):
        return None


def ask(url, route, body):
    req = urllib.request.Request(url + route, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as err:
        try:
            raise ValueError(json.load(err).get('error')) from None
        except (ValueError, AttributeError) as inner:
            raise ValueError(str(inner) or f'HTTP {err.code}') from None


def start(port):
    if server_url():                              # a restart: a running one serves the code it started with
        stop()
    log = os.path.join(ROOT, '.local', 'explorer', 'server.log')
    os.makedirs(os.path.dirname(log), mode=0o700, exist_ok=True)
    with open(log, 'w') as f:
        subprocess.Popen([sys.executable, os.path.join(ROOT, 'explorer', 'server.py'), '--port', str(port)],
                         stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=ROOT)
    for _ in range(50):
        time.sleep(0.2)
        if server_url():
            return {'running': True, 'url': server_url()}
    raise RuntimeError(f'the Explorer did not start: see {log}')


def stop():
    try:
        with open(STATE) as f:
            pid = json.load(f)['pid']
        os.kill(pid, 15)
        for _ in range(120):                      # its engines stop first: wait, so a --start right after binds
            time.sleep(0.5)
            os.kill(pid, 0)
        return {'stopped': None, 'still_running': pid}
    except ProcessLookupError:
        return {'stopped': pid}
    except (OSError, ValueError, KeyError):
        return {'stopped': None}


def compact(r):
    """The answer without the raw trace: what a reader or an agent needs."""
    v = r['verdict']
    tree = lambda items: [{'label': c['label'], 'kind': c['kind'], 'status': c.get('status'), 'url': c['url'],
                           **({'reason': c['reason']} if (c.get('status') or 0) >= 400 else {}),
                           **({'notes': c['notes']} if c.get('notes') else {}),
                           **({'children': tree(c['children'])} if c.get('children') else {})} for c in items or []]
    out = {'status': v['status'], 'kind': v['kind'], 'reason': v['reason'], 'decided_by': v['decided_by'],
           'lane': v['lane'], 'chosen_host': v['chosen_host'], 'path': v['path'], 'evidence': v['evidence'],
           'fidelity': v['fidelity'], 'faithful': v['faithful'], 'profile': r['profile'], 'notes': r.get('notes', []),
           'ms': r.get('ms'), 'trace_id': r.get('id'), 'label': r.get('label'), 'bundle': r.get('bundle')}
    if 'playback' in r:
        out['playback'] = tree(r['playback'])
    if r.get('substituted'):
        out['substituted'] = {'bundle': r['substituted']['bundle'], 'status': r['substituted']['verdict']['status']}
    if r.get('oracle'):
        out['oracle'] = r['oracle']
    return out


def say_result(c, title=None):
    code = c['status']
    color = GREEN if code and code < 300 else YELLOW if code and code < 400 else RED
    print(f'{title + "  " if title else ""}{color}{BOLD}{code}{RESET}  {c["reason"]}', file=sys.stderr)
    print(f'{DIM}decided by{RESET} {c["decided_by"]["node"]} · {c["decided_by"]["title"]}  '
          f'{DIM}({c["lane"]} lane, {c["profile"]}){RESET}', file=sys.stderr)
    for f in c['fidelity']:
        mark = RED if f['level'] == 'substituted' else YELLOW if f['level'] == 'warning' else DIM
        print(f'  {mark}{f["level"]}{RESET}: {f["text"]}', file=sys.stderr)
    for k, v in c['evidence']:
        print(f'  {DIM}{k}{RESET} {v}', file=sys.stderr)

    def walk(items, depth=1):
        for i in items:
            s = i.get('status')
            col = GREEN if s and s < 300 else YELLOW if s and s < 400 else RED if s else DIM
            print(f'{"  " * depth}{col}{s or "—"}{RESET} {i["label"]} {DIM}{i["kind"]}{RESET}'
                  + (f'  {i["reason"]}' if i.get('reason') else ''), file=sys.stderr)
            walk(i.get('children') or [], depth + 1)
    if c.get('playback') is not None:
        print(f'{DIM}playback{RESET}', file=sys.stderr)
        walk(c['playback'])


def main(args, json_mode=False, emit=None):
    try:
        opts, segments = parse(args)
    except ValueError as err:
        print(f'{RED}{err}{RESET}\n{__doc__}', file=sys.stderr)
        return 2
    port = int(opts.get('port', 7690))
    if opts.get('stop'):
        result = stop()
    elif opts.get('start'):
        result = start(port)
        print(f'Explorer on {result["url"]}', file=sys.stderr)
    elif opts.get('status'):
        url = server_url()
        result = {'running': bool(url), 'url': url}
        if url:
            with urllib.request.urlopen(url + '/api/engines', timeout=5) as resp:
                result['engines'] = json.load(resp)
    elif not opts.get('url') and not opts.get('vector'):
        print(__doc__, file=sys.stderr)
        return 2
    else:
        try:
            result = query(opts, segments)
        except (ValueError, RuntimeError) as err:
            if emit and json_mode:
                return emit({'error': str(err)}, ok=False)
            print(f'{RED}{err}{RESET}', file=sys.stderr)
            return 1
        if not json_mode:
            if 'a' in result:
                say_result(result['a'], 'A')
                say_result(result['b'], 'B')
                for ch in result['diff'].get('children', []):
                    print(f'  {YELLOW}changed{RESET} {ch["label"]}: {ch["a"]} → {ch["b"]}', file=sys.stderr)
            else:
                say_result(result)
            if 'proven' in result:
                print(f'{GREEN if result["proven"] else RED}{"proven" if result["proven"] else "refuted"}{RESET}: '
                      f'expected {opts["expect"]}, got {result["status"]}', file=sys.stderr)
            if result.get('open'):
                print(f'{DIM}open {result["open"]}{RESET}', file=sys.stderr)
    if json_mode:
        ok = result.get('proven', True) if isinstance(result, dict) else True
        if emit:
            return emit(result, ok=ok)
        print(json.dumps({'ok': ok, 'result': result}, indent=1, default=str))
    return 0 if not isinstance(result, dict) or result.get('proven', True) else 1


def query(opts, segments):
    url = server_url()
    if opts.get('vector'):
        body, route = {'vector': opts['vector']}, '/api/vector'
    else:
        setup = setup_of(opts)
        body = {'url': opts['url'], 'lane': opts.get('lane'), 'origin': opts.get('origin', 'stub'), 'segments': segments,
                'follow': not opts.get('no_follow'), 'faults': opts.get('faults'), 'token': opts.get('token'),
                'entry': opts.get('entry')}
        if opts.get('save'):
            if not setup or 'custom' in setup or 'base' not in setup:
                raise ValueError('--save needs --profile BASE and its What-If')
            saved = (ask(url, '/api/custom', {'name': opts['save'], 'setup': setup}) if url else _local().save_custom(
                {'name': opts['save'], 'setup': setup}))
            print(f'{DIM}saved custom profile {saved["name"]}{RESET}', file=sys.stderr)
        if opts.get('compare'):
            route = '/api/compare'
            other = opts.get('with')
            a = ({'custom': other[len('custom:'):]} if other and other.startswith('custom:') else
                 {'base': other} if other else {'base': (setup or {}).get('base') or opts.get('profile')})
            if not a.get('base') and not a.get('custom'):
                raise ValueError('--compare needs --profile, or --with')
            body.update(a=a, b=setup or a)
        else:
            route = '/api/run'
            body['setup'] = setup
    if url:
        raw = ask(url, route, body)
    else:
        x = _local()
        try:
            raw = (x.vector(body['vector']) if route == '/api/vector' else x.compare(body) if route == '/api/compare'
                   else x.run(body, follow=body['follow']))
        finally:
            x.stop()
    if route == '/api/compare':
        result = {'a': compact(raw['a']), 'b': compact(raw['b']), 'diff': raw['diff']}
        status = result['b']['status']
    else:
        result = compact(raw)
        status = result['status']
    if opts.get('expect'):
        result['expect'] = int(opts['expect'])
        result['proven'] = status == int(opts['expect'])
        if 'a' in result:
            result['status'] = status
    link = {'vector': opts['vector']} if opts.get('vector') else {
        'url': opts['url'], 'req': base64.urlsafe_b64encode(json.dumps(dict(body, route=route)).encode()).decode()}
    result['open'] = (url or 'http://127.0.0.1:7690') + '/?' + urllib.parse.urlencode(link)
    return result


def _local():
    sys.path.insert(0, ROOT)
    from explorer.core import Explorer
    return Explorer(ROOT)

if __name__ == '__main__':
    sys.exit(main([a for a in sys.argv[1:] if a != '--json'], '--json' in sys.argv))
