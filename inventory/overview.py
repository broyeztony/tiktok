#!/usr/bin/env python3
"""One row per distribution, same columns for every layer: what a test plan has to combine."""
import csv, json, os, re, subprocess, sys
ENV = os.environ.get('INVENTORY_ENV', 'staging')
# Terraform config of the CloudFront middles (feat/vod-edge-parity), used only when a KVS cannot be read
CFG = {}
for ws in (f'rtlmutu-{ENV}', f'rtlde-{ENV}', f'rtlde-rtlb2b-{ENV}', f'videoland-{ENV}'):
    try:
        js = json.loads(subprocess.run(['git', '-C', sys.argv[3], 'show', f'origin/feat/vod-edge-parity:.cloud/terraform/60_cloudfront/json/{ws}.json'],
                                       capture_output=True, text=True).stdout)
        for e in js:
            if e.get('enable_edge'):
                a = (e.get('alias_override') or e.get('alias'))[0]
                CFG[a.replace('middle', 'edge')] = e
    except ValueError:
        pass
rows = list(csv.DictReader(open(sys.argv[1]), delimiter='\t'))
recs = {}
for r in rows:
    recs.setdefault((r['tenant'], r['env'], r['layer'], r['distribution']), {})[r['parameter']] = r['value']

def cust_behavior(rec):
    """The CloudFront behavior serving the customer's content (live /out/v1/<c>/ or VoD <c>/)."""
    for p, v in rec.items():
        m = re.match(r'behavior\[(\d+)\] (.*)', p)
        if m and m.group(2) not in ('(default)', '/csm/*') and ('out/v1' in m.group(2) or re.search(r'\*?/?[a-z0-9]+/\*$', m.group(2))):
            return m.group(2), json.loads(v)
    return None, {}

def pool_key(p):
    m = re.match(r'cdnPool\[([^\]]+)\]\.(.*)', p)
    return f'{m.group(1)}.{m.group(2)}' if m else p

# SID secret per tenant/customer; m6 VoD (/m6web/) is signed with the 6play keys
SID_CUSTOMER = {'m6web': '6play'}
SECRETS = {}
for (t, env, layer, d), rec in recs.items():
    if layer == 'secrets manager':
        region, rot = rec.get('region / rotation', '? / ?').split(' / ')
        lam = rec.get('rotation_lambda', '')
        sched = rec.get('rotation_schedule', '')
        rotation = f"{lam.split(':')[-1]} ({lam.split(':')[3]}, every {sched})" if rot == 'True' and lam else 'rotation off'
        SECRETS[(t, env)] = f'{d} ({region}) · {rotation}'

def secret_manager(t, env):
    tenant, cust = t.split('/')
    return SECRETS.get((f'{tenant}/{SID_CUSTOMER.get(cust, cust)}', env), 'none')

# Token chain: SR input validation -> SR SID output (per cdnHost) -> edge validation
def hosts_of(v):
    return [h.strip() for h in (v or '').split(',') if h.strip()]

def sr_input(rec):
    mode, src = rec.get('tokens.mode', ''), rec.get('tokens.sources', 'none')
    return 'yes' if mode in ('strict', 'optional') and src != 'none' else 'no'

SR = {}     # SR domain -> compute rec
recs_by_d = {d: rec for (_, _, layer, d), rec in recs.items() if layer == 'stream-router (compute)'}
SR_TO = {}  # edge hostname -> [(sr distribution, sid output)]
for (t, env, layer, d), rec in recs.items():
    if layer == 'stream-router (compute)':
        for h in hosts_of(rec.get('domains')):
            SR[h] = rec
        for p, v in rec.items():
            if p.startswith('cdnHost['):
                host, sid = v.split(' ')[0], re.search(r' sid=(\S+)', v)
                out_sid = 'yes' if sid else 'no'
                SR_TO.setdefault(host, []).append((d, p[8:-1], out_sid, sr_input(rec)))

def merge(vals):
    """yes / no / partial (some cdnHosts sign a SID, others not)"""
    vals = set(vals)
    return vals.pop() if len(vals) == 1 else 'partial'

def chain(rec, layer):
    if layer == 'stream-router (compute)':
        return sr_input(rec), merge(o for hs in SR_TO.values() for (d, _, o, _) in hs if d == rec['_d']) or 'no'
    if layer == 'stream-router proxylegacy (vcl)':
        if rec.get('status') == 'no active version':
            return 'inactive', 'inactive'
        back = re.search(r'host=(\S+)', rec.get('backends', ''))
        sr = SR.get(back.group(1)) if back else None
        if not sr:
            return 'no SR', 'no SR'
        return sr_input(sr), merge(o for hs in SR_TO.values() for (d, _, o, _) in hs if SR.get(back.group(1)) is recs_by_d.get(d))
    srs = [x for h in hosts_of(rec.get('aliases') or rec.get('domains')) for x in SR_TO.get(h, [])]
    if not srs:
        return 'no SR', 'no SR'
    return merge(i for _, _, _, i in srs), merge(o for _, _, o, _ in srs)

