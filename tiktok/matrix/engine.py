"""Engine of `tiktok matrix`: a Combination -> one Tracer request -> the Oracle's Verdict on each edge.

A Combination runs on one base (a tenant x env x type of the catalogue: its deployed Stream Router, edges and
middle, fetched by `tiktok autoconfig`) with its config aspects (sr_revision, pools: the bundle the
Tracer runs; sr_mode, edge_switch, geo, rotation: store overrides of one trace), and that base's material. One
trace runs both edges, so it yields the Verdicts of the two Combinations that differ only on the `edge` Axis.
"""
import base64
import json
import os
import subprocess
import time
import urllib.request

from . import axes, bffgo, oracle, revisions

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
TRACER = os.environ.get('TRACER_URL', 'http://127.0.0.1:7691')
CATALOG = os.path.join(HERE, 'delivery-catalog.json')   # the profiles, each with its material {kind: path}
PROFILE = 'm6web-staging-live'
BASES = list(axes.BASES)
# None: every Value; a set: only those (an Axis missing here traces its first Value only)
SUPPORTED = {**{n: None for n in axes.NAMES},
             'entry': {'sr', 'legacy-sr', 'proxylegacy-sr', 'dns_failover'}, 'edge': {'fastly', 'cloudfront'}}
DEFAULT_ASPECTS = {n: dict(axes.AXES)[n][0] for n in ('sr_revision', 'pools')}
NO_EDGE = 'SR deployed, no edge deployed (inventory: no Fastly/CloudFront edge)'
# The phases of a SID key rotation (cdn-video 65_sync): rotate mints a new v1 (synced:false, activateAt later) and
# demotes v1 to v2; the sync writes the edges' stores, then the Stream Router's ("<slot>__meta" beside each key);
# verify flips synced:true once every edge holds it. Per phase: the Stream Router's (v1, v2) as (key, version, synced,
# active), and the edges' (v1, v2). Stream Router itself picks the key (selectSigningKeyRef): the interlock under test.
ROTATION = {
    'sr_first': ((('new', 2, False, False), ('current', 1, True, True)), ('current', 'previous')),
    'edges_first': ((('current', 1, True, True), ('previous', 0, True, True)), ('new', 'current')),  # = a SID signed before
    'synced_waiting': ((('new', 2, True, False), ('current', 1, True, True)), ('new', 'current')),
    'active': ((('new', 2, True, True), ('current', 1, True, True)), ('new', 'current')),
    # a second rotation before activateAt (rotate.ts checks synced, not activateAt), the SR store written before the
    # edges: no key is eligible, selectSigningKeyRef falls back to keyRefs[0]
    'none_eligible': ((('next', 3, False, False), ('new', 2, True, False)), ('new', 'current')),
}
SLOTS = ('sid_key_bedrock_v1', 'sid_key_bedrock_v2')   # the rotation's slot names (cdn-video lambda-sid-secret-rotate config.ts)
LATER = 4102444800                           # activateAt not reached (2100-01-01): fixed, so SR restarts once per phase
# The viewer is in FR (the Tracer's geolocation fixture): the geo Axis moves the edges' lists around it.
GEO = {'off': {'geo_filter_enabled': 'false'},
       'allowed': {'geo_filter_enabled': 'true', 'whitelist_countries': 'FR', 'redirection_enabled': 'false'},
       'blocked_403': {'geo_filter_enabled': 'true', 'whitelist_countries': 'ZZ', 'redirection_enabled': 'false'},
       'blocked_redirect': {'geo_filter_enabled': 'true', 'whitelist_countries': 'ZZ', 'redirection_enabled': 'true',
                            'redirect_url': 'https://geo-blocked.example/'}}
GEO_CLEARED = {'blacklist_countries': '', 'blacklist_asn': '', 'whitelist_asn': ''}   # only the country decides
CONTEXT = ['entry', 'manifest', 'ip_family']
# The viewer's address: behind proxylegacy-sr falco plays it (client.ip), distinct from the proxy's 127.0.0.1;
# a direct entry is the local peer 127.0.0.1 (another address needs a sudo loopback alias: not supported).
VIEWER_IP = {'ipv4': '192.0.2.10', 'ipv6': '2001:db8::10'}
# Axes that restart an engine when they change (viceroy, falco-ovr): Combinations are run grouped by them.
SESSION = ['base', 'sr_revision', 'pools', 'sr_mode', 'edge_switch', 'geo', 'rotation']
EDGES = ('fastly', 'cloudfront')
ROUTES = {'sr': 'direct', 'legacy-sr': 'direct', 'proxylegacy-sr': 'proxylegacy', 'dns_failover': 'dns_failover'}
# Facts the engine never varies. Intent: every material is content (a manifest or media of the tenant), so it must be
# protected; read from the edges it would mirror their bugs (rtlhu VoD Fastly protects /rtlhu/, content is /rtl.hu/).
# shortcut: a pool host always resolves, until a Base routes to an unresolvable one
FIXED_FACTS = {'protected': True, 'sr_route': True}
FACT_ENTRY = {'sr': 'sr', 'legacy-sr': 'legacy', 'proxylegacy-sr': 'proxylegacy', 'dns_failover': 'dns_failover'}


