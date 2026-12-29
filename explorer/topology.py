"""The topology of one delivery profile, read from its bundle.

The skeleton is fixed: player, Stream Router, edges, middle, origins. A profile adds its own parts: a proxy, protected
and legacy edges, Lambda@Edge, origin groups, Origin Shield, Yospace. Each part comes from a file of the bundle, never
from a tenant name. build() is pure (it takes the loaded data); load() reads the files.
"""
import json
import os
import re

COLUMNS = ['viewer', 'entry', 'routing', 'edge', 'middle', 'compute', 'shield', 'origin', 'storage']
REGIONS = {'eu-west-1': 'Ireland', 'eu-west-3': 'Paris', 'eu-central-1': 'Frankfurt', 'us-east-1': 'N. Virginia'}
SKIP_POOLS = re.compile(r'showcase', re.I)          # the showcase tenant stays out of every view


def _json(value):
    """A config store value: a JSON string, or already an object."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def distribution_config(doc):
    """The DistributionConfig of a get-distribution(-config) document, whatever its wrapping."""
    if not doc:
        return {}
    return (doc.get('Distribution') or {}).get('DistributionConfig') or doc.get('DistributionConfig') or doc


def vendor(host):
    if host.startswith('middle-'):
        return 'middle'
    if 'fastly' in host:
        return 'fastly'
    if re.search(r'(^|[-.])cf([-.]|$)|cloudfront', host):
        return 'cloudfront'
    return 'origin'


def tier(host):
    """protected, legacy, protected-legacy or nominal, from the host name (the names are the contract of cdn-video)."""
    protected, legacy = host.startswith('protected-'), 'legacy-edge' in host
    return 'protected-legacy' if protected and legacy else 'protected' if protected else 'legacy' if legacy else 'nominal'


def short(host):
    """A host without its environment suffix: edge-cf-m6web.live.staging.6cloud.fr -> edge-cf-m6web."""
    return re.sub(r'\.(live|vod)(\.staging)?\.(6cloud\.fr|[a-z0-9]+\.bedrock\.tech)$', '', host)


def origin_kind(domain):
    """(kind, label, sub) of a CloudFront origin domain."""
    region = next((r for r in REGIONS if r in domain), None)
    if 'mediapackagev2' in domain:
        return 'mpv2', 'MediaPackage v2', REGIONS.get(region, region or '')
    if 'usp-origin' in domain:
        return 'usp', 'USP origin', 'packager · NLB'
    if 'yospace' in domain:
        return 'yospace', 'Yospace CSM', domain.split('.')[0]
    if 'nothing' in domain:
        return 'nothing', 'nothing', 'S3 · unmatched paths'
    if '.s3' in domain or domain.endswith('amazonaws.com') and 's3' in domain:
        return 's3', 'S3', domain.split('.')[0]
    if domain.startswith('middle-'):
        return 'middle', short(domain), 'middle CloudFront'
    return 'origin', short(domain), 'origin'


def vcl_facts(text):
    """(snippets, tables, backend hosts) of a generated VCL."""
    if not text:
        return [], [], {}
    snippets = [m for m in re.findall(r'^# Snippet (\S+) : \d+', text, re.M)]
    tables = re.findall(r'^table (\w+)', text, re.M)
    backends = {}
    for name, body in re.findall(r'^backend (F_\w+) \{(.*?)^\}', text, re.M | re.S):
        host = re.search(r'\.host = "([^"]+)"', body)
        if host:
            backends[name[2:]] = host.group(1)
    return snippets, tables, backends


def _behaviors(cfg):
    default = dict(cfg.get('DefaultCacheBehavior') or {}, PathPattern='*')
    return [default] + list((cfg.get('CacheBehaviors') or {}).get('Items') or [])


def _lambda_name(arn):
    parts = arn.split(':')
    return f'{parts[-2]}:{parts[-1]}' if len(parts) >= 2 else arn


class Graph:
    def __init__(self):
        self.nodes, self.links, self._ids = [], [], set()

    def node(self, id, col, label, sub='', kind='', **extra):
        if id in self._ids:
            node = next(n for n in self.nodes if n['id'] == id)
            for k, v in extra.items():
                if k == 'facts':
                    node.setdefault('facts', []).extend(f for f in v if f not in node.get('facts', []))
                elif v is not None and node.get(k) in (None, '', []):
                    node[k] = v
            return node
        node = {'id': id, 'col': col, 'label': label, 'sub': sub, 'kind': kind, 'facts': [], **extra}
        self.nodes.append(node)
        self._ids.add(id)
        return node

    def link(self, a, b, kind='route', label=''):
        if a == b or any(l['from'] == a and l['to'] == b and l['kind'] == kind for l in self.links):
            return
        self.links.append({'from': a, 'to': b, 'kind': kind, 'label': label})


def build(profile, sr_store, edges, middle, catalog=None, configured=(), profile_id=None, vcl='', legacy_vcl='',
          legacy_edges=None):
    """The topology of one profile.

    profile: the bundle's profile.json; sr_store: its Stream Router config store; edges / legacy_edges: the
    CloudFront edge distribution configs; middle: the middle's; vcl / legacy_vcl: the generated VCL texts;
    catalog: the delivery-catalog profiles (to find the profile that simulates an edge this one does not);
    configured: the profile ids with a bundle on this machine."""
    catalog = catalog or {}
    hosts, legacy_hosts = profile.get('hosts') or {}, profile.get('legacy_hosts') or {}
    simulated = {h: 'nominal' for k, h in hosts.items() if k != 'middle'}
    simulated.update({h: 'legacy' for h in legacy_hosts.values()})
    g = Graph()
    g.node('player', 'viewer', 'Player', 'manifest, then segments', 'player')

    # ---- entry and routing
    service = profile.get('service') or 'live'
    cfg = {k: _json(v) for k, v in (_json(sr_store.get(f'cfg:{service}')) or {}).items()} if sr_store else {}
    cdn_hosts = _json(sr_store.get('cfg:cdnHosts')) if sr_store else {}
    cdn_hosts = cdn_hosts if isinstance(cdn_hosts, dict) else {}
    routings = _json((_json(sr_store.get(f'routing:{service}')) or {}).get('routings')) if sr_store else {}
    tokens = cfg.get('tokensConfig') or {}
    sid_configs = cfg.get('sidConfigs') or {}
    entry = (catalog.get(profile_id) or {}).get('entry_points') or {}
    sr_hosts = sorted(h for h, route in entry.items() if route == 'direct') or [
        h for h in profile.get('request_hosts', []) if h.startswith(('sr-', 'sr.'))]
    g.node('sr', 'routing', 'Stream Router', 'Compute · local Viceroy', 'sr', simulated='yes', facts=[
        ['tokens', f'{tokens.get("mode", "?")} · ' + ', '.join(s.get('id', '?') for s in tokens.get('sources', []))],
        *[['SID ' + n, f'{c.get("mode")} · {c.get("algo")} · {len(c.get("keyRefs", []))} key(s)']
          for n, c in sid_configs.items()],
        ['rules', ', '.join((routings or {}).keys()) if isinstance(routings, dict) else '?'],
        ['entry hosts', ', '.join(short(h) for h in sr_hosts)]])
    g.link('player', 'sr', 'route', 'GET manifest')
    if profile.get('proxy_recv') or 'proxylegacy' in entry.values():
        g.node('proxylegacy', 'entry', 'Proxylegacy', 'Fastly VCL · pass-all', 'proxy', simulated='yes',
               facts=[['host', ', '.join(short(h) for h, r in entry.items() if r == 'proxylegacy')],
                      ['role', 'sets X-SR-Client-IP and the proxy token, passes everything']])
        g.link('player', 'proxylegacy', 'route', 'via proxy')
        g.link('proxylegacy', 'sr', 'route')

    middle_host = hosts.get('middle')
    if middle_host:
        g.node(middle_host, 'middle', 'Middle CloudFront', short(middle_host), 'middle', simulated='yes')

    # ---- edges: every host a pool can redirect to, plus the pair(s) this profile simulates
    pools = cfg.get('cdnPools') or {}
    weights = {}
    for pool, spec in pools.items():
        if SKIP_POOLS.search(pool):
            continue
        for key, hosts_key in (('hosts', 'pool'), ('legacyHosts', 'legacy pool')):
            for item in spec.get(key) or []:
                ref = item.get('cdnHost')
                host = (cdn_hosts.get(ref) or {}).get('host') or ref
                if not host or SKIP_POOLS.search(host) or vendor(host) == 'origin':
                    continue
                weights.setdefault(host, []).append({'pool': pool, 'weight': item.get('weight'), 'list': hosts_key,
                                                     'enabled': (cdn_hosts.get(ref) or {}).get('enabled', True),
                                                     'sid': (cdn_hosts.get(ref) or {}).get('sid')})
    for host in list(simulated):
        weights.setdefault(host, [])
    # the distribution's edges (this profile and its twins of the same tenant/service/env), routed by the SR or not
    me = catalog.get(profile_id) or {}
    family = (me.get('tenant'), me.get('service'), me.get('env'))
    for e in catalog.values() if all(family) else ():
        if (e.get('tenant'), e.get('service'), e.get('env')) == family:
            for k, h in list((e.get('hosts') or {}).items()) + list((e.get('legacy_hosts') or {}).items()):
                if k != 'middle' and h and not SKIP_POOLS.search(h):
                    weights.setdefault(h, [])
    owners = {}
    for pid, entry_ in catalog.items():
        for h in list((entry_.get('hosts') or {}).values()) + list((entry_.get('legacy_hosts') or {}).values()):
            owners.setdefault(h, []).append(pid)
    for host, ws in sorted(weights.items(), key=lambda kv: (tier(kv[0]), vendor(kv[0]), kv[0])):
        t, v = tier(host), vendor(host)
        sim, twin = ('yes', None) if host in simulated else ('twin', None)
        if sim == 'twin':
            candidates = [p for p in owners.get(host, []) if p != profile_id]
            twin = next((p for p in candidates if p in configured), candidates[0] if candidates else None)
            sim = 'twin' if twin else 'no'
        routed = [w for w in ws if (w['weight'] or 0) > 0 and w['enabled']]
        if v == 'middle':                       # a pool that sends players straight to a middle, no edge between
            g.node(host, 'middle', 'Middle CloudFront', short(host), 'middle', simulated='yes' if host == middle_host
                   else 'no', facts=[['pools', ', '.join(f'{w["pool"]} w={w["weight"]}' for w in ws)]])
            g.link('sr', host, 'route' if routed else 'unrouted', '/'.join(str(w['weight']) for w in ws))
            continue
        g.node(host, 'edge', ('Fastly' if v == 'fastly' else 'CloudFront') + (' · ' + t if t != 'nominal' else ''),
               short(host), 'edge', vendor=v, tier=t, simulated=sim, twin=twin,
               twin_configured=bool(twin and twin in configured), weights=ws,
               facts=[['host', host], ['pools', ', '.join(f'{w["pool"]}{" (legacy)" if w["list"] != "pool" else ""} '
                                                          f'w={w["weight"]}' for w in ws) or 'not in any pool']])
        if ws:                                  # in no pool: the edge exists, the SR has no link to it
            g.link('sr', host, 'route' if routed else 'unrouted', '/'.join(str(w['weight']) for w in ws))

    # ---- what each simulated edge fetches
    snippets, tables, backends = vcl_facts(vcl)
    l_snippets, l_tables, l_backends = vcl_facts(legacy_vcl)
    for host, kind in simulated.items():
        node = next(n for n in g.nodes if n['id'] == host)
        if node['vendor'] == 'fastly':
            sn, tb, be = (snippets, tables, backends) if kind == 'nominal' else (l_snippets, l_tables, l_backends)
            node['facts'] += [['snippets', ', '.join(sn) or '—'], ['tables', ', '.join(tb) or '—']]
            for name, target in be.items():
                _fetch(g, host, target, f'backend {name}', simulated)
        else:
            cfg_ = edges if kind == 'nominal' else (legacy_edges or {})
            fns = sorted({a['FunctionARN'].split('/')[-1] for b in _behaviors(cfg_)
                          for a in (b.get('FunctionAssociations') or {}).get('Items') or []})
            node['facts'] += [['behaviors', str(len(_behaviors(cfg_)))], ['functions', ', '.join(fns) or 'none']]
            origins = {o['Id']: o['DomainName'] for o in (cfg_.get('Origins') or {}).get('Items') or []}
            for b in _behaviors(cfg_):
                target = origins.get(b.get('TargetOriginId'))
                if target:
                    _fetch(g, host, target, b.get('PathPattern', '*'), simulated)
    for host, owners_ in owners.items():                     # an edge simulated elsewhere: its profile's middle
        node = next((n for n in g.nodes if n['id'] == host and n['simulated'] != 'yes'), None)
        if node:
            twin_middle = (catalog.get(node.get('twin')) or {}).get('hosts', {}).get('middle') or middle_host
            if twin_middle:
                _fetch(g, host, twin_middle, 'from its profile', simulated, kind='assumed')
    nominal_cf = next((n['id'] for n in g.nodes if n.get('vendor') == 'cloudfront' and n.get('tier') == 'nominal'), None)
    if nominal_cf:
        g.link('player', nominal_cf, 'failover', 'DNS failover')

    # ---- the middle: behaviors, Lambda@Edge, origin groups, Origin Shield, origins
    origins = {o['Id']: o for o in (middle.get('Origins') or {}).get('Items') or []}
    groups = {gr['Id']: [m['OriginId'] for m in gr['Members']['Items']] for gr in
              (middle.get('OriginGroups') or {}).get('Items') or []}
    failover = {gr['Id']: gr.get('FailoverCriteria', {}).get('StatusCodes', {}).get('Items', [])
                for gr in (middle.get('OriginGroups') or {}).get('Items') or []}
    behaviors = _behaviors(middle)
    if middle_host:
        next(n for n in g.nodes if n['id'] == middle_host)['facts'] += [
            [b.get('PathPattern', '*'), b.get('TargetOriginId', '?')] for b in behaviors]

    def origin_node(oid):
        o = origins.get(oid)
        if not o:
            return None
        kind, label, sub = origin_kind(o['DomainName'])
        nid = 'origin:' + o['DomainName']
        shield = (o.get('OriginShield') or {})
        g.node(nid, 'origin', label, sub, kind, simulated='stub', facts=[['domain', o['DomainName']],
               ['shield', shield.get('OriginShieldRegion') if shield.get('Enabled') else 'none']])
        if kind == 'usp':
            g.node('storage:s3', 'storage', 'S3', 'behind USP · inferred', 's3', simulated='no',
                   facts=[['why', 'USP reads its source from S3; no snapshot shows it']])
            g.link(nid, 'storage:s3', 'inferred')
        return nid, (shield.get('OriginShieldRegion') if shield.get('Enabled') else None)

    def reach(src, oid, label, kind='fetch'):
        """src -> (group ->) (shield ->) origin."""
        if oid in groups:
            gid = 'group:' + oid
            g.node(gid, 'compute', 'Origin group', oid, 'group', simulated='yes',
                   facts=[['members', ' → '.join(groups[oid])],
                          ['fails over on', ', '.join(map(str, failover.get(oid, [])))]])
            g.link(src, gid, kind, label)
            for i, member in enumerate(groups[oid]):
                reach(gid, member, 'primary' if i == 0 else 'failover', 'fetch' if i == 0 else 'failover')
            return
        found = origin_node(oid)
        if not found:
            return
        nid, region = found
        if region:
            sid_ = 'shield:' + region
            g.node(sid_, 'shield', 'Origin Shield', REGIONS.get(region, region), 'shield', simulated='no',
                   facts=[['region', region], ['note', 'a regional cache: the simulator does not model it']])
            g.link(src, sid_, kind, label)
            g.link(sid_, nid, kind)
        else:
            g.link(src, nid, kind, label)

    for b in behaviors:
        pattern, target = b.get('PathPattern', '*'), b.get('TargetOriginId')
        lambdas = (b.get('LambdaFunctionAssociations') or {}).get('Items') or []
        src, direct = middle_host, False
        for a in lambdas:
            name = _lambda_name(a['LambdaFunctionARN'])
            lid = 'lambda:' + name
            g.node(lid, 'compute', 'λ ' + name.split(':')[0].replace('video-manifest-', '').replace('-manifest', ''),
                   f'{a["EventType"]} · v{name.split(":")[-1]}', 'lambda', simulated='yes',
                   facts=[['function', name], ['event', a['EventType']], ['paths', pattern]])
            g.link(middle_host, lid, 'route', pattern)
            if a['EventType'] == 'viewer-request':
                g.link(lid, middle_host, 'selfcall', 'self-call')   # back through the middle: group, shield
            else:
                src, direct = lid, a['EventType'] == 'origin-request'
        if src and target and direct:
            # an origin-request Lambda fetches the primary origin itself: no Origin Shield, no group failover
            primary = groups.get(target, [target])[0]
            found = origin_node(primary)
            if found:
                g.link(src, found[0], 'fetch', 'fetches itself · no shield, no failover')
        elif src and target:
            reach(src, target, pattern)

    return {'profile': {'id': profile_id, 'name': profile.get('name'), 'service': service,
                        'tier': (catalog.get(profile_id) or {}).get('tier') or 'nominal',
                        'env': (catalog.get(profile_id) or {}).get('env'), 'examples': examples(profile, catalog.get(
                            profile_id) or catalog.get((profile_id or '').split('+')[0]) or {})},
            'columns': COLUMNS, 'nodes': g.nodes, 'links': g.links, 'traits': traits(g.nodes)}


def _fetch(g, src, target, label, simulated, kind='fetch'):
    """An edge's origin: a middle, another edge (legacy chains), or a bucket."""
    k, label_, sub = origin_kind(target)
    if k == 'middle' or target.startswith('middle-'):
        g.node(target, 'middle', 'Middle CloudFront', short(target), 'middle', simulated='no')
        g.link(src, target, kind, label)
    elif vendor(target) in ('cloudfront', 'fastly'):
        # Fastly legacy -> legacy CloudFront edge (prod m6web, rtlhu): a chain of two edges
        g.node(target, 'edge', 'CloudFront · ' + tier(target), short(target), 'edge', vendor=vendor(target),
               tier=tier(target), simulated='yes' if target in simulated else 'no', weights=[], facts=[['host', target]])
        g.link(src, target, kind, label)
    elif k == 'nothing':
        g.node('origin:' + target, 'origin', label_, sub, k, simulated='stub', facts=[['domain', target]])
        g.link(src, 'origin:' + target, 'unmatched', label)


