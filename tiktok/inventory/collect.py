#!/usr/bin/env python3
"""Collect the deployed config of Stream Router, Fastly edge and CloudFront edge distributions
(INVENTORY_ENV: staging by default, or prod) into a long TSV: tenant, env, layer, distribution, parameter, value.
Reads FASTLY_API_KEY from the environment. Never prints secret values (jwt_keys: names only)."""
import json, os, re, subprocess, sys, concurrent.futures as cf

OUT = sys.argv[1]
WITH_SECRETS = '--with-secrets' in sys.argv
CREDS = {}
ENV = os.environ.get('INVENTORY_ENV', 'staging')

def regional_env(profile):
    """Credentials from a regional STS endpoint for the profile's role (cached per run)."""
    if profile in CREDS:
        return CREDS[profile]
    cfg = run(['aws', 'configure', 'get', 'role_arn', '--profile', profile]).strip()
    src = run(['aws', 'configure', 'get', 'source_profile', '--profile', profile]).strip()
    c = json.loads(run(['aws', '--profile', src, '--region', 'eu-west-1', '--endpoint-url', 'https://sts.eu-west-1.amazonaws.com',
                        'sts', 'assume-role', '--role-arn', cfg, '--role-session-name', 'inventory', '--query', 'Credentials', '--output', 'json']))
    env = {k: v for k, v in os.environ.items() if k != 'AWS_PROFILE'}
    env.update(AWS_ACCESS_KEY_ID=c['AccessKeyId'], AWS_SECRET_ACCESS_KEY=c['SecretAccessKey'], AWS_SESSION_TOKEN=c['SessionToken'])
    CREDS[profile] = env
    return env
ROOT = os.environ.get('STREAM_ROUTER', os.path.expanduser('~/Documents/stream-router'))
SKIP = re.compile(r'showcase', re.I)
ROWS = []

def run(cmd, timeout=120, env=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200])
    return r.stdout

def jrun(cmd):
    out = run(cmd)
    return json.loads(out) if out.strip() else None

def add(tenant, layer, dist, param, value):
    if isinstance(value, (list, tuple)):
        value = ', '.join(str(v) for v in value)
    elif isinstance(value, dict) and not param.startswith('behavior['):
        value = ', '.join(f"{k}={'+'.join(map(str, v)) if isinstance(v, list) else v}" for k, v in sorted(value.items()))
    elif isinstance(value, dict):
        value = json.dumps(value, separators=(',', ':'), sort_keys=True)
    value = '' if value is None else str(value).replace('\t', ' ').replace('\n', ' ')
    # videoland has a single customer, rtlnl; its SID secret is still named after the tenant
    tenant = {'videoland/videoland': 'videoland/rtlnl'}.get(tenant, tenant)
    ROWS.append((tenant, ENV, layer, dist, param, value))

def fastly(*args):
    return jrun(['fastly', *args, '--json'])

# ---------- Fastly ----------
services = [s for s in fastly('service', 'list') if not SKIP.search(s['Name'])]
stores = {s.get('Name') or s.get('name'): s.get('StoreID') or s.get('id') for s in fastly('config-store', 'list')}

def versionless_domains():
    """Versionless domains (Domain Management API) by service ID: not returned by `service domain list`."""
    by_sid, cursor = {}, ''
    while True:
        page = fastly('domain', 'list', '--limit=100', *([f'--cursor={cursor}'] if cursor else []))
        for d in page.get('data', []):
            if d.get('service_id'):
                by_sid.setdefault(d['service_id'], []).append(d['fqdn'])
        cursor = (page.get('meta') or {}).get('next_cursor')
        if not cursor:
            return by_sid
VERSIONLESS = versionless_domains()
fallback = json.load(open(os.path.join(ROOT, 'src/streamrouter/fallback_hosts.json')))

