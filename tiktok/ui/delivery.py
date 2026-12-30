"""Explicit delivery bundles; never infer an environment from a bare content path."""
import json
import base64
import os
import re
import urllib.parse

from tiktok.paths import ROOT as PROJECT_ROOT


def load_profile(filename):
    filename = os.path.abspath(filename)
    with open(filename) as f:
        profile = json.load(f)
    for key in ('name', 'account', 'service', 'request_hosts', 'hosts', 'sr_config',
                'vcl', 'edge_snapshot', 'middle_snapshot', 'token_mode'):
        if key not in profile:
            raise ValueError(f'Delivery profile is missing {key}')
    for key in ('sr_config', 'vcl', 'edge_snapshot', 'middle_snapshot'):
        profile[key] = os.path.abspath(os.path.join(os.path.dirname(filename), profile[key]))
        path = profile[key]
        if key.endswith('snapshot'):
            path = os.path.join(path, 'snapshot.json')
        if not os.path.isfile(path):
            raise ValueError(f'Missing {key} snapshot: {path}')
    if profile.get('legacy_vcl'):                       # the legacy edges, simulated when SR redirects there
        for key in ('legacy_vcl', 'legacy_edge_snapshot'):
            profile[key] = os.path.abspath(os.path.join(os.path.dirname(filename), profile[key]))
            path = os.path.join(profile[key], 'snapshot.json') if key.endswith('snapshot') else profile[key]
            if not os.path.isfile(path):
                raise ValueError(f'Missing {key} snapshot: {path}')
        if set(profile.get('legacy_hosts') or {}) != {'fastly', 'cloudfront'}:
            raise ValueError('legacy_vcl needs legacy_hosts {fastly, cloudfront}')
    if profile.get('proxy_recv'):                       # the deployed proxylegacy recv snippets
        profile['proxy_recv'] = os.path.abspath(os.path.join(os.path.dirname(filename), profile['proxy_recv']))
        if not os.path.isfile(profile['proxy_recv']):
            raise ValueError(f'Missing proxy_recv snapshot: {profile["proxy_recv"]}')
    with open(profile['sr_config']) as f:
        store = {key: json.loads(value) for key, value in json.load(f).items()}
    service = profile['service']
    cfg = store.get(f'cfg:{service}', {})
    if profile['token_mode'] not in ('none', 'bff-kvs'):
        raise ValueError('Unsupported delivery token mode')
    refs, front, _ = signing_plan(cfg, store['cfg:cdnHosts'])
    if profile.get('secret_store'):
        profile['secret_store'] = os.path.abspath(os.path.join(
            os.path.dirname(filename), profile['secret_store']))
        with open(profile['secret_store']) as f:
            secrets = json.load(f)
        for ref in refs:
            try:
                valid = bool(base64.b64decode(secrets[ref], validate=True))
            except (KeyError, ValueError, TypeError):
                valid = False
            if not valid:
                raise ValueError(f'Missing or invalid bundle signing key: {ref}')
        if front and secrets.get('frontauth') != secrets[front]:
            raise ValueError('BFF minter key does not match the configured source')
    elif refs:
        raise ValueError('Delivery profile is missing secret_store')
    if (profile['token_mode'] == 'bff-kvs') != bool(front):
        raise ValueError('Token mode does not match the Stream Router token sources')
    configured = {h['host'] for h in store['cfg:cdnHosts'].values() if h.get('enabled', True)}
    unrouted = [edge for edge in ('fastly', 'cloudfront') if profile['hosts'].get(edge) not in configured]
    if len(unrouted) == 2 and profile.get('tier') != 'protected':   # pools=protected routes to the protected pair
        raise ValueError('Neither edge host is enabled in the Stream Router snapshot')
    profile['limits'] = list(profile.get('limits', [])) + [
        f'{edge} host {profile["hosts"][edge]} is not in the Stream Router cdnHosts: never routed to'
        for edge in unrouted]
    snapshots = {}
    for hop in ('edge', 'middle'):
        with open(os.path.join(profile[f'{hop}_snapshot'], 'snapshot.json')) as f:
            snapshots[hop] = json.load(f)
        if snapshots[hop].get('account') != profile['account']:
            raise ValueError(f'{hop} snapshot belongs to a different AWS account')
    if profile['hosts']['cloudfront'] not in snapshots['edge'].get('aliases', []):
        raise ValueError('CloudFront host does not match the edge snapshot aliases')
    middle_host = profile['hosts']['middle']
    if middle_host not in snapshots['middle'].get('aliases', []):
        raise ValueError('Middle host does not match the middle snapshot aliases')
    with open(os.path.join(profile['edge_snapshot'], 'distribution.json')) as f:
        origins = json.load(f)['DistributionConfig']['Origins']['Items']
    if middle_host not in {origin['DomainName'] for origin in origins}:
        raise ValueError('Edge snapshot does not target the selected middle')
    with open(profile['vcl']) as f:
        backend_hosts = re.findall(r'\.host\s*=\s*"([^"]+)"', f.read())
    if middle_host not in backend_hosts:
        raise ValueError('Fastly VCL does not target the selected middle')
    profile['formats'] = [fmt for fmt in store['cfg:urlFormats']['formats']
                          if fmt['serviceType'] == service]
    if not profile['formats']:
        raise ValueError(f'No URL formats for service {service}')
    return profile