def examples(profile, entry):
    """Manifest paths to start from: the bundle's presets, then the catalogue's test material."""
    out = [{'label': p.get('label') or p['path'], 'path': p['path']} for p in profile.get('presets') or [] if p.get('path')]
    material = entry.get('material') or {}
    for name, value in (material.items() if isinstance(material, dict) else []):
        path = value if isinstance(value, str) else (value or {}).get('path') if isinstance(value, dict) else None
        if isinstance(path, str) and path.startswith('/') and all(path != e['path'] for e in out):
            out.append({'label': name, 'path': path})
    return out[:8]


def traits(nodes):
    """What this profile has, to select profiles by trait (protected, legacy, proxy, lambda, yospace, usp)."""
    kinds = {n['kind'] for n in nodes}
    tiers = {n.get('tier') for n in nodes if n['kind'] == 'edge'}
    return sorted({'protected' for t in tiers if t and t.startswith('protected')}
                  | {'legacy' for t in tiers if t and 'legacy' in t}
                  | ({'proxy'} if 'proxy' in kinds else set()) | ({'lambda'} if 'lambda' in kinds else set())
                  | ({'yospace'} if 'yospace' in kinds else set()) | ({'usp'} if 'usp' in kinds else set())
                  | ({'origin-group'} if 'group' in kinds else set()))


