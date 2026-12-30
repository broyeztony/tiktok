"""The aspect config_from=staging: a prod bundle with the token-security items of a reference bundle applied.

`tiktok matrix gap` lists what a target lacks to be configured like a reference; this applies that list to a
copy of the target's bundle (prod deployed), so the matrix can say whether it is enough: a Combination the
reference passes and the transplant does not points at an item the list misses, or at a prod particularity
the staging config does not fit. Applied, per component:
  proxylegacy    the reference's recv snippets
  Stream Router  tokensConfig, sidConfigs; the SID each edge role issues; the reference's keys
  Fastly edge    the reference's snippets (missing or different) in the same subroutine by priority; its
                 tables and ACLs (jwt_keys with the reference's keys)
  CloudFront     the function associations of every behavior the target also has, the function code, its KVS
Kept from the target: everything else (hosts, pools, backends, origins, Lambda@Edge builds, other behaviors).
The keys are the reference's local copies: the transplant is a local bundle, never deployed.
"""
import copy
import json
import os
import re
import shutil

from . import gap

SECTION = re.compile(r'^sub (vcl_\w+) \{$', re.M)


def _write(path, value):
    with open(path, 'w') as f:
        json.dump(value, f, indent=2)
        f.write('\n')
    os.chmod(path, 0o600)


def _customer_swap(reference, target):
    """text -> text with the reference's path customer written as the target's (6play -> rtlde)."""
    a, b = gap.customer(reference), gap.customer(target)
    if not a or not b or a == b:
        return lambda text: text
    word = re.compile(rf'(?<![\w.]){re.escape(a)}(?![\w.])')
    return lambda text: word.sub(b, text)


# --- Stream Router -----------------------------------------------------------------------------------------

def stream_router(ref, tgt, store, secrets, ref_secrets):
    """Applies the reference's token config to the target store (in place); returns what the reference's keys
    must cover."""
    ref_store = {k: json.loads(v) for k, v in _load(ref['sr_config']).items()}
    service = tgt['service']
    cfg, ref_cfg = json.loads(store[f'cfg:{service}']), ref_store[f'cfg:{ref["service"]}']
    for key in ('tokensConfig', 'sidConfigs'):
        if key in ref_cfg:
            cfg[key] = copy.deepcopy(ref_cfg[key])
        else:
            cfg.pop(key, None)
    hosts = json.loads(store['cfg:cdnHosts'])
    pooled = lambda c: {h.get('cdnHost') for pool in (c.get('cdnPools') or {}).values()
                        for h in (pool.get('hosts') or []) + (pool.get('legacyHosts') or [])}
    issued = gap.sid_roles(ref, ref_store['cfg:cdnHosts'], pooled(ref_cfg))
    for name in pooled(cfg):
        if name in hosts:
            sids = sorted(issued.get(gap.role(tgt, hosts[name].get('host', '')), ()))
            # shortcut: one sidConfig per role (every reference so far); several would need the pool to choose
            hosts[name]['sid'] = sids[0] if sids else None
    store[f'cfg:{service}'], store['cfg:cdnHosts'] = json.dumps(cfg), json.dumps(hosts)
    secrets.update(ref_secrets)              # the edges get the reference's copies of the same keys


# --- Fastly ------------------------------------------------------------------------------------------------

def _blocks(vcl):
    """{name: (subroutine, priority, block text)} of the snippets of a VCL."""
    out = {}
    for m in gap.SNIPPET.finditer(vcl):
        subs = SECTION.findall(vcl, 0, m.start())
        out[gap.neutral(m[1])] = (subs[-1] if subs else None, int(m[2]), m[0])
    return out


def _insert(vcl, sub, priority, block):
    """vcl with block placed in sub, before its first snippet of a higher priority (Fastly's order)."""
    start = next(m.end() for m in SECTION.finditer(vcl) if m[1] == sub)
    end = vcl.index(f'\n#--FASTLY {sub[4:].upper()} END', start)
    for name, (s, p, text) in sorted(_blocks(vcl).items(), key=lambda kv: kv[1][1]):
        at = vcl.find(text, start, end + 1)
        if s == sub and p > priority and at >= 0:
            return vcl[:at] + block + '\n\n' + vcl[at:]
    return vcl[:end] + '\n' + block + '\n' + vcl[end:]


def _declarations(vcl):
    """{('table'|'acl', name): text} of a VCL's top-level tables and ACLs."""
    return {(m[1], m[2]): m[0] for m in re.finditer(r'^(table|acl) (\w+) \{.*?^\}', vcl, re.M | re.S)}


def fastly(ref_vcl, vcl, swap):
    ref_blocks, blocks = _blocks(ref_vcl), _blocks(vcl)
    for name, (sub, priority, text) in sorted(ref_blocks.items(), key=lambda kv: kv[1][1]):
        if name in blocks:
            if gap.neutral(blocks[name][2]) == gap.neutral(text):
                continue
            vcl = vcl.replace(blocks[name][2] + '\n', '', 1)
        vcl = _insert(vcl, sub, priority, swap(text))
    mine = _declarations(vcl)
    first_sub = SECTION.search(vcl).start()
    for key, text in _declarations(ref_vcl).items():
        if key in mine:
            vcl = vcl.replace(mine[key], text, 1)
        else:
            vcl = vcl[:first_sub] + text + '\n\n' + vcl[first_sub:]
            first_sub += len(text) + 2
    return vcl


