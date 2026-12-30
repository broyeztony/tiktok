"""A playback is a tree: the manifest, the manifests it references, then a sample of their segments.

The player gets the manifest, then asks every URL in it under the same SID. A manifest at 200 proves nothing about its
segments: the SID scope, a behavior or a rewriter can refuse them (the Yospace family). This module reads a manifest
body and picks the children worth tracing. Pure, no I/O.
"""
import re
import urllib.parse

from tiktok.material.classify import refs_of

JWT = re.compile(r'eyJ[\w-]+\.[\w-]+\.[\w-]+')
MAX_CHILDREN = 6          # per manifest: the renditions of a master, or the first and last segment of a variant


def _expand_dash(body):
    """Concrete URLs of a DASH MPD: per AdaptationSet, the init and the first media segment of its first
    Representation ($RepresentationID$, $Number$, $Time$, $Bandwidth$)."""
    out = []
    for block in re.findall(r'<AdaptationSet\b.*?</AdaptationSet>', body, re.S):
        rep = re.search(r'<Representation\b[^>]*\bid="([^"]+)"[^>]*?(?:bandwidth="(\d+)")?', block)
        tpl = re.search(r'<SegmentTemplate\b([^>]*)', block) or re.search(r'<SegmentTemplate\b([^>]*)', body)
        if not tpl:
            out += [('BaseURL', m) for m in re.findall(r'<BaseURL[^>]*>([^<]+)</BaseURL>', block)]
            continue
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', tpl.group(1)))
        t = re.search(r'<S\b[^>]*\bt="(\d+)"', block)
        values = {'RepresentationID': rep.group(1) if rep else '', 'Bandwidth': (rep.group(2) or '') if rep else '',
                  'Number': attrs.get('startNumber', '1'), 'Time': t.group(1) if t else '0'}
        fill = lambda s: re.sub(r'\$(\w+)(%0\d+d)?\$', lambda m: (m.group(2) % int(values[m.group(1)])
                                if m.group(2) and values.get(m.group(1), '').isdigit() else values.get(m.group(1), m.group(0))), s)
        for attr, kind in (('initialization', 'init'), ('media', 'segment')):
            if attrs.get(attr):
                out.append((kind, fill(attrs[attr])))
    return out


def children(body, parent_url):
    """[{url, kind, label}] to trace after this manifest: absolute URLs, deduplicated, sampled."""
    if not body:
        return []
    fmt, refs = refs_of(body)
    if fmt == 'not a manifest':
        return []
    picked = []
    if fmt == 'mpd':
        picked = [(k, u) for k, u in _expand_dash(body)]
    elif fmt == 'master':
        picked = [('manifest', u) for _, u in refs]
    elif fmt in ('variant', 'm3u8'):
        segs = [u for a, u in refs if a == 'uri-line']
        maps = [u for a, u in refs if a == 'URI=' and not u.startswith(('skd:', 'data:'))]
        picked = [('init', u) for u in maps[:1]] + [('segment', u) for u in (segs[:1] + segs[-1:] if len(segs) > 1 else segs)]
    elif fmt == 'ismc':
        picked = [('segment', u) for _, u in refs[:2]]
    seen, out = set(), []
    for kind, ref in picked:
        url = urllib.parse.urljoin(parent_url, ref.strip())
        if url in seen or not url.startswith(('http://', 'https://')):
            continue
        seen.add(url)
        out.append({'url': url, 'kind': kind, 'ref': ref.strip(), 'label': ref.strip().rsplit('/', 1)[-1][:60]})
    return out[:MAX_CHILDREN]


def segment_input(url, edge_host):
    """How the Tracer replays a child: (segment path, notes) or (None, why not).

    The Tracer puts the redirect's SID first in the path, so the child's own SID prefix is removed. A query is not
    replayable (the Tracer's segment is a bare path): the child is traced without it, and the note says so."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != edge_host:
        return None, [f'served by {parts.hostname}, not by the edge: not traced']
    path, notes = parts.path, []
    first = path.split('/')[1:2]
    if first and (JWT.fullmatch(first[0]) or first[0] in ('⟨SID⟩', '%E2%9F%A8SID%E2%9F%A9')):   # the recorder masks it
        path = path[len(first[0]) + 1:]
    if parts.query:
        notes.append(f'query ?{parts.query[:80]} not replayed: the Tracer sends the path only')
    return path or '/', notes


def probes(query, edge_url):
    """Children a manifest body does not show but the player will ask: the segments of a Yospace session live
    under the folder of its yo.up parameter (the CSM rewrites them there). One probe segment per such folder."""
    out = []
    for value in urllib.parse.parse_qs(query or '').get('yo.up', []):
        folder = urllib.parse.urlsplit(value).path
        if folder.startswith('/'):
            base = urllib.parse.urlsplit(edge_url)
            url = f'{base.scheme}://{base.netloc}{folder.rstrip("/")}/segment_probe.mp4'
            out.append({'url': url, 'kind': 'probe', 'ref': folder, 'label': 'yo.up · ' + folder.rstrip('/').rsplit('/', 2)[-2],
                        'why': f'Yospace serves the session segments from yo.up ({folder}): one probe segment there'})
    return out


def explicit(paths, edge_url):
    """Children given by hand: the player's next requests, as paths on the same edge."""
    base = urllib.parse.urlsplit(edge_url)
    return [{'url': f'{base.scheme}://{base.netloc}{p}', 'kind': 'segment', 'ref': p, 'label': p.rsplit('/', 1)[-1][:60],
             'why': 'given by hand'} for p in paths or [] if isinstance(p, str) and p.startswith('/')]