# ---------------------------------------------------------------- files
def _read(path, default=None):
    try:
        with open(path) as f:
            return json.load(f) if path.endswith('.json') else f.read()
    except (OSError, ValueError, TypeError):
        return default


def load(profile_id, root):
    """The topology of a configured profile, read from its bundle under root/.local."""
    import sys
    if root not in sys.path:
        sys.path.insert(0, root)
    import autoconfig
    from ui import delivery
    # the catalogue that describes the bundles: the one next to .local (a worktree links the main checkout's .local)
    home = os.path.dirname(os.path.realpath(os.path.join(root, '.local')))
    catalog = (_read(os.path.join(home, 'delivery-catalog.json')) or _read(os.path.join(root, 'delivery-catalog.json'))
               or {}).get('profiles', {})
    registry = autoconfig.registry()
    profile = delivery.load_profile(autoconfig.selected_profile(profile_id))
    dist = lambda d: distribution_config(_read(os.path.join(d, 'distribution.json'), {})) if d else {}
    return build(profile, _read(profile.get('sr_config'), {}), dist(profile.get('edge_snapshot')),
                 dist(profile.get('middle_snapshot')), catalog, set(registry.get('profiles', {})), profile_id,
                 _read(profile.get('vcl'), ''), _read(profile.get('legacy_vcl'), ''),
                 dist(profile.get('legacy_edge_snapshot')))
