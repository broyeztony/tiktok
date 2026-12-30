"""`tiktok check`: a deployed bundle with the planned values of a `terraform plan` applied, never deployed.

Read from `terraform show -json` (or a binary plan, shown here), per profile of the catalogue:
  fastly_service_vcl               the profile's fastly_service (onto vcl) or legacy_fastly_service (onto
                                   legacy_vcl): snippets (by name, in their subroutine by priority; removed when
                                   the plan drops them)
  fastly_service_dictionary_items  those services' dictionaries, as the VCL tables of the same name
  aws_cloudfront_function          the code of a function the edge, middle or legacy edge snapshot already runs
Every other change of the plan is not simulated: build() returns it, the caller lists it.
"""
import json
import os
import re
import shutil

from . import gap, transplant

NOOP = (['no-op'], ['read'])


def load(path):
    """The JSON of a plan: a `terraform show -json` file, or a binary plan shown in its layer (read-only)."""
    from tiktok import autoconfig
    if not os.path.exists(path):        # the docs write it from .cloud/terraform: 60_fastly/rtlde-staging.tfplan
        root = autoconfig.run(['git', 'rev-parse', '--show-toplevel'], cwd='.', timeout=10).strip()
        path = os.path.join(root, '.cloud/terraform', path)
        if not os.path.exists(path):
            raise SystemExit(f'no plan {path}: run tfplan first, or give the path of the .tfplan')
    if path.endswith('.json'):
        with open(path) as f:
            return json.load(f)
    folder, name = os.path.split(os.path.abspath(path))
    return json.loads(autoconfig.run(['terraform', 'show', '-json', name], cwd=folder, timeout=300))


def changes(plans):
    """[(address, type, index, after)] of every resource a plan changes."""
    return [(r['address'], r['type'], r.get('index'), r['change'].get('after') or {}, r['change'].get('before') or {})
            for p in plans for r in p.get('resource_changes') or [] if r['change']['actions'] not in NOOP]


