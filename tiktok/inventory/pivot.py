#!/usr/bin/env python3
"""Pivot long.tsv into one wide TSV per layer: one row per distribution, one column per parameter."""
import csv, json, os, re, sys

src, outdir = sys.argv[1], sys.argv[2]
rows = list(csv.DictReader(open(src), delimiter='\t'))
LAYERS = {'stream-router (compute)': 'stream-router', 'stream-router proxylegacy (vcl)': 'stream-router-proxylegacy',
          'fastly edge (vcl)': 'fastly-edge', 'cloudfront edge': 'cloudfront-edge', 'cloudfront middle': 'cloudfront-middle', 'secrets manager': 'secrets'}

def kind(dist):
    d = dist.lower()
    return ('vod' if 'vod' in d else 'live' if 'live' in d else '?'), ('legacy' if 'legacy' in d else 'nominal')

for layer, fname in LAYERS.items():
    table, cols = {}, []
    for r in rows:
        if r['layer'] != layer:
            continue
        key = (r['tenant'], r['env'], r['distribution'])
        rec = table.setdefault(key, {})
        p, v = r['parameter'], r['value']
        m = re.match(r'behavior\[(\d+)\] (.*)', p)
        if m:  # split each behavior into flat columns
            i, pattern = m.groups()
            rec[f'b{i}.pattern'] = pattern
            for k, val in json.loads(v).items():
                rec[f'b{i}.{k}'] = ', '.join(val) if isinstance(val, list) else val
            continue
        g = re.match(r'(cdnHost|cdnPool|routing|hard_fallback|store_defect|origin)\[([^\]]+)\](.*)', p)
        if g:  # group families into one column: name=value ; name=value
            col = {'cdnHost': 'cdnHosts', 'cdnPool': 'cdnPools', 'routing': 'routings', 'hard_fallback': 'hard_fallback',
                   'store_defect': 'store_defects', 'origin': 'origins'}[g.group(1)]
            item = f"{g.group(2)}{g.group(3)}: {v}" if g.group(1) == "routing" else f"{g.group(2)}{g.group(3)}={v}"
            rec[col] = f"{rec[col]} ; {item}" if rec.get(col) else item
            continue
        rec[p] = v
    for rec in table.values():
        for c in rec:
            if c not in cols:
                cols.append(c)
    # stable, readable column order: ids first, behaviors by index, the rest alphabetically
    def order(c):
        m = re.match(r'b(\d+)\.(\w+)', c)
        first = ['distribution_id', 'service_id', 'aliases', 'domains', 'status / enabled', 'active_version']
        if c in first:
            return (0, first.index(c), '')
        if m:
            sub = ['pattern', 'origin', 'cache', 'origin_request', 'response_headers', 'function', 'lambda', 'viewer']
            return (2, int(m.group(1)), str(sub.index(m.group(2)) if m.group(2) in sub else 9))
        return (1, 0, c)
    cols.sort(key=order)
    path = os.path.join(outdir, f'{fname}.tsv')
    with open(path, 'w') as f:
        w = csv.writer(f, delimiter='\t', lineterminator='\n')
        w.writerow(['tenant', 'env', 'service', 'tier', 'distribution'] + cols)
        for (t, env, d), rec in sorted(table.items()):
            svc, tier = kind(d)
            w.writerow([t, env, svc, tier, d] + [rec.get(c, '') for c in cols])
    print(f'{path}: {len(table)} rows x {len(cols) + 5} columns')
