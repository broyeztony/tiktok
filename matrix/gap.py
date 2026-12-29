"""`tiktok matrix gap`: what a prod profile lacks to be configured like its staging counterpart.

Once staging passes (nothing refused or served wrongly), its token security setup is the reference. This lists,
component by component, every security-relevant item of the staging bundle and what prod has instead: the
configuration work left for the prod rollout. Names only: key values are never compared or printed.
Names are compared without their environment (`-staging`, `.staging.`, `-prod`), so a prod service that has
the staging item under its own name counts as having it.
"""
import glob
import hashlib
import json
import os
import re

COMPONENTS = ('proxylegacy', 'stream-router', 'fastly edge', 'cloudfront edge', 'cloudfront middle')
NONE = '(none)'                                     # an item a bundle lacks equals one it has as "(none)"


def neutral(text):
    """A name without its environment: edge-cf-m6web.live.staging.6cloud.fr -> edge-cf-m6web.live.6cloud.fr."""
    text = re.sub(r'http3-quic-v1-[A-Za-z0-9]+-', 'http3-quic-v1-', str(text))     # Fastly's per-service id
    return re.sub(r'[.-](staging|prod)(?=[.\-/_]|$)', '', text)


SNIPPET = re.compile(r'^# Snippet (\S+) : (\d+)\n(.*?)^# Snippet \1 end$', re.M | re.S)


def _digest(text):
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()[:12]


def _json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _stream_router(profile):
    store = _json(profile['sr_config'], {})
    cfg = json.loads(store.get('cfg:' + profile['service'], '{}') or '{}')
    hosts = json.loads(store.get('cfg:cdnHosts', '{}') or '{}')
    tokens = cfg.get('tokensConfig') or {}
    out = {'tokens mode': tokens.get('mode') or '(unset: no validation)'}
    for s in tokens.get('sources') or []:
        extract = s.get('extract') or {}
        out[f'token source {s.get("id")}'] = (f'{s.get("format")} {s.get("algo")} in {extract.get("from")} '
                                              f'{extract.get("name")}, keys {",".join(s.get("keyRefs") or [])}'
                                              f'{"" if s.get("enabled", True) else ", disabled"}')
    for name, sc in (cfg.get('sidConfigs') or {}).items():
        out[f'sidConfig {name}'] = (f'{sc.get("format")} {sc.get("algo")} {sc.get("mode")}, ttl {sc.get("ttl")}, '
                                    f'keys {",".join(sc.get("keyRefs") or [])}')
    pooled = {h.get('cdnHost') for pool in (cfg.get('cdnPools') or {}).values()
              for h in (pool.get('hosts') or []) + (pool.get('legacyHosts') or [])}
    for role, sids in sid_roles(profile, hosts, pooled).items():
        out[f'SID issued for {role}'] = ', '.join(sorted(sids)) or NONE
    return out


def role(profile, host):
    """The part a cdnHost plays: fastly, cloudfront, legacy cloudfront… (its hostname when none)."""
    roles = {neutral(v): k for k, v in profile['hosts'].items()}
    host = neutral(host)
    if host in roles:
        return roles[host]
    return 'legacy ' + roles.get(host.replace('legacy-', '', 1), host) if host.startswith('legacy-') else host


def sid_roles(profile, hosts, pooled):
    """{role: the sidConfigs its pooled cdnHosts issue}; m6web staging live pools the CloudFront edge twice
    (edge-cf-wo-sid without SID, for tests): a role issues the SIDs any of its cdnHosts issues."""
    out = {}
    for name, h in hosts.items():
        if name in pooled:
            out.setdefault(role(profile, h.get('host', '')), set()).update({h['sid']} if h.get('sid') else set())
    return out


def _fastly(profile):
    with open(profile['vcl']) as f:
        vcl = f.read()
    out = {f'snippet {neutral(name)}': f'priority {priority}, build {_digest(neutral(body))}'
           for name, priority, body in SNIPPET.findall(vcl)}
    out.update({f'acl {name}': 'present' for name in re.findall(r'^acl (\w+) \{', vcl, re.M)})
    tables = dict(re.findall(r'^table (\w+) \{(.*?)^\}', vcl, re.M | re.S))
    for name, body in tables.items():
        items = dict(re.findall(r'"([^"]+)"\s*:\s*"([^"]*)"', body))
        if name == 'jwt_keys':
            out['table jwt_keys'] = ', '.join(sorted(items)) or '(empty)'           # key names, never values
        elif name == 'token_config':
            out['token_config.enabled'] = items.get('enabled', '(absent)')
        else:
            out[f'table {name}'] = 'present'
    protected = re.search(r'req\.url\.path ~ "(\^/[^"]+)"\)\) \{', vcl)
    out['protected path (no SID → 403)'] = protected.group(1) if protected else '(none)'
    return out