def use_tracer(real=False):
    """Point TRACER at an engine: the Tracer of `tiktok trace --start` when one answers, else a private engine
    started for this process (about 6 s) and stopped at its exit."""
    global TRACER
    try:
        _call('GET', '/api/meta')
        return TRACER
    except OSError:
        pass
    import atexit
    import shutil
    import tempfile
    from tiktok import autoconfig
    from tiktok import scenario
    work = os.path.join(HERE, '.local', 'engines')
    os.makedirs(work, mode=0o700, exist_ok=True)
    directory = tempfile.mkdtemp(prefix='cli-', dir=work)
    session = scenario.Session(directory, HERE)
    selected = autoconfig.registry()['selected']
    atexit.register(lambda: (session.stop(), shutil.rmtree(directory, ignore_errors=True)))
    session.start(dict({'profile': selected} if selected else {}, real=real))
    TRACER = session.url
    return TRACER


def _call(method, route, body=None, tracer=None):
    req = urllib.request.Request((tracer or TRACER) + route, method=method,
                                 data=json.dumps(body).encode() if body else None)
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.load(resp)


def _values(name):
    return sorted(SUPPORTED[name]) if SUPPORTED[name] else dict(axes.AXES)[name]


def profiles():
    with open(CATALOG) as f:
        return json.load(f)['profiles']


def profile_for(tenant, service, env='staging', tier=None):
    """The catalogue profile of a (tenant, type) in an environment, or None (rtlhu live has no staging edge)."""
    return next((k for k, e in profiles().items()
                 if (e['tenant'], e['service'], e.get('env', 'staging'), e.get('tier')) == (tenant, service, env, tier)), None)


def _registry():
    from tiktok import autoconfig
    return autoconfig.registry().get('profiles', {})


def base_info(base_id):
    """{id, tenant, service, env, catalog, configured, protected (its -protected twin or None), protected_configured,
    runnable, reason}: what the harness can run of one base."""
    if base_id not in axes.BASES:
        raise ValueError(f'unknown base {base_id}: one of {", ".join(BASES)}')
    tenant, env, service = axes.BASES[base_id]
    catalogue, registry = profiles(), _registry()
    twin = profile_for(tenant, service, env, 'protected')
    reason = (None if base_id in catalogue and base_id in registry else
              f'not configured: tiktok autoconfig --profile {base_id}' if base_id in catalogue else NO_EDGE)
    return {'id': base_id, 'tenant': tenant, 'service': service, 'env': env, 'catalog': base_id in catalogue,
            'configured': base_id in registry, 'protected': twin, 'protected_configured': twin in registry,
            'runnable': reason is None, 'reason': reason}


def aspect_na(base_id, aspects):
    """Why these session aspects do not apply to this base (None: they apply)."""
    a = dict(DEFAULT_ASPECTS, **(aspects or {}))
    info = base_info(base_id)
    if not info['runnable']:
        return info['reason']
    if a['pools'] != 'deployed' and not info['protected']:
        return f'pools={a["pools"]}: {base_id} has no protected-edge pair'
    if a['pools'] == 'protected' and not info['protected_configured']:
        return f'pools=protected: tiktok autoconfig --profile {info["protected"]}'
    return None


def _bundle(base_id, a):
    """The registered bundle to run for this base and these aspects."""
    why = aspect_na(base_id, a)
    if why:
        raise ValueError(why)
    if a['pools'] == 'protected':
        return canary(base_info(base_id)['protected'], moved=True)
    if a['pools'] == 'twins_unused':
        return canary(base_id, moved=False)
    return base_id


def bundle_for(base_id, aspects=None):
    """The registered bundle the Tracer must run for this base and these aspects (builds a derived one if needed)."""
    return _bundle(base_id, dict(DEFAULT_ASPECTS, **(aspects or {})))


def plan(base_ids=None):
    """[(base, session aspects)] of the default full run: every runnable base with material, deployed; the canary
    sides where a protected twin is configured; staging on stream-router main.
    VoD only when named (--base=): VoD players fetch the CDN directly (th2-edge-02.cdn.bedrock.tech), not the SR."""
    catalogue, out = profiles(), []
    for b in base_ids or [b for b in BASES if axes.BASES[b][2] != 'vod']:
        info = base_info(b)
        if not info['runnable'] or not catalogue[b].get('material'):
            continue
        out.append((b, {}))
        if info['protected_configured']:
            out += [(b, {'pools': 'protected'}), (b, {'pools': 'twins_unused'})]
        if info['env'] == 'staging':
            out.append((b, {'sr_revision': 'main'}))
    return out