def signing_plan(cfg, hosts):
    """(keyRefs the Stream Router signs or validates with, the keyRef the BFF minter signs srtokens with or None,
    what the Tracer cannot reproduce). Any configuration loads; the limits say which Verdicts it cannot give."""
    tokens = cfg.get('tokensConfig', {})
    sources = [s for s in tokens.get('sources', []) if s.get('enabled', True)]
    refs = {ref for s in sources for ref in s.get('keyRefs', [])}
    refs.update(ref for sid in cfg.get('sidConfigs', {}).values() for ref in sid.get('keyRefs', []))
    bff = [s for s in sources if s.get('format') == 'bff-jwt' and s.get('keyRefs')
           and s.get('extract') == {'from': 'query', 'name': 'srtoken'}]
    limits = [f'srtoken source {s.get("format")} {s.get("algo")} in {s.get("extract", {}).get("from")} '
              f'{s.get("extract", {}).get("name")}: not minted' for s in sources if s not in bff]
    used = {h['sid']: h['host'] for h in hosts.values() if h.get('enabled', True) and h.get('sid')}
    limits += [f'SID {name} ({sid.get("format")} {sid.get("algo")}) on {used[name]}: not validated by a simulated edge'
               for name, sid in cfg.get('sidConfigs', {}).items()
               if name in used and (sid.get('format'), sid.get('algo')) != ('jwt', 'HS256')]
    return refs, (bff[0]['keyRefs'][0] if bff else None), limits


def entry_points(profile=None):
    """Catalog hostname mappings also apply to bundles fetched before their addition."""
    with open(str(PROJECT_ROOT / 'delivery-catalog.json')) as f:
        entries = json.load(f)['profiles']
    if profile is None:
        profile = entries['m6web-staging-live']  # legacy tracer's explicit M6 fixture set
    points = {host: 'direct' for host in profile.get('request_hosts', [])}
    for entry in entries.values():
        if (entry.get('account') == profile.get('account') and entry.get('service') == profile.get('service')
                and set(entry.get('request_hosts', [])) & set(profile.get('request_hosts', []))):
            points.update(entry.get('entry_points', {}))
    points.update(profile.get('entry_points', {}))
    if any(route not in ('direct', 'proxylegacy') for route in points.values()):
        raise ValueError('Entry point routes must be direct or proxylegacy')
    return points


def request_route(value, profile=None, fallback='direct'):
    parts = urllib.parse.urlsplit(value)
    if not (parts.scheme or parts.netloc):
        return fallback
    if (parts.scheme not in ('http', 'https') or parts.username or parts.password
            or parts.port not in (None, 80, 443) or parts.hostname not in entry_points(profile)):
        raise ValueError('URL hostname is not an entry point for the selected delivery configuration')
    return entry_points(profile)[parts.hostname]


def request_input(value, query, profile=None):
    parts = urllib.parse.urlsplit(value)
    if parts.scheme or parts.netloc:
        request_route(value, profile)
    path = parts.path
    if not path.startswith('/') or parts.fragment:
        raise ValueError('Use an absolute path or supported HTTP(S) URL without a fragment')
    if profile and not any(re.fullmatch(fmt['pattern'], path) for fmt in profile['formats']):
        raise ValueError(f'Path is not supported by delivery profile {profile["name"]}')
    return path, '&'.join(part for part in (parts.query, (query or '').lstrip('?&')) if part)


def segment_path(edge_path, segment):
    """The player's next request on the edge: segment (a path) under the SID the redirect put first in the path,
    as a player asks a segment of the manifest it got; no SID in the redirect: segment alone."""
    if not (isinstance(segment, str) and segment.startswith('/') and '?' not in segment and '#' not in segment):
        raise ValueError('segment must be a path, without query')
    first = urllib.parse.urlsplit(edge_path).path.split('/')[1:2]
    sid = first[0] if first and re.fullmatch(r'eyJ[\w-]+\.[\w-]+\.[\w-]+', first[0]) else ''
    return (f'/{sid}' if sid else '') + segment