def _cloudfront(snapshot_dir):
    out = {}
    dist = _json(os.path.join(snapshot_dir, 'distribution.json'), {})
    dist = dist.get('DistributionConfig', dist)
    behaviors = [('default', dist.get('DefaultCacheBehavior') or {})]
    behaviors += [(b.get('PathPattern'), b) for b in (dist.get('CacheBehaviors') or {}).get('Items', [])]
    for pattern, b in behaviors:
        functions = [neutral(f['FunctionARN'].rsplit('/', 1)[-1]) for f in (b.get('FunctionAssociations') or {}).get('Items', [])]
        lambdas = [neutral(l['LambdaFunctionARN'].split(':')[6]) for l in (b.get('LambdaFunctionAssociations') or {}).get('Items', [])]
        # keyed without the leading * or /: #290 turns /out/v1/… into *out/v1/…, the same behavior
        out[f'behavior {pattern.lstrip("*/") if pattern != "default" else pattern}'] = (
            f'{pattern}: ' + (' + '.join(functions + lambdas) or 'no function, no Lambda@Edge'))
    for code in sorted(glob.glob(os.path.join(snapshot_dir, 'functions', '*.js'))):
        with open(code, 'rb') as f:
            out[f'function {neutral(os.path.basename(code)[:-3])}'] = f'build {_digest(f.read())}'
    for code in sorted(glob.glob(os.path.join(snapshot_dir, 'lambdas', '*', 'index.js'))):
        name = os.path.basename(os.path.dirname(code)).rsplit('-', 1)[0]        # <name>-<version>: the build compares
        with open(code, 'rb') as f:
            out[f'Lambda@Edge {neutral(name)}'] = f'build {_digest(f.read())}'
    kvs = {}
    for path in glob.glob(os.path.join(snapshot_dir, 'kvs', '*.json')):
        kvs.update(_json(path, {}))
    if kvs:
        out['KVS token_config'] = kvs.get('token_config', '(absent)')
        slots = (json.loads(kvs['token_config']).get('tokens') if kvs.get('token_config') else None) or []
        out['KVS key slots filled'] = ', '.join(s for s in slots if s in kvs) or '(none)'
        for key in ('geo_filter_enabled', 'redirection_enabled'):
            out[f'KVS {key}'] = kvs.get(key, '(absent)')
    return out


def _customer(found):
    """The path customer of a bundle (6play in /out/v1/6play/6play-…, rtlde in /rtlde/…), from its behaviors."""
    text = ' '.join(found['cloudfront edge']) + ' ' + ' '.join(found['cloudfront middle'])
    live = re.search(r'out/v1/([\w.]+)/\1-', text)
    vod = re.search(r'\^/\(?([\w.]+)', found['fastly edge'].get('protected path (no SID → 403)', ''))
    return live.group(1) if live else vod.group(1) if vod else None


def _proxylegacy(profile):
    if not profile.get('proxy_recv'):
        return {'recv snippets': '(not fetched: tiktok autoconfig --refresh)'}
    with open(profile['proxy_recv']) as f:
        return {f'snippet {name}': f'priority {priority}, build {_digest(body)}' for name, priority, body in SNIPPET.findall(f.read())}


def _found(profile):
    return {'proxylegacy': _proxylegacy(profile),'stream-router': _stream_router(profile), 'fastly edge': _fastly(profile),
            'cloudfront edge': _cloudfront(profile['edge_snapshot']),
            'cloudfront middle': _cloudfront(profile['middle_snapshot'])}


def customer(profile):
    """The path customer of a loaded profile (6play, rtlde…), or None."""
    return _customer(_found(profile))


def facts(profile):
    """{component: {item: value}} of one loaded delivery profile (ui.delivery.load_profile). The path customer is
    written <customer>, so two tenants compare (m6web staging live as the model of rtlde prod live)."""
    found = _found(profile)
    customer = _customer(found)
    if not customer:
        return found
    word = re.compile(rf'(?<![\w.]){re.escape(customer)}(?![\w.])')
    generic = lambda text: word.sub('<customer>', str(text))
    return {component: {generic(k): generic(v) for k, v in items.items()} for component, items in found.items()}


def compare(reference, target):
    """[(component, item, reference value, target value, status)] for every item that differs; status is
    'missing' (only the reference has it), 'differs', or 'extra' (only the target has it)."""
    rows = []
    for component in COMPONENTS:
        ref, tgt = reference.get(component, {}), target.get(component, {})
        for item in list(ref) + [i for i in tgt if i not in ref]:
            a, b = ref.get(item), tgt.get(item)
            if neutral(a if a is not None else NONE) == neutral(b if b is not None else NONE):
                continue
            rows.append((component, item, a, b, 'missing' if b is None else 'extra' if a is None else 'differs'))
    return rows


def pairs(catalogue, reference, target):
    """([(reference profile, target profile)], [unpaired profile]) for `--reference=X --target=Y`. A side is a
    profile with its `-protected` sibling, or an environment (`videoland-prod`, `rtlmutu-prod`) with all its
    profiles. Profiles pair by kind (`live`, `live-protected`, `vod`), so a protected edge is never left out."""
    def side(name):
        names = ([name, name + '-protected'] if name in catalogue else
                 [k for k, e in catalogue.items() if e.get('bff_environment') == name])
        return [k for k in names if k in catalogue]
    kind = lambda k: k.split(f"-{catalogue[k]['env']}-", 1)[1]
    ref, tgt = side(reference), side(target)
    if not ref or not tgt:
        raise KeyError(f'no profile or environment named {reference if not ref else target}')
    found = [(r, t) for r in ref for t in tgt if kind(r) == kind(t)]
    paired = {p for pair in found for p in pair}
    return found, [k for k in ref + tgt if k not in paired]