def _path_patterns(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from ([v] if k == 'path_pattern' and isinstance(v, str) else _path_patterns(v))
    elif isinstance(value, list):
        for v in value:
            yield from _path_patterns(v)


def traps(plans):
    """(refuse, [why]) of what a plan shows that the matrix cannot judge: refuse when the plan is not the layer's own."""
    refuse, why = False, []
    for p in plans:
        changed = [r for r in p.get('resource_changes') or [] if r['change']['actions'] not in NOOP]
        created = [r for r in changed if r['change']['actions'] == ['create']]
        if len(created) >= 5 and len(created) == len(changed):
            refuse = True
            why.append(f'all {len(created)} changes are creates: the plan ran on another state than the layer\'s own '
                       '(state key or workspace), never apply it; tfplan <layer> <workspace> (tiktok notes show tf-state-key)')
        for r in changed:
            if r['type'] == 'aws_secretsmanager_secret_version':
                why.append(f'{r["address"]} rewrites a Secrets Manager value: on 10_secrets it can empty the live SID keys '
                           '(tiktok notes show tf-10-secrets-wipe)')
            for pattern in _path_patterns(r['change'].get('after')):
                if pattern.startswith(('*/', '/')):
                    why.append(f'{r["address"]}: path pattern {pattern} starts with "{pattern[:2]}"; CloudFront matches '
                               'without the leading /, e.g. *rtlde/* (tiktok notes show tf-cf-path-pattern)')
    return refuse, why


def _snippet(s):
    return f'# Snippet {s["name"]} : {s["priority"]}\n{s["content"].rstrip()}\n\n# Snippet {s["name"]} end'


def fastly(vcl, before, after, tables):
    """vcl with the planned snippets ([{name, type, priority, content}]) and tables ({name: {key: value}})."""
    planned = {gap.neutral(s['name']): s for s in after}
    for s in before:
        key = gap.neutral(s['name'])
        block = transplant._blocks(vcl).get(key)
        if block and key not in planned:
            vcl = vcl.replace(block[2] + '\n', '', 1)
    for key, s in planned.items():
        block, text = transplant._blocks(vcl).get(key), _snippet(s)
        if block:
            if gap.neutral(block[2]) == gap.neutral(text):
                continue
            vcl = vcl.replace(block[2] + '\n', '', 1)
        if s['type'] == 'init':                                     # top level, before the first subroutine
            at = transplant.SECTION.search(vcl).start()
            vcl = vcl[:at] + text + '\n\n' + vcl[at:]
        else:
            vcl = transplant._insert(vcl, f'vcl_{s["type"]}', int(s['priority']), text)
    for name, items in tables.items():
        body = ''.join(f'    {json.dumps(k)}: {json.dumps(str(v))},\n' for k, v in sorted(items.items()))
        table = f'table {name} {{\n{body}}}'
        old = re.search(rf'^table {re.escape(name)} \{{.*?^\}}', vcl, re.M | re.S)
        if old:
            vcl = vcl[:old.start()] + table + vcl[old.end():]
        else:
            at = transplant.SECTION.search(vcl).start()
            vcl = vcl[:at] + table + '\n\n' + vcl[at:]
    return vcl


def build(plans, entry, tgt, out_dir):
    """Writes the bundle of a loaded profile (ui.delivery.load_profile) with the plans applied to out_dir:
    (profile.json path or None when the plans touch nothing of it, the addresses applied)."""
    # service id -> the bundle VCL it runs as (the legacy pair is judged on its own VCL, engine.legacy_view)
    targets = {sid: key for sid, key in ((entry.get('fastly_service'), 'vcl'),
                                         (entry.get('legacy_fastly_service'), 'legacy_vcl')) if sid and tgt.get(key)}
    applied, edits, functions = [], {}, {}
    for address, kind, index, after, before in changes(plans):
        if kind == 'fastly_service_vcl' and (after.get('id') in targets or before.get('id') in targets):
            key = targets.get(after.get('id')) or targets[before.get('id')]
            edits.setdefault(key, [None, {}])[0] = (before.get('snippet') or [], after.get('snippet') or [])
        elif kind == 'fastly_service_dictionary_items' and after.get('service_id') in targets:
            edits.setdefault(targets[after['service_id']], [None, {}])[1][index] = after.get('items') or {}
        elif kind == 'aws_cloudfront_function' and after.get('code') is not None:
            functions[after['name']] = (address, after['code'])
        else:
            continue
        if kind != 'aws_cloudfront_function':
            applied.append(address)
    src = os.path.dirname(tgt['sr_config'])
    hops = {}
    for hop in ('edge', 'middle') + (('legacy_edge',) if tgt.get('legacy_edge_snapshot') else ()):
        with open(os.path.join(tgt[f'{hop}_snapshot'], 'snapshot.json')) as f:
            hops[hop] = [name for name in json.load(f).get('functions') or [] if name in functions]
    applied += sorted({functions[n][0] for names in hops.values() for n in names})
    if not applied:
        return None, []
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    shutil.copytree(src, out_dir)
    os.chmod(out_dir, 0o700)
    for key, (snippets, tables) in edits.items():
        with open(tgt[key]) as f:
            vcl = fastly(f.read(), *(snippets or ([], [])), tables)
        with open(os.path.join(out_dir, os.path.basename(tgt[key])), 'w') as f:
            f.write(vcl)
    for hop, names in hops.items():
        for name in names:
            folder = os.path.join(out_dir, os.path.basename(tgt[f'{hop}_snapshot']), 'functions')
            with open(os.path.join(folder, name + '.js'), 'w') as f:
                f.write(functions[name][1])
    path = os.path.join(out_dir, 'profile.json')
    with open(path) as f:
        profile = json.load(f)
    profile.update(name=f'{profile["name"]} + plan', plan={'applied': applied})
    transplant._write(path, profile)
    return path, applied
