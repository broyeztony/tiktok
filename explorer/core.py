"""The Explorer: one request (a URL) -> a verdict, its path on the topology, and the playback tree behind it.

run()      a URL on a profile (deployed, or with a branch's artifacts and what-if store values)
compare()  the same URL before and after a change
vector()   a matrix vector, replayed and judged by the Oracle
Used by the HTTP server (explorer/server.py) and by `tiktok explore` (explorer/cli.py).
"""
import base64
import collections
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from explorer import playback, setups, topology, whatif
from explorer.engines import Engines, config_of
from explorer.verdict import annotate, body_of, diff, edge_url, verdict

MAX_CHILD_TRACES = 24
REQUEST_KEYS = ('query', 'sid', 'route', 'viewer_ip', 'headers')
# The config aspects of a setup (matrix Axes); the request axes come from the URL and the request options.
ASPECTS = ('sr_revision', 'pools', 'sr_mode', 'edge_switch', 'geo', 'rotation')
VIEWER_ALIASES = ('127.0.2.2', '127.0.2.3')      # ui/proxylegacy.VIEWER_ALIASES
SR_MAIN = os.path.join(os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')), 'src', 'bin', 'main.wasm')


def _claims(jwt):
    try:
        payload = jwt.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


def fault_fields(faults):
    """{'sid': {'signature': 'tampered'}} of request faults: fields (sid_scope=sibling) or fault Axes (sid_fault=tampered,
    the values the What-If offers), as matrix/sid.py and matrix/srtoken.py read them."""
    from matrix import axes
    out = {}
    for name, value in (faults or {}).items():
        if name in axes.FAULTS:
            if value not in axes.FAULTS[name]:
                raise ValueError(f'fault {name}={value!r}: expected one of {list(axes.FAULTS[name])}')
            fields = axes.FAULTS[name][value]
        else:
            fields = {name: value}
        for field, v in fields.items():
            side, _, key = field.partition('_')
            if side not in ('srtoken', 'sid') or not key:
                raise ValueError(f'unknown fault {field}: use srtoken_<axis>=<value> or sid_<axis>=<value>')
            out.setdefault(side, {})[key] = v
    return out


def twin_setup(setup, bundle):
    """(setup, note) for a twin bundle: the VCL or function text of the What-If was edited on the base's own bundle (a
    rollback is a version of its Fastly service), so the twin runs its deployed one."""
    files = dict(setup.get('files') or {})
    dropped = [name for key, name in (('vcl', 'Fastly VCL'), ('cf_function', 'CloudFront function')) if files.pop(key, None)]
    if setup.get('fastly_version'):
        dropped.append(f'Fastly version {setup["fastly_version"]}')
    if not dropped:
        return setup, None
    out = {k: v for k, v in dict(setup, files=files).items() if k != 'fastly_version' and v}
    return out, (f'{bundle} runs its deployed edge code: the What-If {", ".join(dropped)} applies to the edges of '
                 f'{setup["base"]} only (the aspect pools=protected edits the protected edges)')


class Explorer:
    def __init__(self, root):
        self.root = os.path.abspath(root)
        self.work = os.path.join(self.root, '.local', 'explorer')
        self.engines = Engines(self.root, self.work)
        self.traces = collections.OrderedDict()
        self.topologies = {}
        self.lock = threading.Lock()
        self.matrix_lock = threading.Lock()
        self.matrix_session = None
        self.custom = setups.Store(os.path.join(self.work, 'custom'))
        self.bases = {}                     # (engine, base, aspects, bundle) -> matrix Base

    # ---------------------------------------------------------------- catalogue and topology
    def _catalog(self):
        home = os.path.dirname(os.path.realpath(os.path.join(self.root, '.local')))
        for base in (home, self.root):
            try:
                with open(os.path.join(base, 'delivery-catalog.json')) as f:
                    return json.load(f)['profiles']
            except (OSError, ValueError, KeyError):
                continue
        return {}

    def _registry(self):
        import sys
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        import autoconfig
        return autoconfig.registry().get('profiles', {})

    def _me(self):
        """The matrix engine: the bases, their aspects and the overrides they turn into."""
        import sys
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        from matrix import engine
        return engine

    def profiles(self):
        """The 20 base profiles, the saved custom profiles, and the choices the What-If offers."""
        me, registry = self._me(), self._registry()
        from matrix import axes
        catalog = self._catalog()
        bases = []
        for bid in me.BASES:
            info = dict(me.base_info(bid))
            info['name'] = (catalog.get(bid) or {}).get('name', bid)
            if info.get('configured'):
                try:
                    info['traits'] = self.topology(bid)['traits']
                except Exception as err:          # a broken bundle: listed, not fatal
                    info['error'] = str(err)
                stale = whatif.stale_halves(registry, bid, info.get('protected'))
                if stale:
                    info['stale'] = stale
            bases.append(info)
        values = dict(axes.AXES)
        return {'bases': bases, 'custom': self.custom.list(),
                'aspects': {a: values[a] for a in ASPECTS if a in values},
                'tokens': list(whatif.TOKEN_RECIPES), 'entries': values.get('entry', []),
                'sid_faults': {a: values[a] for a in values if a.startswith('sid_')},
                'viewer_aliases': list(VIEWER_ALIASES)}

    # ---------------------------------------------------------------- custom profiles and the base config
    def setup_of(self, spec):
        """(setup, label) of a request side: {custom: name} or an inline setup {base, aspects, overrides, …}."""
        spec = spec or {}
        if spec.get('custom'):
            item = self.custom.get(spec['custom'])
            return item['setup'], item['name']
        setup = setups.clean(spec)
        return setup, setup['base'] + (' + What-If' if len(setup) > 1 else '')

    def save_custom(self, body):
        setup = body.get('setup') or {}
        if isinstance(setup, dict) and setup.get('base') not in self._me().BASES:
            raise ValueError(f'unknown base {setup.get("base")}: one of {", ".join(self._me().BASES)}')
        return self.custom.save(body.get('name') or '', setup)

    def config(self, base, aspects=None):
        """The deployed config of a base (what the What-If editor starts from), secrets included."""
        me = self._me()
        bundle = me.bundle_for(base, aspects or {})
        path = self._registry().get(bundle)
        if not path:
            raise ValueError(f'{bundle} is not configured: run tiktok autoconfig --profile {base}')
        entry = self._catalog().get(base) or {}
        inventory = os.path.join(os.path.dirname(os.path.realpath(os.path.join(self.root, '.local'))), '.local', 'inventory')
        return dict(whatif.config_view(path, entry, inventory), bundle=bundle)

    def topology(self, pid):
        registry = self._registry()
        path = registry.get(pid)
        if not path:
            raise ValueError(f'profile {pid} is not configured: run tiktok autoconfig --profile {pid}')
        stamp = os.path.getmtime(path)
        cached = self.topologies.get(pid)
        if cached and cached[0] == stamp:
            return cached[1]
        topo = topology.load(pid, self.root)
        self.topologies[pid] = (stamp, topo)
        return topo

    def owners(self, host):
        """The catalogue profiles whose entry, request, edge or legacy hosts include host."""
        return [pid for pid, e in self._catalog().items()
                if host in set(e.get('entry_points', {})) | set(e.get('request_hosts', [])) |
                set((e.get('hosts') or {}).values()) | set((e.get('legacy_hosts') or {}).values())]

    def base_of(self, pid):
        """The base of a catalogue or derived bundle id: the deployment (tenant, type, env) it belongs to."""
        catalog, me = self._catalog(), self._me()
        e = catalog.get(pid) or catalog.get(pid.split('+')[0]) or {}
        family = (e.get('tenant'), e.get('service'), e.get('env'))
        return next((b for b in me.BASES if (lambda i: (i['tenant'], i['service'], i['env']))(me.base_info(b)) == family),
                    pid)

    def infer_profile(self, url, preferred=None):
        """The base whose entry or edge hosts (nominal, protected, legacy) include the URL's host."""
        host = urllib.parse.urlsplit(url).hostname
        if not host:
            return preferred
        bases = sorted({self.base_of(pid) for pid in self.owners(host)})
        if preferred in bases:
            return preferred
        if not bases:
            raise ValueError(f'no base profile serves {host}: tiktok autoconfig --list shows them')
        return bases[0]

    def check_host(self, url, profile):
        """Refuses a URL of another deployment: a prod URL on a staging profile answers for staging, not for prod."""
        host = urllib.parse.urlsplit(url).hostname
        owners = self.owners(host) if host else []
        catalog = self._catalog()
        family = lambda pid: (lambda e: (e.get('tenant'), e.get('env'), e.get('service')))(
            catalog.get(pid) or catalog.get(pid.split('+')[0]) or {})
        if owners and None not in family(profile) and family(profile) not in {family(o) for o in owners}:
            bases = sorted({self.base_of(o) for o in owners})
            raise ValueError(f'{host} belongs to the base {" or ".join(bases)}, not to {profile}: '
                             'choose that base, or a custom profile made from it')

    # ---------------------------------------------------------------- traces
    def _store(self, trace, v, profile, request, session=None):
        tid = uuid.uuid4().hex[:12]
        with self.lock:
            self.traces[tid] = {'trace': trace, 'verdict': v, 'profile': profile, 'request': request, 'session': session}
            while len(self.traces) > 300:
                self.traces.popitem(last=False)
        return tid

    def trace(self, tid):
        with self.lock:
            item = self.traces.get(tid)
        if not item:
            raise ValueError('unknown or expired trace id')
        return dict({k: v for k, v in item.items() if k != 'session'}, id=tid)

    @staticmethod
    def _call(session, route, body=None):
        """The engine's API; its {"error": …} message on a 4xx/5xx instead of a bare status."""
        req = urllib.request.Request(session.url + route, data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            try:
                message = json.load(err).get('error')
            except ValueError:
                message = None
            raise ValueError(message or f'the engine answered HTTP {err.code}') from None

    def _input(self, req, profile):
        """The Tracer input of a request, and the notes about what was adapted."""
        url, notes = (req.get('url') or '').strip(), []
        if not url:
            raise ValueError('give a manifest URL or path')
        inp = {k: req[k] for k in REQUEST_KEYS if req.get(k) not in (None, '', {})}
        for side, fields in fault_fields(req.get('faults')).items():
            inp.setdefault(side, {}).update(fields)
        if req.get('segments'):
            inp['_segments'] = [p for p in req['segments'] if p]
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        catalog = self._catalog()
        entry = catalog.get(profile) or catalog.get(profile.split('+')[0]) or {}
        entry_hosts = set(entry.get('entry_points', {})) | set(entry.get('request_hosts', []))
        path = parts.path
        first = path.split('/')[1:2]
        if first and playback.JWT.fullmatch(first[0]):
            claims = _claims(first[0])
            path = path[len(first[0]) + 1:]
            notes.append('the URL carried a SID (scope ' + str(claims.get('scope', '?')) +
                         '); the run starts at the Stream Router, which issues a fresh one')
        if host and host not in entry_hosts:
            # an edge URL (a player's request, an access log line): the Tracer starts at the Stream Router
            notes.append(f'{host} is not an entry point of {profile}: the run starts at its Stream Router, with the same path')
            inp['path'] = path
        else:                                   # the entry host stays: it tells the Tracer the route (sr, proxylegacy-sr)
            inp['path'] = urllib.parse.urlunsplit(parts._replace(path=path, query='')) if host else path
        # the query apart, so the srtoken recipe sees the URL's own token
        inp['query'] = '&'.join(q for q in (parts.query, inp.get('query', '')) if q)
        return inp, notes

    def warm(self, spec):
        """Starts the engines of a setup in the background (its bundle, and the protected twin the SR may pick), so the
        first run does not wait for them (about 3 s per engine)."""
        setup, _ = self.setup_of(spec)
        me = self._me()
        info = me.base_info(setup['base'])
        if not info.get('runnable'):
            return {'warming': []}
        aspects = setup.get('aspects') or {}
        bundles = [me.bundle_for(setup['base'], aspects)]
        if info.get('protected_configured') and bundles[0] == setup['base']:
            bundles.append(info['protected'])
        entry = self._catalog().get(setup['base']) or {}

        def start(bundle):
            try:
                own = setup if bundle == bundles[0] else twin_setup(setup, bundle)[0]
                artifacts, _, _ = whatif.variant_of(own, entry, self.work)
                session = self.engines.get(config_of(bundle, artifacts))
                self._base(session, setup['base'], aspects, bundle)
            except Exception:                   # a warm-up never fails a page: the run reports the error
                pass
        for bundle in bundles:
            threading.Thread(target=start, args=(bundle,), daemon=True).start()
        return {'warming': bundles}

    def _base(self, session, base_id, aspects, bundle):
        """The matrix Base of this engine (its stores, hosts, keys), read once per engine and aspects."""
        key = (session.url, base_id, json.dumps(aspects, sort_keys=True), bundle)
        with self.lock:
            hit = self.bases.get(key)
        if hit:
            return hit
        # the engine runs this bundle and the What-If files (VCL, function): selecting the profile would reload the deployed ones
        made = self._me().Base(base_id, aspects, tracer=session.url, bundle=bundle, select=False)
        with self.lock:
            self.bases[key] = made
            while len(self.bases) > 32:
                self.bases.pop(next(iter(self.bases)))
        return made

    def run(self, req, follow=True, twin=True):
        """{id, profile, setup, verdict, trace, playback, notes, substituted?} for one request on one setup."""
        me = self._me()
        setup, label = self.setup_of(req.get('setup') or ({'custom': req['custom']} if req.get('custom') else
                                                          {'base': req.get('profile') or self.infer_profile(req.get('url', ''))}))
        base_id = setup['base']
        notes = []
        try:
            self.check_host(req.get('url', ''), base_id)
        except ValueError:
            if len(setup) > 1 or req.get('custom') or (req.get('setup') or {}).get('custom'):
                raise                           # a What-If belongs to its base: never moved silently
            inferred = self.infer_profile(req.get('url', ''))
            notes.append(f'the URL belongs to {inferred}, not to {base_id}: the run uses {inferred}')
            setup, label, base_id = {'base': inferred}, inferred, inferred
        if req.get('lane') not in (None, '', 'fastly', 'cloudfront'):
            raise ValueError('lane must be fastly or cloudfront')
        info = me.base_info(base_id)
        if not info.get('runnable'):
            raise ValueError(f'{base_id}: {info.get("reason") or "not runnable"}')
        aspects = setup.get('aspects') or {}
        result = self._run_on(req, setup, label, me.bundle_for(base_id, aspects), follow, twin)
        result['notes'] = notes + result['notes']
        return result

    def _run_on(self, req, setup, label, bundle, follow, twin):
        me = self._me()
        base_id, aspects = setup['base'], setup.get('aspects') or {}
        entry = self._catalog().get(base_id) or {}
        topo = self.topology(bundle)
        inp, notes = self._input(req, base_id)
        texts, note = (setup, None) if bundle == me.bundle_for(base_id, aspects) else twin_setup(setup, bundle)
        artifacts, own, variant_notes = whatif.variant_of(texts, entry, self.work)
        notes += variant_notes + ([note] if note else [])
        started = time.time()
        session = self.engines.get(config_of(bundle, artifacts, req.get('origin') or 'stub'))
        base = self._base(session, base_id, aspects, bundle)
        c = dict(aspects, type=entry.get('service', 'live'), entry=req.get('entry') or 'sr', ip_family='ipv4')
        config = me.overrides_for(c, base)
        overrides = whatif.merge_overrides(whatif.merge_overrides(config.get('overrides') or {}, own),
                                           setup.get('overrides') or {})
        inp.update({k: v for k, v in config.items() if k != 'overrides'})
        if req.get('entry'):                       # else the URL's host decides, as the player's would
            inp.update(me.entry_request(c, base))
        # the srtoken: a recipe (asis, fresh, unknown_key…), or matrix faults given as srtoken_<axis>=<value>
        srtoken, query, note = whatif.token_input(inp.pop('srtoken', None) or req.get('token'), inp.get('query'))
        inp['srtoken'], inp['query'] = srtoken, query
        if note:
            notes.append(note)
        if srtoken == 'asis' and aspects.get('pools') in ('protected', 'twins_unused'):
            notes.append('pools=' + aspects['pools'] + ' runs the canary Stream Router config: tokensConfig strict on '
                         'the BFF ?srtoken, so a URL without one gets 498. Choose token "fresh"')
        if isinstance(srtoken, dict):
            inp['bff_go'] = base.bff_go             # minted by the bff-go deployed to this environment
        if overrides:
            inp['overrides'] = overrides
        if setup.get('origin_fault'):
            inp['origin_fault'] = setup['origin_fault']
        if req.get('viewer_ip'):
            inp['viewer_ip'] = req['viewer_ip']
        inp = {k: v for k, v in inp.items() if v not in (None, '', {})}
        trace = annotate(self._call(session, '/api/trace', _bare(inp)))
        v = verdict(trace, req.get('lane') or None, topo)
        note = whatif.unchecked_token_note(srtoken, trace)
        if note:
            notes.append(note)
        if inp.get('sid') and not (trace.get('sid') or {}).get('present'):
            notes.append(f'the SID fault changes nothing: the Stream Router issued no SID '
                         f'(it sent the request to {trace.get("chosen_host") or "no edge"})')
        if overrides.get('stream_router_wasm') and os.path.realpath(overrides['stream_router_wasm']) != os.path.realpath(SR_MAIN):
            # another binary runs: the staleness of the checkout's main.wasm says nothing about it
            v['fidelity'] = [f for f in v['fidelity'] if not f['text'].startswith('Stream Router sources changed')]
        wasm = (config.get('overrides') or {}).get('stream_router_wasm')
        if wasm and wasm == overrides.get('stream_router_wasm') and aspects.get('sr_revision', 'deployed') == 'deployed':
            _deployed_build(v, (base.stream_router or {}).get('commit') or wasm)
        tid = self._store(trace, v, bundle, inp, session=session)
        result = {'id': tid, 'profile': base_id, 'bundle': bundle, 'setup': setup, 'label': label, 'request': inp,
                  'verdict': v, 'trace': trace, 'notes': notes, 'ms': int((time.time() - started) * 1000)}
        if follow and v['status'] and v['status'] < 400:
            budget = [MAX_CHILD_TRACES]
            result['playback'] = self._follow(session, inp, trace, v, topo, bundle, budget, depth=0)
        if twin and not v['faithful']:
            node = next((n for n in topo['nodes'] if n['id'] == v['chosen_host']), {})
            other = node.get('twin')
            if other and node.get('twin_configured'):
                faithful = self._run_on(req, setup, label, other, follow, twin=False)
                faithful['substituted'] = {'bundle': bundle, 'id': tid, 'verdict': v}
                faithful['notes'] = faithful['notes'] + [f'The Stream Router sends this request to {v["chosen_host"]}: '
                                                         f'the run uses {other}, the bundle of {base_id} that holds its config']
                return faithful
            for f in v['fidelity']:
                if f['level'] == 'substituted':
                    f['text'] += (f' To run the real edge: tiktok autoconfig --profile {base_id}' if other
                                  else ' No catalogue profile holds its config.')
        stale = whatif.stale_halves(self._registry(), base_id, self._me().base_info(base_id).get('protected'))
        if stale:
            v['fidelity'].append({'level': 'warning', 'node': 'sr', 'text': stale})
        return result

    def _follow(self, session, inp, trace, v, topo, profile, budget, depth):
        lane = v['lane']
        body, parent = body_of(trace, lane), edge_url(trace, lane)
        if not parent:
            return []
        host = urllib.parse.urlsplit(parent).hostname
        location = location_of(trace, lane) if 300 <= (v['status'] or 0) < 400 else None
        if location:            # the player follows the redirect (Yospace: back to the edge, under the SID)
            kids = [{'url': urllib.parse.urljoin(parent, location), 'kind': 'redirect',
                     'label': 'redirect → ' + urllib.parse.urlsplit(location).path.rsplit('/', 1)[-1][:50]}]
        else:
            kids = playback.children(body, parent)
        if depth == 0:
            query = '&'.join(q for q in (urllib.parse.urlsplit(inp['path']).query, inp.get('query')) if q)
            kids = playback.explicit(inp.get('_segments'), parent) + kids + playback.probes(query, parent)
        out = []
        for kid in kids:
            seg, notes = playback.segment_input(kid['url'], host)
            item = dict(kid, notes=([kid['why']] if kid.get('why') else []) + notes)
            if seg is None or budget[0] <= 0:
                item['skipped'] = True
                if seg is not None:
                    item['notes'] = notes + ['not traced: the playback budget is spent']
                out.append(item)
                continue
            budget[0] -= 1
            try:
                t = annotate(self._call(session, '/api/trace', dict(_bare(inp), segment=seg)))
            except ValueError as err:
                out.append(dict(item, error=str(err)))
                continue
            cv = verdict(t, lane, topo)
            item.update(id=self._store(t, cv, profile, dict(inp, segment=seg), session=session), status=cv['status'],
                        kind_=cv['kind'], reason=cv['reason'], decided_by=cv['decided_by']['node'], path=cv['path'])
            child_body = body_of(t, lane)
            follow_kid = kid['kind'] in ('manifest', 'redirect') and cv['status'] and cv['status'] < 400
            if kid['kind'] == 'redirect' and location_of(t, lane) == location:
                item['notes'] = notes + ['the redirect answers the same redirect: not followed again']
            elif follow_kid and depth < (2 if kid['kind'] == 'redirect' else 1):
                if child_body and body and child_body.strip() == body.strip():
                    item['notes'] = notes + ['the stub origin answers every playlist with the parent manifest: '
                                             'use the real origin to follow its segments']
                else:
                    item['children'] = self._follow(session, inp, t, cv, topo, profile, budget, depth + 1)
            out.append(item)
        return out

    def compare(self, req):
        """The same request on two setups, A and B (base or custom profiles): both verdicts and what changes."""
        sides = []
        for side in ('a', 'b'):
            spec = req.get(side)
            if not spec:
                raise ValueError(f'compare needs two sides, a and b: {side} is missing')
            one = {k: v for k, v in req.items() if k not in ('a', 'b')}
            one['setup'] = spec
            sides.append(self.run(one))
        a, b = sides
        kids = lambda r: {c['url']: c for c in _flatten(r.get('playback') or [])}
        ka, kb = kids(a), kids(b)
        changed = [{'url': u, 'label': (kb.get(u) or ka.get(u))['label'],
                    'a': (ka.get(u) or {}).get('status'), 'b': (kb.get(u) or {}).get('status')}
                   for u in sorted(set(ka) | set(kb)) if (ka.get(u) or {}).get('status') != (kb.get(u) or {}).get('status')]
        return {'a': a, 'b': b, 'diff': dict(diff(a['verdict'], b['verdict']), children=changed)}

    def replay(self, req):
        """Viewer 2: the same request `delay` s after a run (its id), from its own address and query: what each cache
        layer serves it (the Tracer's second-viewer model: keys and TTLs, the cache itself is not simulated)."""
        with self.lock:
            item = self.traces.get(req.get('id') or '')
        if not item or not item.get('session'):
            raise ValueError('unknown or expired run id: run the request first')
        delay = float(req.get('delay', 1))
        inp = dict(item['request'], delay=delay)
        if req.get('query2') is not None:
            inp['query2'] = req['query2']
        ip = req.get('viewer2_ip')
        if ip:
            if ip not in VIEWER_ALIASES:
                raise ValueError(f'viewer 2 comes from one of {", ".join(VIEWER_ALIASES)}')
            inp['viewer2_ip'] = ip
        session = item['session']
        trace = annotate(self._call(session, '/api/replay', _bare(inp)))
        topo = self.topology(item['profile'])
        v = verdict(trace, item['verdict']['lane'], topo)
        tid = self._store(trace, v, item['profile'], inp, session=session)
        return {'id': tid, 'first': req['id'], 'verdict': v, 'trace': trace, 'replay': trace.get('replay')}

    def stores(self, profile, variant=None):
        return self._call(self.engines.get(config_of(profile, variant)), '/api/stores')

    def vector(self, vector):
        """A matrix vector replayed as `tiktok matrix replay` does, on a private engine, judged by the Oracle."""
        import sys
        if self.root not in sys.path:
            sys.path.insert(0, self.root)
        import scenario
        from matrix import engine as me
        from ui import matrix_api
        with self.matrix_lock:
            c = me.combination(vector)
            why = me.aspect_na(c['base'], me.aspects_of(c))
            if why:
                raise ValueError(f'n.a.: {why}')
            profile = c['base']
            if not self.matrix_session or not self.matrix_session.process or self.matrix_session.process.poll() is not None:
                import tempfile
                os.makedirs(self.work, mode=0o700, exist_ok=True)
                self.matrix_session = scenario.Session(tempfile.mkdtemp(prefix='matrix-', dir=self.work), self.root)
                self.matrix_session.start({'profile': profile})
            previous = me.TRACER
            me.TRACER = self.matrix_session.url
            try:
                out = matrix_api.trace(vector)
                selected = self._call(self.matrix_session, '/api/profiles').get('selected')
            finally:
                me.TRACER = previous
        shown = selected if selected in self._registry() else out['profile_id']
        topo = self.topology(shown)
        oracle = out['verdicts'][0] if out.get('verdicts') else {}
        v = verdict(annotate(out['trace']), oracle.get('edge'), topo)
        tid = self._store(out['trace'], v, shown, {'vector': vector})
        return {'id': tid, 'profile': shown, 'request': {'vector': vector, 'path': out['trace']['input'].get('path')},
                'verdict': v, 'oracle': oracle, 'trace': out['trace'], 'notes': [], 'combination': c}

    def stop(self):
        self.engines.stop_all()
        if self.matrix_session:
            self.matrix_session.stop()


def _deployed_build(v, commit):
    """The SR runs the build of the commit Fastly runs: deployed, not a What-If (verdict lists every wasm override)."""
    for f in list(v['fidelity']):
        if f['text'].startswith('Stream Router sources changed since main.wasm'):   # the Tracer's own build: not run
            v['fidelity'].remove(f)
        elif f['level'] == 'what-if':
            items = [i for i in f['text'].split(': ', 1)[1].split(', ') if not i.startswith('SR binary ')]
            if items:
                f['text'] = 'values that are not deployed: ' + ', '.join(items)
            else:
                v['fidelity'].remove(f)
    v['fidelity'].append({'level': 'info', 'node': 'sr', 'text': f'the Stream Router runs the deployed commit {commit[:12]}'})


def _bare(inp):
    """The Tracer input without the Explorer's own keys."""
    return {k: v for k, v in inp.items() if not k.startswith('_')}


def location_of(trace, lane):
    """The Location header the player receives on this lane, if any."""
    loc = None
    for st in trace['timelines'][lane]:
        headers = (st.get('env') or {}).get('resp_headers') or {}
        loc = headers.get('location') or headers.get('Location') or loc
    return loc


def _flatten(items):
    for item in items:
        yield item
        yield from _flatten(item.get('children') or [])
