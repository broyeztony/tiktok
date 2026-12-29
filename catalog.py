"""`tiktok inventory refresh` (its last step): delivery-catalog.json generated from the cdn-video distribution inventory.

The inventory (`tiktok inventory refresh`) lists every deployed Stream Router, proxylegacy, Fastly edge and
CloudFront edge, staging and prod. Each (tenant, type, env) with a Stream Router and both nominal edges becomes
a profile; so does its protected-edge-* pair, as <tenant>-<env>-<type>-protected (tier: protected,
the same Stream Router, middle and legacy edges). Its ids and hostnames (the CloudFront middle's included) come from the inventory and replace the
catalogue's. Kept from the catalogue: what a human chose (name, presets, material).
"""
import csv
import json
import os
import re

# AWS layout per inventory tenant prefix and env: (account, aws profile, bff-go environment)
ACCOUNTS = {
    ('rtlmutu', 'staging'): ('311275790335', '6cloud-staging', 'rtlmutu-staging'),
    ('rtlde', 'staging'): ('374115518324', 'rtlde-staging', 'rtlde-staging'),
    ('videoland', 'staging'): ('300377511235', 'videoland-staging', 'videoland-staging'),
    ('rtlmutu', 'prod'): ('283504130005', '6cloud-prod', 'rtlmutu-prod'),
    ('rtlde', 'prod'): ('081993058424', 'rtlde-prod', 'rtlde-prod'),
    ('videoland', 'prod'): ('591830280611', 'videoland-prod', 'videoland-prod'),
}
NAMES = {'m6web': 'M6 web', 'rtlhu': 'RTL HU', 'rtlde': 'RTL DE', 'rtlb2b': 'RTL DE B2B', 'rtlnl': 'Videoland'}
DERIVED = ('account', 'aws_profile', 'bff_environment', 'fastly_service', 'fastly_token_env', 'proxylegacy_service',
           'legacy_fastly_service', 'stream_router_store', 'cloudfront_edge', 'legacy_cloudfront_edge', 'service',
           'request_hosts', 'entry_points', 'hosts', 'legacy_hosts', 'cloudfront_middle', 'tier')
KIND = {'stream-router (compute)': 'sr', 'stream-router proxylegacy (vcl)': 'proxylegacy',
        'fastly edge (vcl)': 'fastly', 'cloudfront edge': 'cloudfront', 'cloudfront middle': 'middle'}


def _rows(path):
    with open(path, newline='') as f:
        return list(csv.DictReader(f, delimiter='\t'))


def _hosts(text):
    return [h.strip() for h in (text or '').split(',') if h.strip() and not h.strip().endswith('.edgecompute.app')]


