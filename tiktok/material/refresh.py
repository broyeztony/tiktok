"""Refresh the material of a catalogue profile: keep each manifest that still plays, replace the others.

Roots come from a discovery source (live: MediaPackage v2 endpoints; VoD: the CloudFront access logs in
Athena), derived kinds from their parent (variant from the master, segment from the variant, DASH from USP
from the static MPD). Every check is a GET through the profile's middle (no token check there), then its
edges when the middle fails (rtlb2b staging VoD: the middle answers 502, the edge 200).
"""
import json
import os
import re
import subprocess
import urllib.parse

from tiktok.material import classify

CDN_EXPERT = os.path.join(os.environ.get('CDN_VIDEO', os.path.expanduser('~/Documents/cdn-video')), 'scripts', 'cdn-expert')
# kind: (path test for a discovered candidate, format the fetched body must have; None: any 200)
ROOTS = {
    'DASH live': (lambda p: p.endswith('.mpd'), 'mpd'),
    'HLS live master': (lambda p: p.endswith('.m3u8'), 'master'),
    'DASH static': (lambda p: '/static/' in p and p.endswith('.mpd'), 'mpd'),
    'HLS static master': (lambda p: '/static/' in p and p.endswith('.m3u8'), 'master'),
    'MSS': (lambda p: p.endswith(('/Manifest', '.ismc')), 'ismc'),
}
# kind: (parent kinds, format); ordered so a parent is resolved before its children
DERIVED = {
    'HLS live variant': (('HLS live master',), 'variant'),
    'HLS variant': (('HLS static master',), 'variant'),
    'DASH from USP': (('DASH static',), 'mpd'),
    'segment': (('HLS live variant', 'HLS variant'), None),
}
ASSET_DIR = re.compile(r'^(.*/[0-9a-f]{40})/')


class Cached:
    """An iterator read at most once, replayable: the discovery runs only if a root is broken."""
    def __init__(self, make):
        self.make, self.it, self.seen = make, None, []

    def __iter__(self):
        yield from self.seen
        self.it = self.it or iter(self.make())
        for x in self.it:
            self.seen.append(x)
            yield x


def plays(bases, path, fmt):
    """The first base where path answers 200 with a body of that format (None: any body, a segment), or None."""
    for base in bases:
        c = classify.classify(base + path, timeout=10)
        if c['status'] == 200 and (fmt is None or c.get('format') == fmt):
            return base
    return None


def derive(kind, parent_url):
    """The path of `kind` read from its parent's body, or None."""
    status, body, _ = classify.fetch(parent_url, timeout=10)
    if status != 200:
        return None
    if kind == 'DASH from USP':
        m = re.search(r'\b(?:initialization|media)="([^"]*?\.ism)/', body)
        ref = m and m.group(1) + '/Manifest.mpd'
    elif kind == 'segment':
        m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', body)
        ref = m.group(1) if m else next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith('#')), None)
    else:                                       # a variant: the first stream of the master
        ref = next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith('#')), None)
    return urllib.parse.urlsplit(urllib.parse.urljoin(parent_url, ref)).path if ref else None


def refresh(entry, candidates):
    """[(set, kind, old path, new path, note)] for every material kind of entry; candidates: replayable paths."""
    bases = ['https://' + entry['hosts'][h] for h in ('middle', 'cloudfront', 'fastly') if entry['hosts'].get(h)]
    current = {kind: (where, path) for where in ('material', 'material_follow_up')
               for kind, path in (entry.get(where) or {}).items()}
    chosen, rows = {}, []
    for kind in [k for k in ROOTS if k in current] + [k for k in DERIVED if k in current]:
        where, old = current[kind]
        if kind in ROOTS:
            test, fmt = ROOTS[kind]
            if plays(bases, old, fmt):
                new, note = old, 'plays'
            else:
                near = ASSET_DIR.match(next(iter(chosen.values()), ''))  # VoD: keep the kinds in one asset dir
                prefix = '/' + old.split('/')[1] + '/'                   # the same tenant path (/rtlb2b/, /out/)
                ordered = sorted((p for p in candidates if test(p)), key=lambda p: (
                    not (near and p.startswith(near.group(1) + '/')), not p.startswith(prefix)))
                new = next((p for p in ordered if plays(bases, p, fmt)), None)
                new, note = (new, 'replaced') if new else (old, 'broken, no playable candidate')
        else:
            parents, fmt = DERIVED[kind]
            parent = next((p for p in parents if p in chosen), None)
            moved = parent and chosen[parent] != current[parent][1]
            if not moved and plays(bases, old, fmt):
                new, note = old, 'plays'
            else:
                where_parent = parent and plays(bases, chosen[parent], DERIVED.get(parent, ROOTS.get(parent))[1])
                new = where_parent and derive(kind, where_parent + chosen[parent])
                new, note = (new, 'derived from ' + parent) if new and plays(bases, new, fmt) else (old, 'broken, nothing derived')
        chosen[kind] = new
        rows.append((where, kind, old, new, note))
    return rows