def combinations(base_id=PROFILE, aspects=None, rule=None):
    """The Combinations of a base, from the rule rows (ruletable.cases): a witness per row and its one-Axis
    neighbours, each with its `case` id ("R-ED-4#1~geo=blocked_403"). The manifests take the cases in turn; IPv6 is
    a neighbour behind proxylegacy-sr; the rotation phases are neighbours of the all-valid case. rule: one rule's."""
    from . import ruletable                         # it reads this module's Facts
    tenant, env, service = axes.BASES[base_id]
    kinds = sorted(profiles()[base_id].get('material', {}))
    session = dict(DEFAULT_ASPECTS, **(aspects or {}))
    base = dict(base=base_id, **session, tenant=tenant, env=env, type=service, ip_family='ipv4',
                rotation=_values('rotation')[0])
    combos = []
    for i, (case, a) in enumerate(ruletable.cases()):
        if rule and not case.startswith(rule + '#'):
            continue
        c = dict(base, **a, case=case, manifest=kinds[i % len(kinds)])
        combos.append(c)
        if a['entry'] == 'proxylegacy-sr':
            combos.append(dict(c, ip_family='ipv6', case=case + '~ip_family=ipv6'))
        if case == 'R-SR-4#0':                      # every token valid: a SID as issued must pass in every phase
            combos += [dict(c, rotation=r, case=f'{case}~rotation={r}') for r in _values('rotation')[1:]]
    return sorted(combos, key=lambda c: tuple(c.get(n, '') for n in SESSION))


def unsupported(c):
    """The Axes of this Combination the slice cannot set yet (a Value other than index 0)."""
    defaults = {name: values[0] for name, values in axes.AXES}
    return [n for n, v in c.items() if n in defaults and v != defaults[n]
            and not (n in SUPPORTED and (SUPPORTED[n] is None or v in SUPPORTED[n]))]


def test_key():
    """32 random bytes without NUL, as the rotation lambda mints them (cdn-video lambda-sid-secret-rotate/keygen.ts):
    Fastly's digest.base64_decode returns a STRING cut at the first NUL."""
    while True:
        key = os.urandom(32)
        if 0 not in key:
            return base64.b64encode(key).decode()