def profiles(inventory, env):
    """{(tenant, type, tier): catalogue fields} of one environment of the inventory (no material); tier is None
    for the nominal edges, 'protected' for the protected-edge-* pair."""
    groups, middles, protected = {}, {}, {}
    for r in _rows(os.path.join(inventory, f'overview_{env}.tsv')):
        kind = KIND.get(r['kind'])
        if kind and 'protected' not in r['distribution']:  # protected-edge-* copies sit next to the edge, never replace it
            groups.setdefault((r['tenant'], r['service']), {})[(r['tier'], kind)] = r
        elif kind in ('fastly', 'cloudfront'):          # protected-edge-* and protected-legacy-edge-* pairs
            role = 'legacy_' + kind if 'protected-legacy' in r['distribution'] else kind
            protected.setdefault((r['tenant'], r['service']), {})[role] = r
        if kind == 'middle':
            middles.update((h, r['id']) for h in _hosts(r['hostnames']))
    stores = {(r['tenant'], r['service']): re.search(r'\((\w+)\)', r['config_store'] or '')
              for r in _rows(os.path.join(inventory, env, 'stream-router.tsv'))}
    out = {}
    for (group, service), rows in sorted(groups.items()):
        sr, fastly, cloudfront = (rows.get(('nominal', k)) for k in ('sr', 'fastly', 'cloudfront'))
        if not (sr and fastly and cloudfront):
            continue                                     # no edge to trace (rtlb2b prod, rtlhu staging live)
        prefix, tenant = group.split('/')
        account, aws_profile, bff = ACCOUNTS[prefix, env]
        sr_hosts = _hosts(sr['hostnames'])
        entry = next(h for h in sr_hosts if not h.startswith('legacy-'))
        cf_host = cloudfront['distribution']
        fastly_host = _hosts(fastly['hostnames'])[0]
        middle = re.search(r'host=(middle-[\w.-]+)', fastly['to_origin'] or '')
        legacy = {k: rows.get(('legacy', k)) for k in ('proxylegacy', 'fastly', 'cloudfront')}
        store = stores.get((group, service))
        fields = {
            'tenant': tenant, 'env': env, 'account': account, 'aws_profile': aws_profile, 'bff_environment': bff,
            'fastly_service': fastly['id'], 'stream_router_store': store.group(1) if store else None,
            'cloudfront_edge': cloudfront['id'], 'service': service,
            'request_hosts': [entry, cf_host, fastly_host],
            'entry_points': {**{h: 'direct' for h in sr_hosts},
                             **{h: 'proxylegacy' for h in _hosts((legacy['proxylegacy'] or {}).get('hostnames'))}},
            'hosts': {'fastly': fastly_host, 'cloudfront': cf_host, 'middle': middle.group(1) if middle else None},
        }
        if middle and middle.group(1) in middles:       # the middle the nominal Fastly edge goes to
            fields['cloudfront_middle'] = middles[middle.group(1)]
        if env == 'prod':
            fields['fastly_token_env'] = 'FASTLY_API_KEY_PROD'
        for key, kind in (('proxylegacy_service', 'proxylegacy'), ('legacy_fastly_service', 'fastly'),
                          ('legacy_cloudfront_edge', 'cloudfront')):
            if legacy[kind]:
                fields[key] = legacy[kind]['id']
        if legacy['fastly'] and legacy['cloudfront']:     # the edges SR's legacyHosts redirect to, simulated too
            fields['legacy_hosts'] = {'fastly': _hosts(legacy['fastly']['hostnames'])[0],
                                      'cloudfront': legacy['cloudfront']['distribution']}
        out[tenant, service, None] = fields
        pair = protected.get((group, service), {})
        if pair.get('fastly') and pair.get('cloudfront'):  # the edges the Stream Router would route to instead
            pf, pc = _hosts(pair['fastly']['hostnames'])[0], pair['cloudfront']['distribution']
            prot = dict(fields, tier='protected', fastly_service=pair['fastly']['id'], cloudfront_edge=pair['cloudfront']['id'],
                        request_hosts=[entry, pc, pf], hosts=dict(fields['hosts'], fastly=pf, cloudfront=pc))
            if pair.get('legacy_fastly') and pair.get('legacy_cloudfront'):   # legacyHosts' protected twins
                prot.update(legacy_fastly_service=pair['legacy_fastly']['id'],
                            legacy_cloudfront_edge=pair['legacy_cloudfront']['id'],
                            legacy_hosts={'fastly': _hosts(pair['legacy_fastly']['hostnames'])[0],
                                          'cloudfront': pair['legacy_cloudfront']['distribution']})
            out[tenant, service, 'protected'] = prot
    return out


def sync(catalog, inventory, envs=('staging', 'prod')):
    """(the new catalogue, [change lines]). Profiles match on (tenant, type, env, tier); a new one is named
    <tenant>-<env>-<type>[-protected]; a new protected one takes the material of its nominal profile."""
    current = catalog['profiles']
    index = {(e['tenant'], e['service'], e.get('env', 'staging'), e.get('tier')): k for k, e in current.items()}
    out, changes = dict(current), []
    for env in envs:
        if not os.path.exists(os.path.join(inventory, f'overview_{env}.tsv')):
            changes.append(f'{env}: no inventory (tiktok inventory refresh --{env}), profiles kept as they are')
            continue
        for (tenant, service, tier), fields in profiles(inventory, env).items():
            key = index.get((tenant, service, env, tier)) or f'{tenant}-{env}-{service}' + (f'-{tier}' if tier else '')
            old = current.get(key)
            nominal = current.get(index.get((tenant, service, env, None)), {})
            entry = dict(old or {'name': f'{NAMES.get(tenant, tenant)} {env} {"VoD" if service == "vod" else service}'
                                         + (f' {tier}' if tier else ''),
                                 'presets': [], **({'material': nominal['material']} if tier and nominal.get('material') else {})})
            if old and 'proxylegacy' not in fields['entry_points'].values():
                # versionless domains of a proxylegacy service are not in the inventory (m6web staging VoD)
                fields['entry_points'].update({h: r for h, r in old.get('entry_points', {}).items() if r == 'proxylegacy'})
            entry.update(fields)
            if old is None:
                changes.append(f'+ {key}' + ('' if entry.get('cloudfront_middle') else
                                             ' (no CloudFront middle in the inventory: set cloudfront_middle by hand)'))
            else:
                changes += [f'~ {key}.{k}: {old.get(k)} -> {entry.get(k)}' for k in DERIVED if old.get(k) != entry.get(k)]
            out[key] = entry
    return {**catalog, 'profiles': out}, changes
