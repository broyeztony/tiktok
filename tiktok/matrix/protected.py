"""The pools aspect: the canary Stream Router config written into a bundle, one value per side of the split.

The protected-edge-* and protected-legacy-edge-* pairs are deployed (cdn-video #290); no Stream Router routes to
them yet. The canary config (cdn-video .knowledge/plan-canary-protected-edges-videoland-prod.md, phases 2-6, with
the BFF minting srtokens): each cdnHost on a nominal or legacy edge gets a protected twin with SID `sid-protected`,
and tokensConfig validates the BFF's ?srtoken (strict). The rendezvous hash puts a viewer on one side, so each
side is one value of the pools aspect:
  pools=protected     (1 %)   the -protected profile, every hosts and legacyHosts member moved to its twin
  pools=twins_unused  (99 %)  the nominal profile, the twins declared but no pool on them
The edges' validation switch stays an Axis (edge_switch), the srtoken mode too (sr_mode).
Keys: the Stream Router secret store cannot be read back. It signs the SID with the key the protected edges hold
(autoconfig.edge_keys); the BFF and the Stream Router share a test srtoken key (the prod ones are not compared).
"""
import base64
import json
import os
import shutil

SID = 'sid-protected'
SID_CONFIG = {'format': 'jwt', 'mode': 'path', 'algo': 'HS256', 'keyRefs': ['sid_key_bedrock_v1', 'sid_key_bedrock_v2'], 'ttl': 28800}
# the m6web staging source (the only staging profile secured end to end), prod key name from 65_sync
TOKENS = {'mode': 'strict', 'sources': [{'id': 'bff', 'format': 'bff-jwt', 'algo': 'HS512', 'enabled': True,
                                         'extract': {'from': 'query', 'name': 'srtoken'}, 'keyRefs': ['front_auth_raw']}]}
ROLES = (('hosts', 'fastly'), ('hosts', 'cloudfront'), ('legacyHosts', 'legacy_fastly'), ('legacyHosts', 'legacy_cloudfront'))


def route(store, service, nominal, protected, move=True):
    """sr.json (key -> JSON text) with the canary config: protected twins in cdnHosts, tokensConfig, and (move) the
    pools on the twins. nominal and protected are {role: hostname}, roles fastly, cloudfront, legacy_fastly,
    legacy_cloudfront (a role missing on either side gets no twin)."""
    hosts, cfg = json.loads(store['cfg:cdnHosts']), json.loads(store[f'cfg:{service}'])
    twin = {'hosts': {}, 'legacyHosts': {}}
    for members, role in ROLES:
        if not (nominal.get(role) and protected.get(role)):
            continue
        for name, host in list(hosts.items()):
            if host.get('host') == nominal[role]:
                twin[members][name] = f'protected-{name}'
                hosts[f'protected-{name}'] = dict(host, host=protected[role], sid=SID)
    if move:
        for pool in (cfg.get('cdnPools') or {}).values():
            for members in twin:
                for member in pool.get(members) or []:
                    member['cdnHost'] = twin[members].get(member.get('cdnHost'), member.get('cdnHost'))
    cfg['sidConfigs'] = dict(cfg.get('sidConfigs') or {}, **{SID: SID_CONFIG})
    cfg['tokensConfig'] = TOKENS
    return dict(store, **{'cfg:cdnHosts': json.dumps(hosts), f'cfg:{service}': json.dumps(cfg)})


def roles(profile):
    """{role: hostname} of a catalogue profile or a loaded bundle."""
    legacy = profile.get('legacy_hosts') or {}
    return {'fastly': profile['hosts']['fastly'], 'cloudfront': profile['hosts']['cloudfront'],
            'legacy_fastly': legacy.get('fastly'), 'legacy_cloudfront': legacy.get('cloudfront')}


def _load(path):
    with open(path) as f:
        return json.load(f)


def _key():
    return base64.b64encode(os.urandom(64).replace(b'\0', b'\1')).decode()   # no NUL (keygen.ts), HS512 length


def build(tgt, nominal, protected, out_dir, move=True):
    """Writes the canary copy of a loaded bundle (ui.delivery.load_profile) to out_dir; returns its profile.json."""
    from tiktok import autoconfig
    from tiktok.ui import delivery
    from . import transplant
    src = os.path.dirname(tgt['sr_config'])
    # a rebuild keeps its test keys: a running engine's SR still holds them, and the minter reads the new file
    kept = os.path.join(out_dir, 'secrets.json')
    previous = _load(kept) if os.path.exists(kept) else {}
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    shutil.copytree(src, out_dir)
    os.chmod(out_dir, 0o700)
    store = route(_load(tgt['sr_config']), tgt['service'], nominal, protected, move)
    transplant._write(os.path.join(out_dir, 'sr.json'), store)
    profile = _load(os.path.join(src, 'profile.json'))
    refs, front, limits = delivery.signing_plan(json.loads(store[f'cfg:{tgt["service"]}']), json.loads(store['cfg:cdnHosts']))
    limits = list(profile.get('limits') or []) + limits
    with open(tgt['vcl']) as f:
        found = autoconfig.edge_keys(out_dir, f.read(), set(SID_CONFIG['keyRefs']), limits)
    generated = sorted(set(SID_CONFIG['keyRefs']) - set(found))
    if move:
        limits += [f'no protected edge holds {ref}: the Stream Router signs with a generated key' for ref in generated]
    secrets = dict(_load(tgt['secret_store']) if tgt.get('secret_store') else {}, **found)
    secrets.update({ref: previous.get(ref) or _key() for ref in generated + sorted(refs - set(found) - set(SID_CONFIG['keyRefs']))})
    secrets['frontauth'] = secrets[front]
    limits.append(f'srtoken key {front}: a test key shared by the BFF minter and the Stream Router (prod keys not compared)')
    transplant._write(os.path.join(out_dir, 'secrets.json'), secrets)
    profile.update(name=f'{profile["name"]}, canary config' + ('' if move else ' (pools on the nominal edges)'),
                   secret_store='secrets.json', token_mode='bff-kvs', generated_keys=generated, limits=limits,
                   canary={'sid': SID, 'sid_config': SID_CONFIG, 'tokens': TOKENS, 'pools_moved': move})
    path = os.path.join(out_dir, 'profile.json')
    transplant._write(path, profile)
    return path