class Base:
    """The deployed config of a Base on one profile that the Oracle needs, read once (the Tracer runs that profile)."""
    unrouted = frozenset()                   # edges the Stream Router never redirects to
    mints = True                             # a bff-jwt ?srtoken= source: the BFF mints for it
    cf_function = True                       # the CloudFront edge runs a function (token validation, geo)
    retiring = False                         # its edges are the prod nominal ones, destroyed after the canary
    proxy_token = None                       # a PR's proxy test token; deployed: the bundle's secret store holds it
    generated = frozenset()                  # SID keyRefs no edge holds: the harness generated their value
    pools = 'deployed'                       # the pools aspect (protected: every pool on the protected twins)
    tracer = None                            # the Tracer URL (None: TRACER)
    base_id = bundle_id = None               # the base, and the bundle the Tracer runs for it

    def __init__(self, base_id=PROFILE, aspects=None, tracer=None, plans=None, bundle=None, select=True):
        from tiktok import autoconfig
        from tiktok.ui import delivery
        a = dict(DEFAULT_ASPECTS, **{k: v for k, v in (aspects or {}).items() if k in DEFAULT_ASPECTS})
        self.base_id, self.aspects, self.tracer = base_id, a, tracer
        self.pools, self.plan = a['pools'], None
        self.name = base_id + ''.join(f' · {k}={v}' for k, v in a.items() if v != DEFAULT_ASPECTS[k])
        info = base_info(base_id)
        self.retiring = info['env'] == 'prod' and a['pools'] != 'protected'
        # the catalogue profile whose edges run: the protected twin when every pool moves onto it
        self.profile = info['protected'] if a['pools'] == 'protected' else base_id
        if bundle:                    # a given bundle (the Explorer on the protected twin the deployed SR picks)
            selected = bundle
            self.profile = bundle if bundle in profiles() else self.profile
        else:
            selected = _bundle(base_id, a)
        entry = profiles()[self.profile]
        self.retiring = self.retiring and entry.get('tier') != 'protected'    # the protected edges stay
        if plans and selected == base_id:                           # tiktok check: the deployed bundle + a plan
            selected, self.plan = plan_overlay(plans, base_id)
            if not selected:
                raise RuntimeError(f'the plan changes nothing of {base_id}')
        if select:                     # False: the caller's engine already runs this bundle, with its own files
            ensure_profile(selected, tracer)
        self.bundle_id = selected
        bundle = delivery.load_profile(autoconfig.selected_profile(selected))
        with open(bundle['sr_config']) as f:
            store = json.load(f)
        self.sr = {k: json.loads(v) if isinstance(v, str) else v for k, v in store.items()}
        self.material = profiles()[base_id].get('material') or entry.get('material', {})
        self.limits = bundle['limits']
        self.generated = frozenset(bundle.get('generated_keys') or ())
        self.mints = bundle['token_mode'] == 'bff-kvs'
        with open(os.path.join(bundle['edge_snapshot'], 'snapshot.json')) as f:
            self.cf_function = bool(json.load(f).get('functions'))    # none on rtlde live, rtlb2b live and VoD
        routed = {h['host'] for h in self.sr['cfg:cdnHosts'].values() if h.get('enabled', True)}
        self.unrouted = {edge for edge in EDGES if bundle['hosts'][edge] not in routed}
        self.bff_environment = entry['bff_environment']
        stores = _call('GET', '/api/stores', tracer=tracer)
        self.kvs = {e['key']: e.get('value') for e in stores['cloudfront']['entries']}
        self.tables = {t: {e['key']: e.get('value') for e in es} for t, es in stores['fastly']['tables'].items()}
        meta = _call('GET', '/api/meta', tracer=tracer)
        self.hosts = meta['hosts']                                   # the edges the Tracer simulates
        # Rotation Combinations use test keys of their own: the real ones are never read (the Tracer withholds them).
        self.keys = {k: test_key() for k in ('previous', 'current', 'new', 'next')}
        self.bff_go = bffgo.deployed_commit(self.bff_environment)
        bffgo.minter(self.bff_go)                                   # built once here, not inside a trace
        self.stream_router = None                                   # None: the Tracer's own build
        if a['sr_revision'] == 'main':                              # origin/main, behind the deployed proxy
            commit = subprocess.run(['git', 'rev-parse', 'origin/main'], cwd=revisions.SR_ROOT, check=True,
                                    capture_output=True, text=True).stdout.strip()
            self.stream_router = dict(revisions.stream_router(commit), commit=f'origin/main {commit}')
        elif bundle.get('stream_router_build'):                     # deployed: the commit Fastly runs (autoconfig)
            commit = revisions.commit_for(bundle['stream_router_build'])
            if commit:
                self.stream_router = dict(revisions.stream_router(commit), commit=commit)
            else:
                self.limits = self.limits + ['the deployed Stream Router matches no local commit (git fetch?): '
                                             'the Tracer runs its own build']
        # the Stream Router hostnames: sr-m6web.… or sr.vod.…, legacy-sr… (proxylegacy-sr… is the proxy's)
        self.entry_hosts = {prefix: next((h for h in meta['entry_points'] if h.startswith((prefix + '-', prefix + '.'))), None)
                            for prefix in ('sr', 'legacy-sr')}
        self.legacy = self.legacy_view(bundle, routed) if bundle.get('legacy_vcl') else None

    def legacy_view(self, bundle, routed):
        """This Base as the legacy edges see it (the pair the Tracer runs when SR redirects to a legacy host): their
        own tables, KVS, function and keys, read from the bundle."""
        import copy
        from tiktok.ui import instrument
        view = copy.copy(self)
        view.legacy, view.hosts = None, dict(bundle['legacy_hosts'])
        with open(bundle['legacy_vcl']) as f:
            view.tables = instrument.tables(f.read())
        snapshot = _read(os.path.join(bundle['legacy_edge_snapshot'], 'snapshot.json'))
        view.cf_function = bool(snapshot.get('functions'))
        view.kvs = {}
        for arn in snapshot.get('stores') or {}:
            view.kvs.update(_read(os.path.join(bundle['legacy_edge_snapshot'], 'kvs', arn.rsplit('/', 1)[-1] + '.json')))
        view.unrouted = {edge for edge in EDGES if view.hosts[edge] not in routed}
        return view

    def equipped(self, edge):
        """The edge runs SID validation at all: a Fastly VCL with token_config, a CloudFront edge with a function."""
        return 'token_config' in self.tables if edge == 'fastly' else bool(self.cf_function)

    def switch(self, edge, value):
        """(effective validation, store overrides) for the edge_switch Axis on one edge."""
        if not self.equipped(edge):                     # no validation deployed (rtlde live, legacy Fastly): no switch
            return False, {}
        if edge == 'fastly':
            deployed = self.tables.get('token_config', {}).get('enabled')
            raw = {'deployed': deployed, 'on': 'true', 'off': 'false', 'absent': None}[value]
            # intent, not the deployed VCL (absent = on until cdn-video #290 flips it): only "true" validates
            return raw == 'true', ({} if value == 'deployed' else {'fastly': {'token_config': {'enabled': raw}}})
        deployed = self.kvs.get('token_config')
        if value == 'deployed':
            raw = deployed
        elif value == 'absent':
            raw = None
        else:
            raw = json.dumps(dict(json.loads(deployed or '{}'), enabled=value == 'on'), separators=(',', ':'))
        try:
            on = bool(json.loads(raw).get('enabled'))
        except (TypeError, ValueError, AttributeError):
            on = False                               # CloudFront: absent or unparsable = off
        return on, ({} if value == 'deployed' else {'cloudfront': {'token_config': raw}})

    def geo(self, edge, value='deployed'):
        """(effective geo, store overrides) for the geo Axis on one edge; None: deployed geo on, not judged."""
        if edge == 'cloudfront' and not self.cf_function:
            return 'off', {}
        if edge == 'fastly' and value != 'deployed' and 'geo_config' not in self.tables:
            return None, {}                         # no geo_config: no geo filter to move (prod nominal Fastly): n.a.
        if value != 'deployed':
            items = dict(GEO_CLEARED, **GEO[value]) if value != 'off' else GEO[value]
            return value, ({'cloudfront': items} if edge == 'cloudfront' else {'fastly': {'geo_config': items}})
        flag = self.kvs.get('geo_filter_enabled') if edge == 'cloudfront' else self.tables.get('geo_config', {}).get('geo_filter_enabled')
        return ('off' if flag in (None, 'false') else None), {}

    def rotation(self, c):
        """Store overrides for the rotation Axis ({} at steady, None when the edges name no key slots): test keys in
        the (v1, v2) slots of the Stream Router, with their metadata, and of both edges."""
        phase = c.get('rotation', 'steady')
        if phase == 'steady':
            return {}
        try:
            names = json.loads(self.kvs['token_config'])['tokens']  # the (v1, v2) slot names, the same in SR's store
        except (KeyError, TypeError, ValueError):
            if any(self.equipped(edge) for edge in EDGES):
                return None
            names = SLOTS                                           # no edge validates: only SR's slots matter
        signer, edges = ROTATION[phase]
        secrets = {}
        for name, (key, version, synced, active) in zip(names, signer):
            secrets[name] = self.keys[key]
            secrets[name + '__meta'] = json.dumps({'version': version, 'activateAt': 0 if active else LATER, 'synced': synced})
        held = {name: self.keys[key] for name, key in zip(names, edges)}
        # the KVS holds {"key": base64} per slot (legacy) and, once synced, all slots in token_config.keys (cdn-video
        # #340), read first; the Fastly dictionary the bare base64. token_config keeps the switch the Combination set.
        cloudfront = {n: json.dumps({'key': v}) for n, v in held.items()}
        switched = self.switch('cloudfront', c.get('edge_switch', 'deployed'))[1].get('cloudfront', {})
        token_config = switched.get('token_config', self.kvs.get('token_config'))
        if token_config and 'keys' in json.loads(token_config):
            cloudfront['token_config'] = json.dumps(dict(json.loads(token_config), keys={n: {'key': v} for n, v in held.items()}),
                                                    separators=(',', ':'))
        return {'stream_router_secrets': secrets,
                'cloudfront': cloudfront,
                'fastly': {'jwt_keys': held} if 'jwt_keys' in self.tables else {}}

    def sr_mode(self, c):
        mode = c.get('sr_mode', 'deployed')
        if mode == 'deployed':
            mode = self.sr.get(f'cfg:{c.get("type", "live")}', {}).get('tokensConfig', {}).get('mode')
        return mode if mode in ('strict', 'optional') else 'disabled'    # Stream Router skips any other mode

    def sid_config(self, service, host, decision=None):
        """The sidConfig of the cdnHost the Stream Router chose, or None. Several cdnHosts can share a hostname
        (m6web live: edge-cf-wo-sid and edge-cf-m6web…, with and without SID): the pool of the decision
        (`Redirect|route|pool:cdn:live:<pool>|…`) tells which."""
        cfg = self.sr.get(f'cfg:{service}', {})
        pool = (decision or '').split('|')[2].rsplit(':', 1)[-1] if (decision or '').count('|') >= 2 else None
        members = cfg.get('cdnPools', {}).get(pool, {})
        keys = [m['cdnHost'] for m in members.get('hosts', []) + members.get('legacyHosts', [])] or self.sr['cfg:cdnHosts']
        entry = next((self.sr['cfg:cdnHosts'][k] for k in keys if self.sr['cfg:cdnHosts'].get(k, {}).get('host') == host), {})
        return cfg.get('sidConfigs', {}).get(entry.get('sid'))

    def sid_issued(self, service, host, decision=None):
        return self.sid_config(service, host, decision) is not None