# --- CloudFront --------------------------------------------------------------------------------------------

def _behaviors(dist):
    cfg = dist.get('DistributionConfig', dist)
    out = {'default': cfg['DefaultCacheBehavior']}
    out.update({b['PathPattern'].lstrip('*/'): b for b in (cfg.get('CacheBehaviors') or {}).get('Items', [])})
    return out


def cloudfront(ref_dir, out_dir, swap):
    """Applies the reference's functions to the target snapshot in out_dir; returns the behaviors it could not
    match (the reference has them, the target not)."""
    ref_dist, dist = _load(os.path.join(ref_dir, 'distribution.json')), _load(os.path.join(out_dir, 'distribution.json'))
    ref_snap, snap = _load(os.path.join(ref_dir, 'snapshot.json')), _load(os.path.join(out_dir, 'snapshot.json'))
    mine, unmatched = _behaviors(dist), []
    for key, b in _behaviors(ref_dist).items():
        target = mine.get(swap(key))
        if target is None:
            unmatched.append(key)
            continue
        # the function is named after the customer (…-middle-6play-edge-func), its code is not
        target['FunctionAssociations'] = json.loads(swap(json.dumps(b.get('FunctionAssociations') or {'Quantity': 0, 'Items': []})))
        if key != 'default':
            target['PathPattern'] = swap(b['PathPattern'])         # #290: *out/v1/… also matches /<sid>/out/v1/…
    used = {name: swap(name) for name in ref_snap.get('functions') or []}
    snap['functions'] = list(dict.fromkeys((snap.get('functions') or []) + list(used.values())))
    os.makedirs(os.path.join(out_dir, 'functions'), exist_ok=True)
    for name, mine_name in used.items():
        shutil.copy(os.path.join(ref_dir, 'functions', name + '.js'), os.path.join(out_dir, 'functions', mine_name + '.js'))
    stores = {arn: used[fn] for arn, fn in (ref_snap.get('stores') or {}).items() if fn in used}
    snap['stores'] = {**{a: f for a, f in (snap.get('stores') or {}).items() if f not in stores.values()}, **stores}
    os.makedirs(os.path.join(out_dir, 'kvs'), exist_ok=True)
    for arn in stores:
        shutil.copy(os.path.join(ref_dir, 'kvs', arn.rsplit('/', 1)[-1] + '.json'), os.path.join(out_dir, 'kvs'))
    _write(os.path.join(out_dir, 'distribution.json'), dist)
    _write(os.path.join(out_dir, 'snapshot.json'), snap)
    return unmatched


# --- the bundle --------------------------------------------------------------------------------------------

def _load(path):
    with open(path) as f:
        return json.load(f)


def build(ref, tgt, out_dir):
    """Writes the transplanted bundle of two loaded profiles (ui.delivery.load_profile) to out_dir; returns
    (profile.json path, the gap rows left after it: what could not be applied)."""
    from tiktok.ui import delivery
    src = os.path.dirname(tgt['sr_config'])
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    shutil.copytree(src, out_dir)
    os.chmod(out_dir, 0o700)
    swap = _customer_swap(ref, tgt)
    store, secrets = _load(tgt['sr_config']), _load(tgt['secret_store']) if tgt.get('secret_store') else {}
    stream_router(ref, tgt, store, secrets, _load(ref['secret_store']) if ref.get('secret_store') else {})
    _write(os.path.join(out_dir, 'sr.json'), store)
    _write(os.path.join(out_dir, 'secrets.json'), secrets)
    with open(ref['vcl']) as f, open(tgt['vcl']) as g:
        vcl = fastly(f.read(), g.read(), swap)
    with open(os.path.join(out_dir, 'edge.vcl'), 'w') as f:
        f.write(vcl)
    if ref.get('proxy_recv') and tgt.get('proxy_recv'):    # recv snippets only: no host, no backend in them
        shutil.copy(ref['proxy_recv'], os.path.join(out_dir, os.path.basename(tgt['proxy_recv'])))
    for hop in ('edge', 'middle'):
        cloudfront(ref[f'{hop}_snapshot'], os.path.join(out_dir, os.path.basename(tgt[f'{hop}_snapshot'])), swap)
    profile = _load(os.path.join(src, 'profile.json'))
    cfg = json.loads(store[f'cfg:{tgt["service"]}'])
    refs, front, limits = delivery.signing_plan(cfg, json.loads(store['cfg:cdnHosts']))
    if front:
        secrets['frontauth'] = secrets[front]
        _write(os.path.join(out_dir, 'secrets.json'), secrets)
    profile.update(name=f'{profile["name"]} configured like {ref["name"]}', secret_store='secrets.json',
                   token_mode='bff-kvs' if front else 'none', generated_keys=[], limits=limits,
                   transplant={'reference': ref['name'], 'target': profile['name']})
    path = os.path.join(out_dir, 'profile.json')
    _write(path, profile)
    left = [r for r in gap.compare(gap.facts(ref), gap.facts(delivery.load_profile(path))) if r[4] != 'extra']
    return path, left