def aws(profile, region, *args):
    r = subprocess.run(['aws', '--profile', profile, '--region', region, *args, '--output', 'json'],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, env=dict(os.environ, AWS_PAGER=''))
    if r.returncode:
        raise RuntimeError(f'aws {args[0]} {args[1]}: {r.stderr.strip()[-300:]} '
                           f'(expired session? ask the user to run: ! aws --profile {profile} sts get-caller-identity)')
    return json.loads(r.stdout or 'null')


def live_candidates(entry):
    """Every manifest path of the profile's MediaPackage v2 channel group, the current channel first."""
    path = next(iter(entry['material'].values()))
    group, channel = path.split('/')[3:5]           # /out/v1/<group>/<channel>/...
    profile = f"bedrock-video-{entry.get('env', 'staging')}"
    mp = lambda *a: aws(profile, 'eu-west-3', 'mediapackagev2', *a)
    channels = [c['ChannelName'] for c in mp('list-channels', '--channel-group-name', group)['Items']]
    for ch in sorted(channels, key=lambda c: c != channel):
        for ep in mp('list-origin-endpoints', '--channel-group-name', group, '--channel-name', ch)['Items']:
            for key in ('HlsManifests', 'LowLatencyHlsManifests', 'DashManifests', 'MssManifests'):
                for m in ep.get(key) or []:
                    yield '/' + m['Url'].split('/', 3)[3]


def athena_tenant(entry):
    return {'rtlb2b': 'rtlde'}.get(entry['tenant'], entry['tenant'])   # cdn-expert knows rtlb2b by its account


def vod_candidates(entry, since, cost):
    """Manifest paths the CloudFront edge served with a 200 in the last `since`, most recent first.

    One Athena SELECT, partition-pruned by cdn-expert (project + hours); cost gets its scanned bytes."""
    where = "status = 200 AND (uri LIKE '%/static/%' OR uri LIKE '%.ismc')"
    r = subprocess.run(['bash', 'athena.sh', 'cf', athena_tenant(entry), entry.get('env', 'staging'), '--project',
                        entry['hosts']['cloudfront'], '--last', since, '--where', where, '--dry-run'],
                       cwd=CDN_EXPERT, capture_output=True, text=True, check=True)
    context, sql = r.stdout.strip().splitlines()[-2:]
    ctx = dict(kv.split('=', 1) for kv in context.lstrip('# ').split())
    predicate = sql.split(' WHERE ', 1)[1].rsplit(' ORDER BY ', 1)[0]
    # uri only: the logs hold client IPs, the result CSV stays in the account's results bucket
    query = (f'SELECT uri, max(year || month || day || CAST(time AS varchar)) AS last FROM combined_view '
             f'WHERE {predicate} GROUP BY uri ORDER BY last DESC LIMIT 300')
    run = lambda *a: aws(ctx['profile'], ctx['region'], 'athena', *a)
    qid = run('start-query-execution', '--query-string', query, '--work-group', ctx['wg'],
              '--query-execution-context', f"Database={ctx['db']}")['QueryExecutionId']
    import time
    for _ in range(150):
        ex = run('get-query-execution', '--query-execution-id', qid)['QueryExecution']
        if ex['Status']['State'] in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
            break
        time.sleep(2)
    cost.update(query_id=qid, state=ex['Status']['State'], scanned_bytes=ex.get('Statistics', {}).get('DataScannedInBytes'))
    if ex['Status']['State'] != 'SUCCEEDED':
        raise RuntimeError(f"Athena {ex['Status']['State']}: {ex['Status'].get('StateChangeReason')}")
    token = []
    while True:
        page = run('get-query-results', '--query-execution-id', qid, *token)
        for row in page['ResultSet']['Rows']:
            uri = row['Data'][0].get('VarCharValue', '')
            if uri.startswith('/'):                 # the first row is the header
                yield uri
        if not page.get('NextToken'):
            return
        token = ['--next-token', page['NextToken']]
