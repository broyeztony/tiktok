"""recorder.py — turn what the engines answered into a recorded trace the UI can scrub.

No I/O here: server.py runs the chain and hands the raw outputs over, so every rule about what a
step means is unit-testable on its own (test_recorder.py).

A trace is hops (the graph nodes) and, per edge, a timeline: the ordered steps a request takes
through that edge. Each step carries the environment as it stands at the *end* of the step, the
names of what changed, the rule that was in effect and where it lives in the source. Secrets are
replaced by placeholders before anything is returned.
"""
import base64
import hashlib
import json
import re
import time
import urllib.parse

SID_MARK = '⟨SID⟩'
SRTOKEN_MARK = '⟨srtoken⟩'
SIG_MARK = '⟨sig⟩'

# Graph parts per hop, in drawing order. A step lights the part it belongs to.
PARTS = {
    'player': ['request', 'response'],
    'proxylegacy': ['recv'],
    'sr': ['route'],
    'fastly': ['recv', 'hash', 'miss', 'pass', 'fetch', 'deliver', 'error'],
    'cloudfront': ['behavior', 'viewer-req', 'cache', 'origin-req', 'origin-resp', 'viewer-resp', 'deliver'],
    'middle': ['received', 'behavior', 'viewer-req', 'cache', 'origin-req', 'origin-resp', 'viewer-resp', 'deliver'],
    'origin': ['respond'],
}
EDGES = ('fastly', 'cloudfront')

# Fastly subroutines that run before the origin is contacted; the rest belong to the way back.
FASTLY_REQUEST_SUBS = ('recv', 'hash', 'hit', 'miss', 'pass')
HIDDEN_HEADERS = ('x-tiktok-hash', 'x-tiktok-ttl', 'x-tiktok-fetch')        # our own instrumentation, not part of the request


# ---------------------------------------------------------------- small helpers
def split_url(url):
    """(path, [(k, v), ...]) keeping order and blank values; tolerant of a missing query."""
    parts = urllib.parse.urlsplit(url or '')
    return parts.path, urllib.parse.parse_qsl(parts.query, keep_blank_values=True)


def jwt_claims(token):
    try:
        payload = token.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return None


def r_hash_target(sr_url):
    """The path Stream Router binds r_hash to and its sha1 (verifyRHash: path without host or query)."""
    path = urllib.parse.urlsplit(sr_url).path
    return {'path': path, 'path_sha1': hashlib.sha1(path.encode()).hexdigest()}


def sid_location(url, sid):
    """Where the SID sits in a URL: 'path', '?name' for a query parameter, or None."""
    if not sid or not url:
        return None
    path, query = split_url(url)
    if sid in path:
        return 'path'
    for k, v in query:
        if v == sid:
            return f'?{k}'
    return None