def canary(profile, moved):
    """Builds and registers the bundle of `profile` with the canary Stream Router config (matrix/protected.py):
    moved, a -protected profile with every pool on the protected twins (pools=protected); else the nominal profile
    with the twins declared and the pools unmoved (pools=twins_unused). Its profile id."""
    from tiktok import autoconfig
    from tiktok.ui import delivery
    from . import protected
    entry = profiles()[profile]
    other = profiles()[profile_for(entry['tenant'], entry['service'], entry.get('env', 'staging'), None if moved else 'protected')]
    derived = f'{profile}+canary'
    tgt = delivery.load_profile(autoconfig.selected_profile(profile))
    pair = (protected.roles(other), protected.roles(tgt)) if moved else (protected.roles(tgt), protected.roles(other))
    autoconfig.register(derived, protected.build(tgt, *pair, os.path.join(autoconfig.LOCAL, 'canary', derived), moved))
    return derived


def plan_overlay(plans, profile):
    """Builds and registers the bundle of `profile` with the plans (loaded JSON) applied (matrix/plan.py):
    (its profile id or None when the plans touch nothing of it, the plan addresses applied)."""
    from tiktok import autoconfig
    from tiktok.ui import delivery
    from . import plan
    derived = f'{profile}+plan'
    tgt = delivery.load_profile(autoconfig.selected_profile(profile))
    path, applied = plan.build(plans, profiles()[profile], tgt, os.path.join(autoconfig.LOCAL, 'plans', derived))
    if path:
        autoconfig.register(derived, path)
    return (derived if path else None), applied


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, TypeError, ValueError):
        return {}


