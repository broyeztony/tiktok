"""How a manifest references its URLs: relative, path-absolute, absolute. Usage: classify.py URL (one TSV line)."""
import re
import sys
import urllib.error
import urllib.request


def refs_of(body):
    """(format, [(attribute, url)]) of a manifest body: DASH MPD, HLS master/variant, Smooth."""
    head = body.lstrip()[:400]
    if 'SmoothStreamingMedia' in head:
        return 'ismc', [('Url', m) for m in re.findall(r'\bUrl="([^"]+)"', body)]
    if not head.startswith(('<', '#EXTM3U')):
        return 'not a manifest', []                # a segment
    if head.startswith('<'):
        refs = [('BaseURL', m) for m in re.findall(r'<BaseURL[^>]*>([^<]+)</BaseURL>', body)]
        refs += re.findall(r'\b(media|initialization|sourceURL)="([^"]+)"', body)
        return 'mpd', refs
    refs = [('uri-line', l.strip()) for l in body.splitlines() if l.strip() and not l.startswith('#')]
    refs += [('URI=', m) for m in re.findall(r'URI="([^"]+)"', body)]
    return ('master' if '#EXT-X-STREAM-INF' in body else 'variant' if '#EXTINF' in body else 'm3u8'), refs


def relativity(url):
    return 'absolute' if re.match(r'https?://', url) else 'path-absolute' if url.startswith('/') else 'relative'


def fetch(url, timeout=20):
    """(status, body, error): body only on a 2xx, status None when the request did not complete."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'tiktok-material'}), timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace'), None
    except urllib.error.HTTPError as e:
        return e.code, None, None
    except (urllib.error.URLError, OSError) as e:
        return None, None, str(getattr(e, 'reason', e))


def classify(url, timeout=20):
    """{status, format, refs: {"attr:relativity": n}, example} of the manifest at url; status only on an HTTP error."""
    status, body, error = fetch(url, timeout)
    if body is None:
        return {'status': status, **({'error': error} if error else {})}
    fmt, refs = refs_of(body)
    counts = {}
    for attr, u in refs:
        counts[f'{attr}:{relativity(u)}'] = counts.get(f'{attr}:{relativity(u)}', 0) + 1
    return {'status': status, 'format': fmt, 'refs': dict(sorted(counts.items())),
            'example': next((u for a, u in refs if a != 'BaseURL'), '')[:90]}


if __name__ == '__main__':
    url = sys.argv[1]
    c = classify(url)
    refs = ', '.join(f'{k}={n}' for k, n in c.get('refs', {}).items())
    print('\t'.join(map(str, [c['status'], c.get('format', ''), refs, f"ex={c.get('example', '')}", url])))