def onoff(v):
    v = str(v).lower()
    return 'yes' if v == 'true' or v.startswith('unset') else 'no' if v.startswith('false') else '?'

out = []
for (t, env, layer, d), rec in sorted(recs.items()):
    rec['_d'] = d
    if layer == 'secrets manager':
        continue
    svc = 'vod' if 'vod' in d else 'live'
    tier = 'protected' if 'protected' in d else 'legacy' if 'legacy' in d else 'nominal'
    row = dict(tenant=t, service=svc, tier=tier, legacy='yes' if 'legacy' in d else 'no', kind=layer, distribution=d)  # tier hides legacy on protected-legacy-*
    row['secret_manager'] = secret_manager(t, env)
    if layer in ('cloudfront edge', 'cloudfront middle'):
        pat, b = cust_behavior(rec)
        fn = b.get('function', 'none')
        row.update(id=rec.get('distribution_id'), hostnames=rec.get('aliases'),
                   customer_match=pat or '(none)', validation_code=('edge function' if fn != 'none' else 'none'),
                   validation_enabled=(rec['kvs.token_config.enabled'] if 'kvs.token_config.enabled' in rec else 'n/a' if fn == 'none'
                                       else 'KVS unreadable; config: %s' % (CFG.get(re.sub(r'^legacy-', '', d).split(f'.{ENV}')[0], {}).get('token_config') or {}).get('enabled', 'false (default)')),
                   sid_keys=rec.get('kvs.sid_keys (names)', ''), geo_code=('edge function' if fn != 'none' else 'none'),
                   geo_enabled=rec.get('kvs.geo_filter_enabled', ''), ban_code=('edge function (bl_* in KVS)' if fn != 'none' else 'none'),
                   cache_policy=b.get('cache', ''), origin_request_policy=b.get('origin_request', ''),
                   to_origin=b.get('origin', ''), manifest_lambda=b.get('lambda', ''))
    elif layer == 'fastly edge (vcl)':
        sn = rec.get('snippets', '')
        jwt = 'jwt-recv' in sn
        row.update(id=rec.get('service_id'), hostnames=rec.get('domains'),
                   customer_match=rec.get('jwt_protected_path', '(no jwt-recv)'),
                   validation_code=('jwt-recv' if jwt else 'none'),
                   validation_enabled=rec.get('token_config.enabled', 'n/a' if not jwt else 'unset (absent = on)'),
                   sid_keys=rec.get('jwt_keys (names)', ''), geo_code=('recv-geoblock' if 'recv-geoblock' in sn else 'none'),
                   geo_enabled=rec.get('geo_config.geo_filter_enabled', ''), ban_code=('ban-recv' if 'ban-recv' in sn else 'none'),
                   cache_policy='VCL (recv-init filters token)' if 'recv-init' in sn else 'VCL', origin_request_policy='',
                   to_origin=rec.get('backends', ''), manifest_lambda='')
    else:
        row.update(id=rec.get('service_id'), hostnames=rec.get('domains'),
                   sr_tokens_mode=rec.get('tokens.mode', ''), sr_token_sources=rec.get('tokens.sources', ''),
                   sr_sid_configs=rec.get('sidConfigs', ''), sr_query_param_sets=rec.get('queryParamSets', ''),
                   sr_routings='; '.join(f"{p[8:-1]}: {v}" for p, v in rec.items() if p.startswith('routing[')),
                   sr_pools='; '.join(pool_key(p) + '=' + v for p, v in rec.items() if p.startswith('cdnPool[')),
                   sr_hard_fallback='; '.join(v for p, v in rec.items() if p.startswith('hard_fallback[')),
                   to_origin=rec.get('backends', '') if 'proxylegacy' in layer else '')
    row['upstream_sr_input_validation'], row['upstream_sr_sid_output'] = chain(rec, layer)
    if layer in ('cloudfront edge', 'cloudfront middle', 'fastly edge (vcl)'):
        row['edge_validation_code'] = 'no' if row['validation_code'] == 'none' else 'yes'
        row['edge_validation_enabled'] = onoff(row['validation_enabled']) if row['validation_code'] != 'none' else 'no'
    else:
        row['edge_validation_enabled'] = row['edge_validation_code'] = '-'
    out.append(row)
cols = ['tenant', 'service', 'tier', 'legacy', 'kind', 'distribution', 'id', 'hostnames', 'customer_match', 'upstream_sr_input_validation',
        'upstream_sr_sid_output', 'edge_validation_enabled', 'edge_validation_code', 'secret_manager', 'geo_code', 'geo_enabled', 'ban_code', 'cache_policy', 'origin_request_policy',
        'to_origin', 'manifest_lambda', 'sr_tokens_mode', 'sr_token_sources', 'sr_sid_configs', 'sr_query_param_sets',
        'sr_routings', 'sr_pools', 'sr_hard_fallback']
with open(sys.argv[2], 'w') as f:
    w = csv.DictWriter(f, cols, delimiter='\t', lineterminator='\n', extrasaction='ignore')
    w.writeheader(); w.writerows(out)
print(len(out), 'rows ->', sys.argv[2])