def overrides_for(c, base):
    """The config part of a Combination's /api/trace input: {'overrides': store, Stream Router, secret and binary
    overrides, plus proxy_recv_source when a revision's proxy runs}."""
    overrides, extra = {}, {}
    changes = [base.switch(edge, c.get('edge_switch', 'deployed'))[1] for edge in EDGES]
    changes += [base.geo(edge, c.get('geo', 'deployed'))[1] for edge in EDGES]
    for change in changes + [base.rotation(c) or {}]:
        for side, items in change.items():
            if side == 'fastly':                                           # fastly: {table: {key: value}}
                for table, entries in items.items():
                    overrides.setdefault('fastly', {}).setdefault(table, {}).update(entries)
            else:                                                          # others: {key: value}
                overrides.setdefault(side, {}).update(items)
    if c.get('sr_mode', 'deployed') != 'deployed':
        overrides['stream_router'] = {f'cfg:{c.get("type", "live")}': {'tokensConfig': {'mode': c['sr_mode']}}}
    if base.stream_router:
        overrides['stream_router_wasm'] = base.stream_router['wasm']
    if base.proxy_token:                       # a revision's proxy: its Terraform snippets and a test token
        overrides.setdefault('stream_router_secrets', {})['proxy_token'] = base.proxy_token
        extra['proxy_recv_source'] = base.stream_router['proxy_tf']
    return {**extra, 'overrides': overrides}


def entry_request(c, base):
    """{route, headers, viewer_ip behind proxylegacy-sr} of the entry and ip_family Axes."""
    entry = c.get('entry', 'sr')
    out = {'route': ROUTES[entry],
           # the DNS failover keeps the SR hostname: Route 53 answers it with the CloudFront edge
           'headers': {} if entry == 'proxylegacy-sr' else {'Host': base.entry_hosts['legacy-sr' if entry == 'legacy-sr' else 'sr']}}
    if entry == 'proxylegacy-sr':
        out['viewer_ip'] = VIEWER_IP[c.get('ip_family', 'ipv4')]
    return out


def request(c, base):
    """The /api/trace input of a Combination: every Axis turned into store overrides, faults and route."""
    return {**overrides_for(c, base), **entry_request(c, base), 'path': base.material[c['manifest']],
            'srtoken': token_faults(c, 'srtoken_'), 'bff_go': base.bff_go, 'sid': token_faults(c, 'sid_')}


def token_faults(c, prefix):
    """The faulted fields of one token, as matrix/srtoken.py or matrix/sid.py read them: {'exp': 'past'}."""
    return {n[len(prefix):]: v for n, v in axes.fields(c).items() if n.startswith(prefix) and v != axes.FIELDS[n]}