class Redactor:
    """Replace every secret string, wherever it sits in a nested structure."""

    def __init__(self, sid=None, srtoken=None):
        self.pairs = []
        if sid:
            self.pairs.append((sid, SID_MARK))
            if sid.count('.') == 2:
                self.pairs.append((sid.rsplit('.', 1)[1], SIG_MARK))   # bl_tok_<signature> keys
        if srtoken:
            self.pairs.append((srtoken, SRTOKEN_MARK))
        # Longest first, so a signature never eats into the token that contains it.
        self.pairs.sort(key=lambda p: -len(p[0]))

    def __call__(self, value):
        if isinstance(value, str):
            for secret, mark in self.pairs:
                value = value.replace(secret, mark)
            return value
        if isinstance(value, list):
            return [self(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self(v) for v in value)
        if isinstance(value, dict):
            return {self(k): self(v) for k, v in value.items()}
        return value


SCALARS = ('url', 'status', 'cache_key', 'forward_url', 'sid_at', 'decision', 'body')
SCOPES = ('headers', 'bereq_headers', 'resp_headers')


def changes_between(seen, after):
    """Names of the fields a step changed, against the last value each field had.

    `seen` is the running state (field -> last value): a step that says nothing about headers (the
    middle, the stub origin) must not make the next edge step look as if it rewrote all of them.
    """
    out = []
    if 'url' in after and 'sid_at' not in after:
        after = dict(after, sid_at=None)
    for key in SCALARS:
        # The SID's place is a property of the URL: a step that carries a URL without the SID says
        # the SID is gone, it does not leave the field unchanged.
        if key == 'sid_at' and 'url' in after:
            if seen.get('url') is not None and seen.get('sid_at') != after.get('sid_at'):
                out.append(key)
            seen[key] = after.get('sid_at')
            continue
        if key in after and after[key] is not None:
            if key in seen and seen[key] != after[key]:
                out.append(key)
            seen[key] = after[key]
    for scope in SCOPES:
        if after.get(scope) is None:
            continue
        old, new = seen.get(scope), after[scope]
        if old is not None:
            for name in sorted(set(old) | set(new)):
                if old.get(name) != new.get(name):
                    out.append(f'{scope}:{name}')
        seen[scope] = new
    return out


def describe(seen_before, env):
    """One line saying what a step did to the request, from the fields it changed."""
    bits = []
    if 'url' in env and seen_before.get('url') is not None:
        old_q = [k for k, _ in split_url(seen_before['url'])[1]]
        new_q = [k for k, _ in split_url(env['url'])[1]]
        if seen_before.get('sid_at') != env.get('sid_at'):
            bits.append(f"SID {seen_before.get('sid_at') or 'absent'} → {env.get('sid_at') or 'gone'}")
        dropped = [k for k in old_q if k not in new_q and f'?{k}' != seen_before.get('sid_at')]
        added = [k for k in new_q if k not in old_q and f'?{k}' != env.get('sid_at')]
        if dropped:
            bits.append('dropped ' + ', '.join(dropped))
        if added:
            bits.append('added ' + ', '.join(added))
        if not bits and split_url(seen_before['url'])[0] != split_url(env['url'])[0]:
            bits.append('path rewritten')
    if env.get('cache_key') is not None and seen_before.get('cache_key') != env.get('cache_key'):
        bits.append('cache key = ' + ' + '.join(env['cache_key']))
    if env.get('status') is not None and seen_before.get('status') != env.get('status'):
        bits.append(f"status {env['status']}")
    return '; '.join(bits)


def step(hop, part, title, env, *, summary='', rule=None, sources=None, status='ok', kind='stage'):
    return {'hop': hop, 'part': part, 'title': title, 'summary': summary, 'env': env,
            'rule': rule, 'sources': sources or [], 'status': status, 'kind': kind}


def join_query(pairs):
    """k=v&k=v as the edge would print it; values stay readable (no percent-encoding)."""
    return '&'.join(f'{k}={v}' for k, v in pairs)


def url_env(url, sid, **extra):
    path, query = split_url(url)
    env = {'url': url, 'path': path, 'query': [list(kv) for kv in query], 'sid_at': sid_location(url, sid)}
    env.update(extra)
    return env


# ---------------------------------------------------------------- player + Stream Router
def player_request(sr_url, sid):
    return step('player', 'request', 'Player asks Stream Router',
                url_env(sr_url, sid, method='GET'),
                summary='The manifest request sent to Stream Router, including any query parameters.')


def stream_router_step(sr_url, sr, sid, hosts):
    location = (sr.get('headers') or {}).get('location', '')
    decision = (sr.get('headers') or {}).get('x-streamrouter-decision', '')
    status = sr.get('status')
    chosen = edge_for_host(urllib.parse.urlsplit(location).hostname, hosts) if location else None
    env = url_env(location or sr_url, sid, status=status, decision=decision,
                  chosen_host=urllib.parse.urlsplit(location).hostname if location else None)
    if status == 302 and location:
        summary = (f'302 to {env["chosen_host"]}, SID in the {env["sid_at"] or "?"}.' if sid
                   else f'302 to {env["chosen_host"]}, without a SID.')
        st = 'ok'
    else:
        summary = f'{status or "no answer"}: {decision or sr.get("error") or "no decision header"}.'
        st = 'blocked'
    return step('sr', 'route', 'Stream Router routes the request', env, summary=summary,
                rule={'label': 'X-StreamRouter-Decision', 'detail': decision or '—'}, status=st), chosen


def edge_for_host(host, hosts):
    for edge in EDGES:
        if host and host == hosts.get(edge):
            return edge
    if host and 'fastly' in host:
        return 'fastly'
    if host and '-cf-' in host:
        return 'cloudfront'
    return None


# ---------------------------------------------------------------- Fastly
def _flow_part(sub):
    return (sub or '').replace('vcl_', '')


def _flow_env(flow, final, sid):
    """The environment a falco flow snapshot describes."""
    req = flow.get('req') or {}
    bereq = flow.get('bereq') or {}
    resp = flow.get('resp') or flow.get('object') or {}
    headers = {k: v for k, v in (req.get('headers') or {}).items() if k not in HIDDEN_HEADERS}
    bereq_headers = {k: v for k, v in (bereq.get('headers') or {}).items() if k not in HIDDEN_HEADERS}
    current = bereq.get('url') or req.get('url') or ''
    env = url_env(current, sid, req_url=req.get('url'), bereq_url=bereq.get('url'),
                  headers=headers, bereq_headers=bereq_headers or None)
    raw_hash = (req.get('headers') or {}).get('x-tiktok-hash')
    if raw_hash:
        env['cache_key'] = [part for part in raw_hash.split('|') if part not in ('(null)', '')]
    if resp:
        env['status'] = resp.get('status_code') or resp.get('status')
        env['resp_headers'] = resp.get('headers')
    if final is not None:
        env['status'] = final.get('status_code')
        env['resp_headers'] = final.get('headers')
    return env


def fastly_steps(falco, sid, sources):
    """Steps from falco's flow list: one per subroutine entry and one per snippet.

    A flow is a snapshot taken when falco *reaches* a subroutine or a `@process` marker. The step
    named after a flow covers the code from there to the next flow, so its environment is the next
    flow's snapshot — the state the step left behind.
    """
    if falco is None:
        return [], {}
    if falco.get('error') and not falco.get('flows'):
        return [step('fastly', 'recv', 'falco failed', {'error': falco['error']}, status='blocked')], {}
    flows = falco.get('flows') or []
    out, sub = [], None
    snippet_files = sources.get('snippets') or {}
    for i, flow in enumerate(flows):
        if flow.get('subroutine'):
            sub = flow['subroutine']
            name, kind = sub, 'subroutine'
            title = f'{sub} · Fastly boilerplate'
        else:
            name, kind = (flow.get('name') or '').replace('snippet:', ''), 'snippet'
            title = f'{name}'
        last = i == len(flows) - 1
        after = flows[i + 1] if not last else flow
        env = _flow_env(after, falco.get('client_response') if last else None, sid)
        srcs = [{'label': 'generated VCL', 'path': sources.get('vcl'), 'line': flow.get('line')}]
        if kind == 'snippet' and name in snippet_files:
            # The snippet body is the template rendered in place, so the distance from the marker
            # line is (close to) the line in the template.
            marker = (sources.get('snippet_lines') or {}).get(name)
            path = snippet_files[name]
            offset = flow['line'] - marker if marker and flow.get('line') else None
            srcs.insert(0, {'label': f'cdn-video {path.split("/60_fastly/")[-1]}', 'path': path,
                            'line': offset})
        out.append(step('fastly', _flow_part(sub), title, env, kind=kind,
                        rule={'label': 'snippet' if kind == 'snippet' else 'subroutine', 'detail': name},
                        sources=srcs))
    status = (falco.get('client_response') or {}).get('status_code')
    blocked = any(s['part'] == 'error' for s in out)
    meta = {'status': status, 'blocked': blocked, 'error': falco.get('error'),
            'reached_origin': any(s['env'].get('bereq_url') for s in out)}
    for s in out:
        s['summary'] = fastly_summary(s)
    if blocked:
        for s in out:
            if s['part'] == 'error':
                s['status'] = 'blocked'
    return out, meta


def fastly_summary(s):
    if s['kind'] == 'subroutine':
        return f"Fastly's own code at the start of {s['rule']['detail']}, up to the first snippet."
    return ''


def fastly_request_split(steps):
    """(steps before the origin is contacted, steps on the way back)."""
    for i, s in enumerate(steps):
        if s['part'] not in FASTLY_REQUEST_SUBS:
            return steps[:i], steps[i:]
    return steps, []


# ---------------------------------------------------------------- CloudFront (edge and middle alike)
SECRET_MARK = '⟨secret⟩'
WIRE_SECRET = 'tiktok-secret-placeholder'          # what cf-simulate sends a stub instead of a secret
BODY_LIMIT = 64 * 1024
EVENT_PART = {'viewer-request': 'viewer-req', 'origin-request': 'origin-req',
              'origin-response': 'origin-resp', 'viewer-response': 'viewer-resp'}
# The cdn-video sources behind published code, by name prefix.
CODE_SOURCES = (('edge-func', 'edge_function', 'cdn-video edge-function.js'),
                ('video-manifest-rewriter', 'rewriter', 'cdn-video rewriter'))


def clip(body):
    if body is None:
        return None
    return body if len(body) <= BODY_LIMIT else body[:BODY_LIMIT] + f'\n… ({len(body) - BODY_LIMIT} more bytes)'


def body_delta(before, after):
    """'+a −r lines' between two bodies, or '' when they are the same."""
    if before is None or after is None or before == after:
        return ''
    old, new = before.splitlines(), after.splitlines()
    added = sum(1 for line in new if line not in set(old))
    removed = sum(1 for line in old if line not in set(new))
    return f'+{added} −{removed} lines'


def _code_label(ev):
    kind = 'function' if ev['kind'] == 'function' else 'Lambda@Edge'
    return f'{ev["name"]}:{ev["version"]}' if ev.get('version') else ev['name'], kind


def _code_sources(ev, sources):
    label = 'published function' if ev['kind'] == 'function' else 'deployed Lambda@Edge'
    if not ev.get('published', True):
        label = 'local code (not deployed)'
    out = [{'label': label, 'path': ev.get('source'), 'line': None}]
    for prefix, key, text in CODE_SOURCES:
        if ev['name'].startswith(prefix) and sources.get(key):
            out.append({'label': text, 'path': sources[key], 'line': None})
    return [s for s in out if s['path']]


def _headers_changed(before, after):
    before, after = before or {}, after or {}
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def describe_origin(origin, request=None):
    """One line on where a request goes: origin or group, shield, custom headers, a function's move."""
    if origin.get('group'):
        g = origin['group']
        text = (f'group {g["id"]} ({g["selection"] or "default"}): {" → ".join(g["members"])}, '
                f'fails over on {", ".join(map(str, g["failover"])) or "nothing"}')
    else:
        text = f'origin {origin.get("id")} ({origin.get("domain")})'
    if origin.get('updated'):
        text += f'; moved to {origin.get("domain")} by the viewer-request function'
    if origin.get('shield'):
        text += f'; origin shield {origin["shield"]}'
    if origin.get('custom_headers'):
        text += f'; adds {", ".join(origin["custom_headers"])}'
    return text


def distribution_steps(hop, tr, sid, sources, mode='sim', answer=None, edge_url=None):
    """Steps through one CloudFront distribution from cf-simulate's trace, whichever hop it is.

    Returns (steps up to the origin call, steps on the way back, meta). mode 'predicted': the real
    distribution answered; its plan comes from the simulator in trace mode and `answer` is what it
    sent back. The edge and the middle differ only in where their request comes from.
    """
    if not tr:
        return [], [], {}
    if tr.get('error') and 'behavior' not in tr:
        return [step(hop, 'behavior', 'cf-simulate failed', {'error': tr['error']}, status='blocked')], [], {'blocked': True}
    predicted = mode == 'predicted'
    tag = ' (predicted from the snapshot)' if predicted else ''
    module = [{'label': f'cdn-video {"video" if hop == "middle" else "edge"}-distribution',
               'path': sources.get('middle_module' if hop == 'middle' else 'edge_module'), 'line': None}]
    received = tr.get('received') or {}
    out, back = [], []
    if hop == 'middle':
        rh = received.get('headers') or {}
        out.append(step(hop, 'received', 'Middle CloudFront receives',
                        url_env(received.get('url'), sid, host=rh.get('host'), headers=rh, forward_url=received.get('url')),
                        summary=f'What {rh.get("host") or "the middle"} receives from the edge.'))
    b, origin = tr.get('behavior') or {}, tr.get('origin') or {}
    out.append(step(hop, 'behavior', 'Behavior match', url_env(edge_url, sid) if edge_url else {},
                    summary=f'{b.get("path_pattern")} → {b.get("target")} ({origin.get("configured") or origin.get("domain")}){tag}',
                    rule={'label': 'behavior', 'detail': b.get('path_pattern')}, sources=module))

    events = tr.get('events') or []
    current = url_env(edge_url or received.get('url'), sid)
    blocked = False
    for ev in (e for e in events if e['stage'] == 'viewer-request'):
        label, kind = _code_label(ev)
        title = 'viewer-request function' if ev['kind'] == 'function' else 'Lambda@Edge viewer-request'
        rule = {'label': kind, 'detail': label}
        local = '' if ev.get('published', True) else ' Local code, not deployed.'
        if ev['returned'] == 'error':
            out.append(step(hop, 'viewer-req', title, {'error': ev.get('error')}, status='blocked', rule=rule,
                            summary=f'{label} threw: CloudFront answers 503.{local}', sources=_code_sources(ev, sources)))
            blocked = True
        elif ev['returned'] == 'response':
            r = ev.get('response') or {}
            env = dict(current, status=r.get('status'), resp_headers=r.get('headers'), store_reads=ev.get('kvs'))
            out.append(step(hop, 'viewer-req', title, env, status='blocked', rule=rule, sources=_code_sources(ev, sources),
                            summary=f'{label} answered {r.get("status")}: the request stops here.{local}'))
            blocked = True
        else:
            req = ev.get('request') or {}
            current = url_env(req.get('url'), sid, store_reads=ev.get('kvs'))
            moved = [u for u in ev.get('origin_update') or []]
            summary = f'{label} let the request through'
            if moved:
                summary += '; origin → ' + ', '.join(u.get('params', {}).get('domainName') or u.get('id') or '?' for u in moved)
            out.append(step(hop, 'viewer-req', title, current, rule=rule, sources=_code_sources(ev, sources),
                            summary=summary + '.' + local))
    if blocked:
        r = tr.get('response') or {}
        back.append(step(hop, 'deliver', 'Middle answers the edge' if hop == 'middle' else 'Response to the viewer',
                         {'status': r.get('status'), 'resp_headers': r.get('headers'), 'body': clip(r.get('body'))},
                         summary=f'{r.get("status")} from the viewer-request code.', status='blocked'))
        return out, back, {'status': r.get('status'), 'blocked': True, 'reached_origin': False}

    cp, cache = b.get('cache_policy') or {}, tr.get('cache') or {}
    key = cache.get('key')
    if key is None:
        ksum = f'cache policy {cp.get("id") or "?"} not in the snapshot: refresh it (tiktok refresh)'
    else:
        ksum = f'{cp.get("name")}: query {cp.get("query")}'
        if cp.get('headers') not in (None, 'none'):
            ksum += f', headers {cp["headers"]}'
        if cp.get('cookies') not in (None, 'none'):
            ksum += f', cookies {cp["cookies"]}'
        if not cache.get('lookup'):
            ksum += f' — {cache.get("why")}'
    out.append(step(hop, 'cache', 'Cache key', dict(current, cache_key=key), summary=ksum,
                    rule={'label': 'cache policy', 'detail': cp.get('name') or cp.get('id') or '?'},
                    status='ok' if key is not None else 'info'))

    orp, oreq = b.get('origin_request_policy'), tr.get('origin_request')
    if oreq:
        fwd = oreq.get('url')
        policy = ('cache key params' + (f' + {orp.get("name") or orp.get("id")} (query {orp.get("query")}, headers {orp.get("headers")})'
                                        if orp else ', no origin request policy'))
        if orp and not orp.get('known'):
            policy = f'origin request policy {orp.get("id")} not in the snapshot'
        env = dict(url_env(fwd, sid), forward_url=fwd, origin_host=oreq.get('domain'), headers=oreq.get('headers'),
                   cache_key=key)
        out.append(step(hop, 'origin-req', 'Request to the origin', env,
                        summary=f'{describe_origin(origin)}. {policy}{tag}.',
                        rule={'label': 'origin request policy', 'detail': (orp or {}).get('name') or (orp or {}).get('id') or 'none'}))
    else:
        out.append(step(hop, 'origin-req', 'Request to the origin', {'forward_url': None},
                        summary=f'unknown until the cache policy is resolved{tag}', status='info',
                        rule={'label': 'origin request policy', 'detail': (orp or {}).get('name') or 'none'}))

    seen = None
    for ev in (e for e in events if e['stage'] == 'origin-request'):
        label, _ = _code_label(ev)
        title, rule = 'Lambda@Edge origin-request', {'label': 'Lambda@Edge', 'detail': label}
        srcs = _code_sources(ev, sources)
        if ev['returned'] == 'skipped':
            why = 'the real middle ran it' if predicted else 'not run in trace mode'
            out.append(step(hop, 'origin-req', title, {}, summary=f'{label}: {why}.', rule=rule, sources=srcs, status='info'))
        elif ev['returned'] == 'error':
            out.append(step(hop, 'origin-req', title, {'error': ev.get('error')}, rule=rule, sources=srcs, status='blocked',
                            summary=f'{label} threw: CloudFront answers 503.'))
        elif ev['returned'] == 'response':
            seen = True
            out.append(step(hop, 'origin-req', title, {}, rule=rule, sources=srcs,
                            summary=f'{label} fetches the origin itself and answers in place of CloudFront ({ev.get("ms", 0)} ms).'))
        else:
            req = ev.get('request') or {}
            out.append(step(hop, 'origin-req', title, url_env(req.get('url'), sid, forward_url=req.get('url')),
                            rule=rule, sources=srcs, summary=f'{label} returned the request: CloudFront calls the origin with it.'))

    stored = tr.get('stored_response') or {}
    for ev in (e for e in events if e['stage'] in ('origin-response', 'viewer-response')):
        label, kind = _code_label(ev)
        part = EVENT_PART[ev['stage']]
        title = f'{ev["stage"]} function' if ev['kind'] == 'function' else f'Lambda@Edge {ev["stage"]}'
        rule = {'label': kind, 'detail': label}
        if ev['returned'] == 'error':
            back.append(step(hop, part, title, {'error': ev.get('error')}, rule=rule, status='blocked',
                             sources=_code_sources(ev, sources), summary=f'{label} threw.'))
            continue
        r = ev.get('response') or {}
        changed = _headers_changed(stored.get('headers'), r.get('headers'))
        what = (f'status {stored.get("status")} → {r.get("status")}' if r.get('status') != stored.get('status') else '')
        if changed:
            what = (what + '; ' if what else '') + 'headers ' + ', '.join(changed)
        back.append(step(hop, part, title, {'status': r.get('status'), 'resp_headers': r.get('headers')}, rule=rule,
                         sources=_code_sources(ev, sources), summary=f'{label}: {what or "response unchanged"}.'))
        stored = r

    r = tr.get('response') or (dict(answer, body=None) if answer else None)
    if r and r.get('status') is not None:
        via = ''
        if seen:
            ev = next(e for e in events if e['stage'] == 'origin-request' and e['returned'] == 'response')
            via = f', generated by {_code_label(ev)[0]}'
        who = 'Middle answers the edge' if hop == 'middle' else 'Response to the viewer'
        summary = f'{r["status"]}{via}{" as the real distribution answered" if predicted else ""}.'
        back.append(step(hop, 'deliver', who, {'status': r['status'], 'resp_headers': r.get('headers'), 'body': clip(r.get('body'))},
                         summary=summary, status='ok' if r['status'] < 400 else 'blocked'))
    status = r.get('status') if r else None
    return out, back, {'status': status, 'blocked': False, 'reached_origin': bool(oreq), 'resp_headers': (r or {}).get('headers'),
                       'forward_url': (oreq or {}).get('url'), 'origin_host': (oreq or {}).get('domain'),
                       'generated': bool(seen)}


def origin_steps(record, sid):
    """What reached the origin behind the middle: the stub's log (a Lambda@Edge that fetches for
    itself shows here, not in the middle's trace)."""
    seen = record.get('origin_seen') or []
    if not seen:
        return []
    o = seen[-1]
    env = {'status': o.get('status'), 'resp_headers': o.get('resp_headers'), 'url': o.get('url'),
           'sid_at': sid_location(o.get('url'), sid), 'body': clip(o.get('body'))}
    if o.get('headers') is not None:
        env['headers'] = {k: SECRET_MARK if v == WIRE_SECRET else v for k, v in o['headers'].items()}
    more = f' ({len(seen)} requests)' if len(seen) > 1 else ''
    return [step('origin', 'respond', 'Origin answers', env,
                 summary=f'{o.get("status")} from the {"real" if o.get("mode") == "real" else "stub"} origin'
                         + (f' to {o["host"]}' if o.get('host') else '') + f'{more}.',
                 status='ok' if (o.get('status') or 0) < 400 else 'blocked')]


def middle_hop(record, sid, sources):
    """The middle, the origin behind it, and the middle's way back, as one run of steps."""
    tr = record.get('trace') or {}
    req, back, meta = distribution_steps('middle', tr, sid, sources, record.get('mode', 'sim'), record.get('answer'))
    if meta.get('generated'):
        deliver = next((s for s in back if s['part'] == 'deliver'), None)
        origin = (record.get('origin_seen') or [{}])[-1].get('body')
        delta = body_delta(origin, (tr.get('response') or {}).get('body'))
        if deliver and origin is not None:
            deliver['summary'] = deliver['summary'][:-1] + (f' ({delta}).' if delta else ', body as the origin sent it.')
    return req + (origin_steps(record, sid) if meta.get('reached_origin') else []) + back, meta


def player_response(status, headers):
    env = {'status': status, 'resp_headers': headers}
    return step('player', 'response', 'Player receives', env, summary=f'{status}',
                status='ok' if status and status < 400 else 'blocked')


# ---------------------------------------------------------------- lanes
def lanes(timeline, sid):
    """One row per query parameter (plus the SID), one cell per step, as the UI draws them."""
    params = []
    for s in timeline:
        for k, _ in s['env'].get('query') or []:
            if k not in params:
                params.append(k)
    rows = [{'name': 'SID', 'kind': 'sid', 'cells': []}] + [{'name': p, 'kind': 'query', 'cells': []} for p in params]
    previous = {}
    for s in timeline:
        env = s['env']
        query = dict((k, v) for k, v in env.get('query') or [])
        has_url = 'query' in env
        key_names = _names(env.get('cache_key'))
        fwd = split_url(env['forward_url'])[1] if env.get('forward_url') else None
        for row in rows:
            name = row['name']
            if row['kind'] == 'sid':
                value = env.get('sid_at') if has_url else previous.get(name)
            else:
                value = query.get(name) if has_url else previous.get(name)
            prev = previous.get(name)
            state = ('absent' if value is None else
                     'added' if prev is None and s is not timeline[0] else
                     'changed' if prev is not None and value != prev else 'present')
            if value is None and prev is not None:
                state = 'removed'
            cell = {'v': value, 'state': state}
            if key_names is not None and row['kind'] == 'query':
                cell['key'] = name in key_names
            if fwd is not None and row['kind'] == 'query':
                cell['fwd'] = name in dict(fwd)
            row['cells'].append(cell)
            previous[name] = value
    return rows


def _names(cache_key):
    """Query parameter names inside a cache key, whichever edge built it."""
    if cache_key is None:
        return None
    names = set()
    for part in cache_key:
        if part.startswith('/') and '?' in part:
            names |= {k for k, _ in split_url(part)[1]}
        elif '=' in part and not part.startswith('header:'):
            names.add(part.split('=', 1)[0])
    return names


# ---------------------------------------------------------------- cache layers, second viewer
def digest(value):
    """A short fingerprint, so two viewers' keys compare before their SIDs are redacted alike."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def max_age(headers):
    cc = (headers or {}).get('cache-control') or ''
    for name in ('s-maxage', 'max-age'):
        m = re.search(rf'(?:^|[,\s]){name}\s*=\s*(\d+)', cc, re.I)
        if m:
            return int(m.group(1)), name
    return None, None


def cf_ttl(ttls, headers, status):
    """(seconds, why) CloudFront keeps a response under a cache policy's TTLs."""
    if ttls is None:
        return None, 'cache policy not in the snapshot'
    if status is not None and status >= 400:
        return 10, f'{status}: error responses are kept 10 s (error caching minimum TTL)'
    cc = ((headers or {}).get('cache-control') or '').lower()
    if re.search(r'no-store|no-cache|private', cc) and not ttls['min']:
        return 0, f'Cache-Control "{cc}" with MinTTL 0: not stored'
    age, name = max_age(headers)
    if age is None:
        return ttls['default'], f'no max-age from upstream: DefaultTTL {ttls["default"]} s'
    ttl = min(max(age, ttls['min']), ttls['max'])
    why = f'{name}={age}'
    if age < ttls['min']:
        why += f', raised to MinTTL {ttls["min"]}'
    elif age > ttls['max']:
        why += f', capped at MaxTTL {ttls["max"]}'
    return ttl, why + f' → {ttl} s'


def _layer(layer, step_index, key, *, lookup=True, stored=True, ttl=None, why='', status=None):
    return {'layer': layer, 'step': step_index, 'key': key, 'digest': digest(key) if key is not None else None,
            'parts': [digest(p) for p in key] if key is not None else None,
            'lookup': lookup, 'stored': stored and bool(ttl), 'ttl': ttl, 'why': why, 'status': status}


def _last_index(steps, hop, part):
    found = [i for i, st in enumerate(steps) if st['hop'] == hop and st['part'] == part]
    return found[-1] if found else None


def cache_layers(edge, steps, raw):
    """The caches a request met on its way, in order: the edge, then the middle.

    Each says whether it looked up, which key, whether the response was stored and for how long.
    Computed before redaction: keys are also kept as digests, so two viewers whose SIDs both show as
    ⟨SID⟩ still compare as different.
    """
    layers = []
    if edge == 'fastly':
        falco = raw.get('falco') or {}
        flows = falco.get('flows') or []
        subs = [f.get('subroutine') for f in flows]
        i = _last_index(steps, 'fastly', 'hash')
        last = (flows[-1].get('req') or {}).get('headers') or {} if flows else {}
        status = (falco.get('client_response') or {}).get('status_code')
        if i is None:
            if flows:
                layers.append(_layer('fastly', None, None, lookup=False, stored=False,
                                     why='answered before vcl_hash (vcl_error): no lookup, nothing stored',
                                     status=status))
        elif 'vcl_pass' in subs and 'vcl_miss' not in subs and 'vcl_hit' not in subs:
            layers.append(_layer('fastly', i, steps[i]['env'].get('cache_key'), lookup=False, stored=False,
                                 why='vcl_recv returned pass: no lookup, nothing stored', status=status))
        else:
            ttl = last.get('x-tiktok-ttl')
            ttl = float(ttl) if ttl not in (None, '') else None
            fetch = last.get('x-tiktok-fetch')
            if fetch == 'pass':
                why, stored = 'vcl_fetch returned pass (hit-for-pass): not stored', False
            elif ttl is None:
                why, stored = 'TTL not reported (no vcl_fetch in this trace)', False
            else:
                why, stored = f'beresp.ttl {ttl:g} s at the end of vcl_fetch', True
            layers.append(_layer('fastly', i, steps[i]['env'].get('cache_key'), stored=stored, ttl=ttl,
                                 why=why, status=status))
    else:
        layer = _cf_layer('cloudfront', steps, raw.get('cf'))
        if layer:
            layers.append(layer)
    mid = (raw.get('middle') or {}).get(edge) or {}
    if mid.get('trace'):
        layer = _cf_layer('middle', steps, mid['trace'], mid.get('answer'))
        if layer and layer['step'] is not None:
            layers.append(layer)
    return layers


def _cf_layer(hop, steps, tr, answer=None):
    """A CloudFront cache, edge or middle, from cf-simulate's trace."""
    tr = tr or {}
    answered = next((e for e in tr.get('events') or []
                     if e['stage'] == 'viewer-request' and e['returned'] in ('response', 'error')), None)
    if answered:
        return _layer(hop, None, None, lookup=False, stored=False, status=(tr.get('response') or {}).get('status'),
                      why='the viewer-request code answered: CloudFront never caches it')
    i = _last_index(steps, hop, 'cache')
    if i is None:
        return None
    cache = tr.get('cache') or {}
    stored = tr.get('stored_response') or answer or {}
    if cache.get('key') is not None and not cache.get('lookup'):
        return _layer(hop, i, cache['key'], lookup=False, stored=False, why=cache.get('why'), status=stored.get('status'))
    ttl, why = cf_ttl(((tr.get('behavior') or {}).get('cache_policy') or {}).get('ttl'), stored.get('headers'), stored.get('status'))
    return _layer(hop, i, cache.get('key'), ttl=ttl, why=why, status=stored.get('status'))


def finish_timeline(steps, edge):
    """Number the steps and work out what each one changed."""
    seen = {}
    out = []
    for i, st in enumerate(steps):
        st = dict(st, id=f'{edge}-{i}')
        before = dict(seen)
        st['changes'] = changes_between(seen, st['env']) if i else []
        what = describe(before, st['env']) if i else ''
        if what:
            st['did'] = what
        else:
            st.pop('did', None)
        out.append(st)
    return out


FALCO_HIT_NOTE = ('falco answered from its own cache: the same Fastly key was traced less than its TTL ago. '
                  'Run again once it expired for a cold trace.')

LAYER_HOP = {'fastly': 'fastly', 'cloudfront': 'cloudfront', 'middle': 'middle'}


def _verdict(l1, l2, delay):
    if l1 is None:
        return 'miss', 'viewer 1 never reached this cache'
    if not l2['lookup']:
        return 'pass', l2['why']
    if not l1['stored']:
        return 'miss', f'viewer 1\'s response was not stored: {l1["why"]}'
    if l1['digest'] != l2['digest']:
        return 'miss', 'different cache key'
    if delay >= l1['ttl']:
        return 'expired', f'stored {l1["ttl"]:g} s ({l1["why"]}), viewer 2 comes {delay:g} s later'
    return 'hit', f'same key, stored {delay:g} s ago, fresh for {l1["ttl"] - delay:g} s more ({l1["why"]})'


def second_viewer(first_cache, trace, delay, first_input=None):
    """What a second viewer meets `delay` seconds after the first, edge by edge.

    trace is viewer 2's own (cold) trace. Walking its caches in order against viewer 1's, the first
    fresh entry under the same key serves the request: viewer 2's timeline stops there with a HIT
    step. A key that differs lists which parts differ (the SID, a query parameter, a header). A hit
    for a request that is not viewer 1's (another query) is flagged: viewer 2 gets viewer 1's answer.
    """
    asked = (trace.get('input') or {}).get('path'), (trace.get('input') or {}).get('query') or ''
    first = ((first_input or {}).get('path'), (first_input or {}).get('query') or '') if first_input else asked
    wrong = asked != first
    replay = {'delay': delay, 'edges': {}}
    for edge in EDGES:
        firsts = {l['layer']: l for l in (first_cache or {}).get(edge) or []}
        rows, served = [], None
        for l2 in (trace.get('cache') or {}).get(edge) or []:
            l1 = firsts.get(l2['layer'])
            verdict, why = _verdict(l1, l2, delay)
            row = {'layer': l2['layer'], 'verdict': verdict, 'why': why, 'key': l2['key'],
                   'first_key': l1['key'] if l1 else None, 'ttl': l1['ttl'] if l1 else None}
            if l1 and l1['parts'] is not None and l2['parts'] is not None and l1['digest'] != l2['digest']:
                # Parts one key has and the other lacks: a parameter added in the middle shifts the rest.
                row['differs'] = [i for i, p in enumerate(l2['parts']) if p not in l1['parts']]
                row['first_differs'] = [i for i, p in enumerate(l1['parts']) if p not in l2['parts']]
            rows.append(row)
            if verdict == 'hit':
                served = (l2, l1)
                break
        replay['edges'][edge] = {'rows': rows, 'served_by': served[0]['layer'] if served else 'origin'}
        if served:
            l2, l1 = served
            steps = [dict(st) for st in trace['timelines'][edge][:l2['step'] + 1]]
            hop = LAYER_HOP[l2['layer']]
            summary = f'Served from the {l2["layer"]} cache: {row["why"]}.'
            if wrong:
                row['wrong'] = True
                summary = (f'Viewer 2 asked for ?{asked[1] or "(no query)"} but gets the response stored for '
                           f'viewer 1\'s ?{first[1] or "(no query)"}: the key does not tell them apart. ' + summary)
            steps.append(step(hop, 'deliver', 'Cache HIT', {'status': l1['status']}, kind='hit',
                              summary=summary, status='warn' if wrong else 'ok'))
            if hop == 'middle':
                steps.append(step(edge, 'deliver', 'Response to the viewer', {'status': l1['status']},
                                  summary=f'{l1["status"]} relayed from the middle cache.'))
            steps.append(player_response(l1['status'], None))
            trace['timelines'][edge] = finish_timeline(steps, edge)
            trace['lanes'][edge] = lanes(trace['timelines'][edge], None)
            trace['outcome'][edge] = {'status': l1['status'], 'blocked': False, 'served_by': l2['layer']}
    trace['replay'] = replay
    trace['notes'] = [n for n in trace.get('notes') or [] if n != FALCO_HIT_NOTE]
    return trace


# ---------------------------------------------------------------- assembly
def build(inp, raw, sources):
    """The whole trace from the raw engine outputs.

    inp: path, query, client_ip, origin_mode. raw: srtoken, sr_url, sr, hosts, falco, cf (the edge's
    cf-simulate trace), edge_url, middle (per edge: {mode, trace, answer, origin_seen}). sources: file paths.
    """
    srtoken = raw.get('srtoken')
    location = ((raw.get('sr') or {}).get('headers') or {}).get('location', '')
    sid = None
    if location:
        loc_path = urllib.parse.urlsplit(location).path
        if loc_path.endswith(inp['path']):
            sid = loc_path[1:len(loc_path) - len(inp['path'])] or None
    redact = Redactor(sid, srtoken)

    p_req = player_request(raw['sr_url'], sid)
    sr_step, chosen = stream_router_step(raw['sr_url'], raw.get('sr') or {}, sid, raw.get('hosts') or {})
    observed = (raw.get('sr') or {}).get('observed', {})
    sr_step['env'].update(observed)
    prefix = [p_req]
    if raw.get('proxy'):
        p_req['title'] = 'Player asks Proxylegacy'
        p_req['summary'] = 'HTTP manifest request through the local proxy to Stream Router.'
        prefix.append(step('proxylegacy', 'recv', 'Proxy forwards to Stream Router', raw['proxy'],
                           summary='Actual recv VCL executed in Falco; Compute peer is local loopback.'))
    prefix.append(sr_step)
    timelines, outcome, cache = {}, {}, {}
    for edge in EDGES:
        steps = list(prefix)
        if (raw.get('proxy') or raw.get('stop_at_router')) and not location:
            final = (raw.get('sr') or {}).get('status')
            steps.append(player_response(final, (raw.get('sr') or {}).get('headers')))
            timelines[edge] = finish_timeline(steps, edge)
            outcome[edge] = {'status': final, 'blocked': True, 'served_by': 'sr'}
            cache[edge] = []
            continue
        middle = (raw.get('middle') or {}).get(edge) or {}
        if edge == 'fastly':
            fs, meta = fastly_steps(raw.get('falco'), sid, sources)
            before, after = fastly_request_split(fs)
            steps += before
            if meta.get('reached_origin') and middle.get('trace'):
                steps += middle_hop(middle, sid, sources)[0]
            steps += after
            final = meta.get('status')
            resp_headers = (raw.get('falco') or {}).get('client_response', {}).get('headers')
        else:
            req, back, meta = distribution_steps('cloudfront', raw.get('cf'), sid, sources,
                                                 edge_url=(raw.get('edge_url') or {}).get(edge))
            steps += req
            if meta.get('reached_origin') and middle.get('trace'):
                steps += middle_hop(middle, sid, sources)[0]
                deliver = next((s for s in back if s['part'] == 'deliver'), None)
                if deliver and not meta.get('blocked'):
                    deliver['summary'] = f'{deliver["env"]["status"]} relayed from the middle.'
            steps += back
            final, resp_headers = meta.get('status'), meta.get('resp_headers')
        if final is not None:
            steps.append(player_response(final, resp_headers))
        timelines[edge] = finish_timeline(steps, edge)
        outcome[edge] = {'status': final, 'blocked': meta.get('blocked', False)}
        cache[edge] = cache_layers(edge, timelines[edge], raw)

    notes = list(raw.get('notes') or [])
    if any(f.get('subroutine') == 'vcl_hit' for f in (raw.get('falco') or {}).get('flows') or []):
        notes.append(FALCO_HIT_NOTE)
    trace = {
        'version': 1,
        'created': int(time.time()),
        'input': inp,
        'stream_router': {'status': (raw.get('sr') or {}).get('status'), **observed,
                          'decision': ((raw.get('sr') or {}).get('headers') or {}).get('x-streamrouter-decision')},
        'proxy': raw.get('proxy'),
        'sid': {'claims': jwt_claims(sid) if sid else None, 'mark': SID_MARK, 'present': bool(sid)},
        'srtoken': {'claims': jwt_claims(srtoken) if srtoken else None, 'mark': SRTOKEN_MARK, **r_hash_target(raw['sr_url'])},
        'chosen': chosen,
        'chosen_host': urllib.parse.urlsplit(location).hostname if location else None,
        'hosts': raw.get('hosts') or {},
        'tier': raw.get('tier', 'nominal'),          # legacy: SR chose a legacy edge, the legacy pair ran
        'parts': PARTS,
        'outcome': outcome,
        'timelines': timelines,
        'lanes': {edge: lanes(timelines[edge], sid) for edge in EDGES},
        'cache': cache,
        'notes': notes,
    }
    return redact(trace)