def flat_hosts(obj, acc):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and '.' in k and '.' in v:
                acc[k] = v
            else:
                flat_hosts(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            flat_hosts(v, acc)
    return acc
FALLBACK = flat_hosts(fallback, {})

def tenant_of(name):
    m = re.search(r'(m6web|rtlhu|rtlde|rtlb2b|videoland|rtlnl)', name)
    return {'m6web': 'rtlmutu/m6web', 'rtlhu': 'rtlmutu/rtlhu', 'rtlde': 'rtlde/rtlde', 'rtlb2b': 'rtlde/rtlb2b',
            'videoland': 'videoland/rtlnl', 'rtlnl': 'videoland/rtlnl'}.get(m.group(1) if m else '', 'unknown')

def active_version(sid):
    d = fastly('service', 'describe', '--service-id', sid)
    v = d.get('ActiveVersion') or d.get('active_version')
    return v.get('Number') if isinstance(v, dict) else v

def fastly_service(s):
    sid, name = s['ServiceID'], s['Name']
    t, kind = tenant_of(name), s['Type']
    layer = ('stream-router (compute)' if kind == 'wasm' else
             'stream-router proxylegacy (vcl)' if name.startswith('stream-router') else 'fastly edge (vcl)')
    v = active_version(sid)
    add(t, layer, name, 'service_id', sid)
    add(t, layer, name, 'active_version', v)
    if not v:
        add(t, layer, name, 'status', 'no active version')
        return
    doms = [d.get('Name') for d in fastly('service', 'domain', 'list', '--service-id', sid, '--version', str(v)) or []]
    doms += sorted(set(VERSIONLESS.get(sid, [])) - set(doms))
    add(t, layer, name, 'domains', doms)
    for d in doms:
        if d in FALLBACK:
            add(t, layer, name, f'hard_fallback[{d}]', FALLBACK[d])
    try:
        bks = fastly('backend', 'list', '--service-id', sid, '--version', str(v)) or []
        add(t, layer, name, 'backends', [f"{b.get('Name')}={b.get('Address')}:{b.get('Port')}"
                                          f"{' ssl' if b.get('UseSSL') else ''}"
                                          f"{' host=' + b['OverrideHost'] if b.get('OverrideHost') else ''}" for b in bks])
    except Exception as e:
        add(t, layer, name, 'backends', f'error: {e}')
    if kind == 'wasm':
        return sr_store(t, layer, name)
    snips = fastly('vcl', 'snippet', 'list', '--service-id', sid, '--version', str(v)) or []
    add(t, layer, name, 'snippets', sorted(f"{x['Name']}:{x.get('Type')}:{x.get('Priority')}" for x in snips))
    jr = next((x for x in snips if x['Name'] == 'jwt-recv'), None)
    if jr:
        full = fastly('vcl', 'snippet', 'describe', '--service-id', sid, '--version', str(v), '--name', 'jwt-recv')
        m = re.search(r'req\.url\.path ~ "\^(/[^"]*)"\)\)', full.get('Content', ''))
        add(t, layer, name, 'jwt_protected_path', m.group(1) if m else '?')
        keys = re.findall(r'table\.lookup\(jwt_keys, "([^"]+)"', full.get('Content', ''))
        add(t, layer, name, 'jwt_key_names_read', sorted(set(keys)))
    add(t, layer, name, 'jwt_enabled (jwt-recv present)', bool(jr))
    dicts = fastly('dictionary', 'list', '--service-id', sid, '--version', str(v)) or []
    add(t, layer, name, 'dictionaries', sorted(d['Name'] for d in dicts))
    for d in dicts:
        did = d.get('DictionaryID') or d.get('ID') or d.get('id')
        items = fastly('dictionary-entry', 'list', '--service-id', sid, '--dictionary-id', did) or []
        kv = {(i.get('ItemKey') or i.get('item_key')): (i.get('ItemValue') or i.get('item_value')) for i in items}
        if d['Name'] in ('token_config', 'geo_config'):
            for k, val in sorted(kv.items()):
                add(t, layer, name, f"{d['Name']}.{k}", val)
            if not kv:
                add(t, layer, name, f"{d['Name']}.<empty>", '')
        elif d['Name'] == 'jwt_keys':
            add(t, layer, name, 'jwt_keys (names)', sorted(kv) or '<empty>')
            if WITH_SECRETS:
                for k in sorted(kv):
                    add(t, layer, name, f'SECRET jwt_keys.{k}', kv[k] if kv[k] is not None else '<write-only>')
        else:
            add(t, layer, name, f"{d['Name']} (entries)", len(kv))
    acls = fastly('acl', 'list', '--service-id', sid, '--version', str(v)) or []
    add(t, layer, name, 'acls', sorted(a['Name'] for a in acls))
    logs = []
    for kind_ in ('https', 's3', 'kinesis', 'newrelic', 'datadog', 'bigquery'):
        try:
            logs += [f"{kind_}:{l.get('Name')}" for l in (fastly('logging', kind_, 'list', '--service-id', sid, '--version', str(v)) or [])]
        except Exception:
            pass
    add(t, layer, name, 'logging', logs or 'none')

def lj(txt, where, t, layer, name):
    """Lenient JSON: tolerate trailing commas, record the defect instead of failing."""
    if not txt:
        return {}
    try:
        return json.loads(txt)
    except ValueError:
        fixed = re.sub(r',(\s*[}\]])', r'\1', txt)
        try:
            v = json.loads(fixed)
            add(t, layer, name, f'store_defect[{where}]', 'invalid JSON (trailing comma), read leniently')
            return v
        except ValueError as e:
            add(t, layer, name, f'store_defect[{where}]', f'invalid JSON: {e}')
            return {}

def sr_store(t, layer, name):
    m = re.match(r'stream-router-([a-z0-9]+)-([a-z]+)$', name)
    if not m:
        return
    cust, typ = m.groups()
    store_name = f'stream_router_{cust}_{ENV}_{typ}_config'
    store_id = stores.get(store_name)
    add(t, layer, name, 'config_store', f'{store_name} ({store_id})')
    if not store_id:
        return
    rows = fastly('config-store-entry', 'list', '--store-id', store_id) or []
    st = {(r.get('ItemKey') or r.get('item_key')): (r.get('ItemValue') or r.get('item_value')) for r in rows}
    cfg = lj(st.get(f'cfg:{typ}'), f'cfg:{typ}', t, layer, name)
    tc = cfg.get('tokensConfig') or {}
    add(t, layer, name, 'tokens.mode', tc.get('mode'))
    add(t, layer, name, 'tokens.sources', [f"{s.get('id')}:{s.get('format')}:{s.get('algo')}:{(s.get('extract') or {}).get('from')}={(s.get('extract') or {}).get('name')}"
                                           f"{'' if s.get('enabled', True) else ' (disabled)'}" for s in tc.get('sources') or []] or 'none')
    sc = cfg.get('sidConfigs') or {}
    add(t, layer, name, 'sidConfigs', [f"{k}:{v.get('mode') or v.get('placement')}:{v.get('format')}:ttl={v.get('ttl')}" for k, v in sc.items()] or 'none')
    add(t, layer, name, 'queryParamSets', sorted((cfg.get('queryParamSets') or {}).keys()) or 'none')
    add(t, layer, name, 'blacklists', sorted((cfg.get('blacklists') or {}).keys()) or 'none')
    for pool, p in (cfg.get('cdnPools') or {}).items():
        add(t, layer, name, f'cdnPool[{pool}].hosts', [f"{h.get('cdnHost')}={h.get('weight')}" for h in p.get('hosts') or []])
        add(t, layer, name, f'cdnPool[{pool}].legacyHosts', [f"{h.get('cdnHost')}={h.get('weight')}" for h in p.get('legacyHosts') or []])
    hosts = lj(st.get('cfg:cdnHosts'), 'cfg:cdnHosts', t, layer, name)
    for hid, h in hosts.items():
        extra = {k: v for k, v in h.items() if k not in ('host',)}
        add(t, layer, name, f'cdnHost[{hid}]', ' '.join([str(h.get('host'))] + [f'{k}={v}' for k, v in sorted(extra.items())]))
    routing = lj(st.get(f'routing:{typ}'), f'routing:{typ}', t, layer, name)
    for rn, r in (routing.get('routings') or {}).items():
        use = r.get('use') or r
        add(t, layer, name, f'routing[{rn}]', {k: v for k, v in {**r, **use}.items() if k != 'use'})
    add(t, layer, name, 'routing.matchOrder', routing.get('matchOrder'))

with cf.ThreadPoolExecutor(6) as ex:
    for f in [ex.submit(fastly_service, s) for s in services
              if s['Name'].startswith(('stream-router', 'video-edge', 'video-legacy-edge', 'video-protected-edge',
                                                      'video-protected-legacy-edge'))]:
        try:
            f.result()
        except Exception as e:
            print('fastly error:', e, file=sys.stderr)

# ---------- CloudFront edges ----------
ACCOUNTS = {f'rtlde-{ENV}': 'rtlde', f'videoland-{ENV}': 'videoland', f'6cloud-{ENV}': 'rtlmutu'}

def aws(profile, *args, region=None):
    return jrun(['aws', '--profile', profile, *(['--region', region] if region else []), *args, '--output', 'json'])

def cf_tenant(account, aliases):
    a = ','.join(aliases)
    for c in ('m6web', 'rtlhu', 'rtlb2b', 'rtlnl'):
        if c in a:
            return f'{account}/{c}'
    return f'{account}/{account}'

def kvs_read(profile, arn):
    try:
        keys = json.loads(run(['aws', '--region', 'us-east-1', 'cloudfront-keyvaluestore', 'list-keys', '--kvs-arn', arn,
                               '--max-results', '50', '--output', 'json'], env=regional_env(profile)))
        return {i['Key']: i['Value'] for i in keys.get('Items', [])}
    except Exception as e:
        return {'__error__': str(e)[:80]}

def cf_account(profile):
    account = ACCOUNTS[profile]
    names = {}
    for kind in ('cache', 'origin-request', 'response-headers'):
        lst = aws(profile, 'cloudfront', f'list-{kind}-policies')
        key = {'cache': 'CachePolicyList', 'origin-request': 'OriginRequestPolicyList', 'response-headers': 'ResponseHeadersPolicyList'}[kind]
        for it in lst[key].get('Items', []):
            pol = it.get('CachePolicy') or it.get('OriginRequestPolicy') or it.get('ResponseHeadersPolicy')
            cfgk = [k for k in pol if k.endswith('Config')][0]
            names[pol['Id']] = pol[cfgk]['Name']
    items = aws(profile, 'cloudfront', 'list-distributions')['DistributionList'].get('Items', [])
    edges = [d for d in items if any(re.search(r'(^|-)(edge|middle)-cf', a) for a in d.get('Aliases', {}).get('Items', []))
             and not SKIP.search(','.join(d.get('Aliases', {}).get('Items', [])))]
    fn_kvs = {}
    for d in edges:
        did = d['Id']; aliases = d['Aliases']['Items']
        edge_alias = next(a for a in aliases if re.search(r'(edge|middle)-cf', a))
        t = cf_tenant(account, aliases); layer = 'cloudfront edge' if 'edge-cf' in edge_alias else 'cloudfront middle'
        cfgd = aws(profile, 'cloudfront', 'get-distribution-config', '--id', did)['DistributionConfig']
        add(t, layer, edge_alias, 'distribution_id', did)
        add(t, layer, edge_alias, 'aliases', aliases)
        add(t, layer, edge_alias, 'status / enabled', f"{d['Status']} / {cfgd['Enabled']}")
        add(t, layer, edge_alias, 'price_class', cfgd.get('PriceClass'))
        add(t, layer, edge_alias, 'http_version / ipv6', f"{cfgd.get('HttpVersion')} / {cfgd.get('IsIPV6Enabled')}")
        add(t, layer, edge_alias, 'min_tls', cfgd.get('ViewerCertificate', {}).get('MinimumProtocolVersion'))
        add(t, layer, edge_alias, 'waf', cfgd.get('WebACLId') or 'none')
        lg = cfgd.get('Logging', {})
        add(t, layer, edge_alias, 'logging', f"{lg.get('Bucket')}/{lg.get('Prefix')}" if lg.get('Enabled') else 'off')
        for o in cfgd['Origins'].get('Items', []):
            hdrs = [h['HeaderName'] for h in (o.get('CustomHeaders') or {}).get('Items', [])]
            if WITH_SECRETS:
                for h in (o.get('CustomHeaders') or {}).get('Items', []):
                    add(t, layer, edge_alias, f"SECRET origin[{o['Id']}].{h['HeaderName']}", h['HeaderValue'])
            add(t, layer, edge_alias, f"origin[{o['Id']}]", f"{o['DomainName']}{o.get('OriginPath') or ''}"
                f"{' headers=' + '+'.join(hdrs) if hdrs else ''}"
                f"{' shield=' + o['OriginShield']['OriginShieldRegion'] if (o.get('OriginShield') or {}).get('Enabled') else ''}")
        behaviors = [('(default)', cfgd['DefaultCacheBehavior'])] + [(b['PathPattern'], b) for b in cfgd.get('CacheBehaviors', {}).get('Items', [])]
        for i, (pat, b) in enumerate(behaviors):
            fns = [x['FunctionARN'].split('/')[-1] + '@' + x['EventType'] for x in (b.get('FunctionAssociations') or {}).get('Items', [])]
            lam = [x['LambdaFunctionARN'].split(':function:')[-1] + '@' + x['EventType'] for x in (b.get('LambdaFunctionAssociations') or {}).get('Items', [])]
            desc = {'origin': b.get('TargetOriginId'),
                    'cache': names.get(b.get('CachePolicyId'), b.get('CachePolicyId') or 'legacy forwarded_values'),
                    'origin_request': names.get(b.get('OriginRequestPolicyId'), b.get('OriginRequestPolicyId') or 'none'),
                    'response_headers': names.get(b.get('ResponseHeadersPolicyId'), b.get('ResponseHeadersPolicyId') or 'none'),
                    'function': fns or 'none', 'lambda': lam or 'none', 'viewer': b.get('ViewerProtocolPolicy')}
            add(t, layer, edge_alias, f'behavior[{i}] {pat}', desc)
            for x in (b.get('FunctionAssociations') or {}).get('Items', []):
                fn_kvs.setdefault(x['FunctionARN'].split('/')[-1], set()).add((t, layer, edge_alias))
    for fn, users in fn_kvs.items():
        try:
            desc = aws(profile, 'cloudfront', 'describe-function', '--name', fn, '--stage', 'LIVE')
            arns = [k['KeyValueStoreARN'] for k in desc['FunctionSummary']['FunctionConfig'].get('KeyValueStoreAssociations', {}).get('Items', [])]
            published = desc['FunctionSummary']['FunctionMetadata'].get('LastModifiedTime')
        except Exception as e:
            arns, published = [], f'error {e}'
        kv = kvs_read(profile, arns[0]) if arns else {}
        for t, layer, edge_alias in users:
            add(t, layer, edge_alias, 'function.published', published)
            if '__error__' in kv:
                add(t, layer, edge_alias, 'kvs', f"not readable ({kv['__error__']})")
                continue
            try:
                tcfg = json.loads(kv.get('token_config', '{}') or '{}')
            except ValueError:
                tcfg = {}
            add(t, layer, edge_alias, 'kvs.token_config.enabled', tcfg.get('enabled'))
            add(t, layer, edge_alias, 'kvs.token_config.tokens', tcfg.get('tokens'))
            for k in ('geo_filter_enabled', 'whitelist_countries', 'blacklist_countries', 'redirection_enabled', 'debug_enabled'):
                add(t, layer, edge_alias, f'kvs.{k}', kv.get(k, '<absent>'))
            add(t, layer, edge_alias, 'kvs.sid_keys (names)', sorted(k for k in kv if k.startswith('sid_key')) or '<none>')
            if WITH_SECRETS:
                for k in sorted(k for k in kv if k.startswith('sid_key')):
                    add(t, layer, edge_alias, f'SECRET kvs.{k}', kv[k])
            add(t, layer, edge_alias, 'kvs.bans (bl_* count)', sum(1 for k in kv if k.startswith('bl_')))

def sm_secrets(profile):
    for region in ('eu-west-1', 'eu-central-1'):
        lst = aws(profile, 'secretsmanager', 'list-secrets', '--filters', 'Key=name,Values=cdn-video/sid-key', region=region)
        for sec in lst.get('SecretList', []):
            t = ACCOUNTS[profile] + '/' + sec['Name'].split('-')[-2]
            add(t, 'secrets manager', sec['Name'], 'region / rotation', f"{region} / {sec.get('RotationEnabled', False)}")
            add(t, 'secrets manager', sec['Name'], 'last_changed', sec.get('LastChangedDate'))
            rr = sec.get('RotationRules', {})
            add(t, 'secrets manager', sec['Name'], 'rotation_lambda', sec.get('RotationLambdaARN', ''))
            add(t, 'secrets manager', sec['Name'], 'rotation_schedule', rr.get('ScheduleExpression') or (f"{rr['AutomaticallyAfterDays']}d" if 'AutomaticallyAfterDays' in rr else ''))
            if WITH_SECRETS:
                v = aws(profile, 'secretsmanager', 'get-secret-value', '--secret-id', sec['ARN'], region=region)
                add(t, 'secrets manager', sec['Name'], 'SECRET value', v.get('SecretString'))

for p in ACCOUNTS:
    try:
        sm_secrets(p)
    except Exception as e:
        print('secrets manager error', p, e, file=sys.stderr)
    try:
        cf_account(p)
    except Exception as e:
        print('cloudfront error', p, e, file=sys.stderr)

with open(OUT, 'w') as f:
    f.write('tenant\tenv\tlayer\tdistribution\tparameter\tvalue\n')
    for r in sorted(ROWS, key=lambda r: (r[0], r[2], r[3], r[4])):
        if not any(SKIP.search(x) for x in r):
            f.write('\t'.join(r) + '\n')
print(len(ROWS), 'rows ->', OUT)