def judge(c, edge, trace, base):
    """(rule id, expected, observed, Verdict) for one edge of a traced Combination."""
    if trace.get('tier') == 'legacy' and base.legacy:  # SR chose a legacy edge: judged on the legacy pair's config
        base = base.legacy
    entry = c.get('entry', 'sr')
    if entry == 'dns_failover' and edge == 'fastly':
        return '-', '-', 'the DNS failover only points at CloudFront', 'n.a.'
    if entry == 'dns_failover' and base.pools == 'protected':
        return '-', '-', 'the DNS failover points at the nominal CloudFront edge, not the protected one: judged on pools=twins_unused', 'n.a.'
    # unrouted today is only cdnHosts config: an edge without validation is still judged (R-ED-3/4); an
    # equipped one is n.a., what SR would issue for it is not traced
    if edge in base.unrouted and entry != 'dns_failover' and base.equipped(edge):
        return '-', '-', f'the Stream Router never redirects to this {edge} edge (not in its cdnHosts)', 'n.a.'
    # an edge without SID validation is judged (R-ED-3/4), whatever edge_switch asks: it has no switch to move
    if edge == 'cloudfront' and not base.cf_function and c.get('geo', 'deployed') != 'deployed':
        return '-', '-', 'this CloudFront edge runs no function (no geo): no geo to move', 'n.a.'
    if edge == 'fastly' and c.get('geo', 'deployed') != 'deployed' and 'geo_config' not in base.tables:
        return '-', '-', 'this Fastly service has no geo_config table (no geo filter deployed): no geo to move', 'n.a.'
    geo = base.geo(edge, c.get('geo', 'deployed'))[0]
    if geo is None:
        return '-', '-', '-', 'n.a.'
    host = trace.get('chosen_host')
    facts = oracle.Facts(
        entry=FACT_ENTRY[entry],
        sr_mode=base.sr_mode(c),
        sid_issued=bool(host) and base.sid_issued(c.get('type', 'live'), host, trace['stream_router'].get('decision')),
        geo=geo, edge_equipped=base.equipped(edge),
        edge_validation=base.switch(edge, c.get('edge_switch', 'deployed'))[0],
        **FIXED_FACTS,
        **axes.fields(c))
    e = oracle.expect(facts)
    cfg = base.sid_config(c.get('type', 'live'), host, trace['stream_router'].get('decision')) if facts.sid_issued else None
    # shortcut: the bundle's secrets carry no __meta, so SR signs with keyRefs[0]; read the ref SR logs if a bundle has meta
    signer = (cfg or {}).get('keyRefs', [None])[0]
    if (signer in base.generated and c.get('rotation', 'steady') == 'steady' and oracle.validates(facts)
            and e.rule.hop != 'stream-router'):
        return ('-', '-', f'the Stream Router signs this SID with {signer}, a key the harness generated (no edge of '
                f'{base.profile} holds it): the edge answers the harness, not prod', 'n.a.')
    unsid = facts.entry != 'dns_failover' and oracle.validates(facts) and facts.protected and not facts.sid_issued
    simulated = host in base.hosts.values() or host in (trace.get('hosts') or {}).values()   # legacy pair ran
    # only an edge the request reaches: an origin host (rtlhu legacy) or a refusal by SR is judged below
    if unsid and simulated and c.get('edge_switch', 'deployed') != 'deployed' and e.rule.hop != 'stream-router':
        # the rollout order forbids it: an edge validates only once SR issues its SIDs. The deployed rows (and a
        # plan's Base, `tiktok check`) check that order: a validating edge without SID there is refused wrongly
        return ('-', '-', 'the rollout order excludes this state: edge_switch forces validation on an edge SR issues '
                'no SID for (checked on the deployed rows)', 'n.a.')
    sr = trace['stream_router']['status']
    sid = trace['sid']['present']
    expected = f'{e.rule.hop}:{"|".join(map(str, e.status))}'
    sr_broken = False
    if facts.entry == 'dns_failover':                   # Stream Router bypassed: the CloudFront edge answers
        status = trace['outcome'][edge]['status']
        observed, ok = f'{edge}:{status}', status in e.status
    elif e.rule.hop == 'stream-router':
        status, observed = sr, f'stream-router:{sr}' + (' +SID' if sid else '')
        ok = sr in e.status and not (e.outcome == oracle.BYPASS and sid)
    elif sr != 302 or sid != facts.sid_issued:          # R-SR-4 broken: SR refused, or the SID ⟺ sidConfig
        status, observed, ok, sr_broken = sr, f'stream-router:{sr}' + (' +SID' if sid else ' no SID'), False, True
        expected += f' (SR 302{(" +SID" if facts.sid_issued else " no SID") if host else ""})'
    elif not simulated or base.retiring:
        # not simulated: no configured bundle holds that edge (run_one defers to one). Retiring: a nominal prod edge
        # never gets the SID configs, so the edge rules are judged on the protected edges only (team, 2026-12-07)
        twin = base_info(base.base_id)['protected'] if base.base_id in axes.BASES else None
        hint = ''
        if base.retiring:
            why = 'nominal edge: edge rules judged on the protected edges only'
        else:
            if twin and twin != base.bundle_id and host in _edge_hosts(profiles()[twin]):
                # a derived bundle (canary) runs an SR config the twin lacks: holder() never defers it
                hint = (f': {base.bundle_id} simulates only its own edges' if twin in _registry()
                        else f': tiktok autoconfig --profile {twin}')
            why = f'edge not simulated{hint}'
        return ('R-SR-4', f'stream-router:302{" +SID" if facts.sid_issued else " no SID"}',
                f'stream-router:302 to {host} ({why})', 'pass (SR only)')
    else:
        status = trace['outcome'][edge]['status']
        observed, ok = f'{edge}:{status}', status in e.status
        # what the Causes and a reader need to see why: neither is in the vector
        if not facts.edge_equipped:
            observed += ' (edge without SID validation)'
        elif unsid:
            observed += ' (validates, SR issued no SID)'
    if ok:
        verdict = 'pass'
    elif e.outcome in (oracle.SERVED, oracle.BYPASS) and (status or 0) >= 400:
        verdict = 'refused wrongly'
    elif e.outcome == oracle.REFUSED and status and status < 400:
        verdict = 'served wrongly'
    else:
        verdict = 'wrong answer'
    return e.rule.id, expected, observed, verdict


def combination(vector):
    """A replayed vector as a Combination: its non-default Values, plus the Axes a trace always needs."""
    return {k: v for k, v in axes.parse(vector).items() if k not in axes.FIELDS        # the fields follow the fault Axes
            and (k in axes.DERIVED or k in ('base', 'edge', 'manifest', *DEFAULT_ASPECTS) or v != dict(axes.AXES)[k][0])}


def aspects_of(c):
    """The session aspects of a Combination (the bundle the Tracer runs)."""
    return {k: c.get(k, v) for k, v in DEFAULT_ASPECTS.items()}


def not_traced(c, base):
    """Why the Tracer cannot run this Combination on this Base (empty: it can)."""
    missing = unsupported(c)
    if c.get('ip_family', 'ipv4') == 'ipv6' and c.get('entry', 'sr') != 'proxylegacy-sr':
        missing.append('ip_family ipv6 outside proxylegacy-sr')
    if c['manifest'] not in base.material:
        missing.append(f'no {c["manifest"]} material for {base.profile}')
    if not base.mints and c.get('srtoken', 'valid') != 'absent' and base.sr_mode(c) != 'disabled':
        missing.append(f'no bff-jwt ?srtoken= source to mint for on {base.profile}')
    if base.rotation(c) is None:
        missing.append(f'the edges of {base.profile} name no SID key slots')
    return missing


def _edge_hosts(entry):
    """Every edge hostname a catalogue profile's bundle simulates: its pair and its legacy pair."""
    return {h for k in ('hosts', 'legacy_hosts') for e, h in (entry.get(k) or {}).items() if e != 'middle' and h}


def holder(base, host):
    """The configured bundle that simulates `host` when this Base's bundle does not: its protected twin (the base
    covers its whole infra), or None."""
    # only from the base's own bundle: a derived one (canary) runs a Stream Router config the twin lacks
    if base.bundle_id != base.base_id:
        return None
    info = base_info(base.base_id) if base.base_id in axes.BASES else {}
    twin = info.get('protected') if info.get('protected_configured') else None
    if host and twin and host in _edge_hosts(profiles()[twin]):
        return twin
    return None


DEFERRED = 'deferred'


def run_one(c, base, defer=False):
    """Trace one Combination: [(vector, edge, rule, expected, observed, Verdict, ms)] for each edge. defer: when the
    Stream Router picks an edge only the protected twin's bundle simulates, one row (…, observed = the twin's
    profile id, DEFERRED, ms): the caller traces it again on Base(…, bundle=twin)."""
    missing = not_traced(c, base)
    if missing:
        return [(axes.vector(c), c.get('edge', '-'), '-', '-', f'not supported yet: {", ".join(missing)}', 'n.a.', 0)]
    started = time.monotonic()
    trace = _call('POST', '/api/trace', request(c, base), base.tracer)
    ms = int((time.monotonic() - started) * 1000)
    host = trace.get('chosen_host')
    if defer and host not in set(base.hosts.values()) | set((trace.get('hosts') or {}).values()) and holder(base, host):
        return [(axes.vector(c), c.get('edge', '-'), '-', '-', holder(base, host), DEFERRED, ms)]
    edges = [c['edge']] if 'edge' in c else EDGES
    return [(axes.vector(dict(c, edge=edge)), edge, *judge(c, edge, trace, base), ms) for edge in edges]


def run_record(base):
    """What a run ran: the bff-go commit that minted, and the checkouts of stream-router and cdn-video."""
    def head(repo):
        out = os.popen(f'git -C {repo} rev-parse HEAD 2>/dev/null').read().strip()
        dirty = os.popen(f'git -C {repo} status --porcelain 2>/dev/null').read().strip()
        return out + ('+dirty' if dirty else '')
    return {'base': base.base_id, 'aspects': base.aspects, 'bundle': base.bundle_id, 'profile': base.profile, 'plan': base.plan, 'limits': base.limits, 'stream_router_build': (base.stream_router or {}).get('commit', 'the Tracer\'s'),
            'bff_go': base.bff_go, 'bff_go_environment': base.bff_environment, 'stream_router': head(revisions.SR_ROOT),
            'cdn_video': head(os.path.expanduser(os.environ.get('CDN_VIDEO_DIR', '~/Documents/cdn-video'))),
            'tracer': _call('GET', '/api/meta', tracer=base.tracer).get('artifacts')}


def ensure_profile(profile=PROFILE, tracer=None, tries=6):
    """Select a profile in the Tracer; returns the one selected before. Retries a while: `tiktok reconfig` can
    replace a bundle under a run."""
    previous = _call('GET', '/api/profiles', tracer=tracer)['selected']
    if previous != profile:
        for attempt in range(tries):
            try:
                _call('POST', '/api/profile', {'profile_id': profile}, tracer)
                break
            except OSError:                     # urllib's HTTPError and URLError
                if attempt == tries - 1:
                    raise
                time.sleep(10)
    return previous


def restore_profile(previous, tracer=None):
    if _call('GET', '/api/profiles', tracer=tracer)['selected'] != previous:
        _call('POST', '/api/profile', {'profile_id': previous}, tracer)
