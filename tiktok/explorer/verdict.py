"""The verdict of a trace: the status the player gets, the node that decided it, why, and how faithful the run is.

A trace (the Tracer's /api/trace result) has one timeline per edge lane. The verdict reads the lane the Stream Router
chose. Pure functions, no I/O.
"""
import re

JWT = re.compile(r'eyJ[\w-]+\.[\w-]+\.[\w-]+')
STALE_SR = 'main.wasm was built'


def lane_of(trace, lane=None):
    if lane:
        return lane
    if (trace.get('input') or {}).get('route') == 'dns_failover':
        return 'cloudfront'
    return trace.get('chosen') or 'cloudfront'


def node_of(step, trace, lane):
    """The topology node id of one step."""
    hop, env, rule = step['hop'], step.get('env') or {}, step.get('rule') or {}
    if hop in ('player', 'proxylegacy', 'sr'):
        return hop
    if hop in ('fastly', 'cloudfront'):
        return (trace.get('hosts') or {}).get(hop) or hop
    if hop == 'middle':
        if rule.get('label') == 'Lambda@Edge':
            return 'lambda:' + rule.get('detail', '')
        return middle_host(trace, lane) or 'middle'
    if hop == 'origin':
        host = next((s['env'].get('origin_host') for s in trace['timelines'][lane]
                     if s['hop'] == 'middle' and (s.get('env') or {}).get('origin_host')), None)
        return 'origin:' + host if host else 'origin'
    return hop


def middle_host(trace, lane):
    for s in trace['timelines'][lane]:
        env = s.get('env') or {}
        if s['hop'] in ('cloudfront', 'fastly') and env.get('origin_host'):
            return env['origin_host']
        if s['hop'] == 'middle' and s['part'] == 'received' and env.get('host'):
            return env['host']
    return None


def path_of(trace, lane, topology=None):
    """The node ids the request crossed, in order; the origin group and Origin Shield come from the topology."""
    out = []
    failover = (trace.get('input') or {}).get('route') == 'dns_failover'
    for s in trace['timelines'][lane]:
        if s['hop'] == 'player' and s['part'] == 'response' or failover and s['hop'] == 'sr':
            continue
        n = node_of(s, trace, lane)
        if n not in out:                            # the way back (deliver steps) crosses the same nodes again
            out.append(n)
    if topology and out and out[-1].startswith('origin:') and not any(n.startswith('lambda:') for n in out):
        links = topology['links']
        into = lambda nid: [l['from'] for l in links if l['to'] == nid and l['kind'] in ('fetch', 'failover')]
        via, cur = [], out[-1]
        for _ in range(2):                          # origin <- shield <- group
            up = [n for n in into(cur) if n.startswith(('shield:', 'group:'))]
            if not up:
                break
            cur = up[0]
            via.insert(0, cur)
        out[-1:-1] = via
    return out


def _decider(steps, status, skip=('player',)):
    """(index, kind) of the step that decided the answer; `skip`: hops that never decide (the SR a DNS failover bypasses)."""
    blocked = [i for i, s in enumerate(steps) if s.get('status') == 'blocked' and s['hop'] not in skip]
    if blocked:
        i = blocked[0]
        hop = steps[i]['hop']
        for k in range(i - 1, -1, -1):              # Fastly: a recv snippet sets the error status, then vcl_error runs
            if steps[k]['hop'] != hop:
                break
            if 'status' in (steps[k].get('changes') or []):
                return k, 'refused'
        return i, 'refused'
    if status and status >= 400:
        for i, s in enumerate(steps):
            if ((s.get('env') or {}).get('status') or 0) >= 400:
                return i, 'refused'
    for i, s in enumerate(steps):                   # a Lambda@Edge that answers in place of CloudFront
        if (s.get('rule') or {}).get('label') == 'Lambda@Edge' and 'answers in place' in (s.get('summary') or ''):
            return i, 'served'
    for i, s in enumerate(steps):
        if s['hop'] == 'origin':
            return i, 'served'
    edge = [i for i, s in enumerate(steps) if s['hop'] in ('fastly', 'cloudfront')]
    return (edge[-1] if edge else len(steps) - 1), 'served'


def _sources(step):
    return [f'{s.get("label")}' + (f':{s["line"]}' if s.get('line') else '') for s in step.get('sources') or []]


def mask(text):
    return JWT.sub('⟨SID⟩', text or '')


def verdict(trace, lane=None, topology=None):
    """{status, lane, decided_by: {node, hop, part, title}, kind, reason, evidence, path, fidelity, faithful}."""
    lane = lane_of(trace, lane)
    steps = trace['timelines'][lane]
    outcome = (trace.get('outcome') or {}).get(lane) or {}
    status = outcome.get('status')
    sr = trace.get('stream_router') or {}
    failover = (trace.get('input') or {}).get('route') == 'dns_failover'
    i, kind = _decider(steps, status, ('player', 'sr') if failover else ('player',))
    step = steps[i]
    node = node_of(step, trace, lane)
    rule = step.get('rule') or {}
    if step['hop'] == 'sr':
        parts = (sr.get('decision') or '').split('|')
        reason = f'Stream Router answers {sr.get("status")}: ' + ' · '.join(p for p in parts[:2] if p)
    elif kind == 'refused' and step['hop'] == 'fastly' and 'status' in (step.get('changes') or []):
        reason = f'{step["title"]} sets the status {status}, then vcl_error answers'
    elif kind == 'refused' and step['hop'] == 'origin':
        reason = f'the origin answers {status}'
    elif kind == 'refused':
        reason = mask(step.get('summary')) or f'{step["title"]} answers {status}'
    else:
        reason = mask(step.get('summary')) or f'{step["title"]} answers {status}'
    evidence = [[rule.get('label'), rule.get('detail')]] if rule.get('label') else []
    evidence += [['source', s] for s in _sources(step)]
    claims = (trace.get('sid') or {}).get('claims') or {}
    if claims.get('scope'):
        evidence.append(['SID scope', claims['scope'] + (f' + {claims["scope2"]}' if claims.get('scope2') else '')])
    if sr.get('decision'):
        evidence.append(['SR decision', sr['decision']])
    fidelity = fidelity_of(trace, lane, kind, step)
    return {'status': status, 'lane': lane, 'kind': kind, 'reason': reason, 'evidence': evidence,
            'decided_by': {'node': node, 'hop': step['hop'], 'part': step['part'], 'title': step['title'],
                           'index': i},
            'path': path_of(trace, lane, topology), 'chosen': trace.get('chosen'),
            'chosen_host': trace.get('chosen_host'), 'fidelity': fidelity,
            'faithful': not any(f['level'] == 'substituted' for f in fidelity)}


def fidelity_of(trace, lane, kind, step):
    """What makes this run differ from the deployed system: never hidden, never silent."""
    out = []
    chosen, hosts = trace.get('chosen_host'), trace.get('hosts') or {}
    route = (trace.get('input') or {}).get('route')
    if chosen and route != 'dns_failover' and chosen not in hosts.values():
        out.append({'level': 'substituted', 'node': chosen,
                    'text': f'Not the deployed path: the Stream Router sends this request to {chosen}, but this '
                            f'profile holds the config of {hosts.get(lane)} only. The trace ran {hosts.get(lane)} '
                            'in its place.'})
    for note in trace.get('notes') or []:
        if STALE_SR in note:
            out.append({'level': 'warning', 'node': 'sr', 'text': note})
    overrides = (trace.get('input') or {}).get('overrides') or {}
    whatif = [f'kvs {k}' for k in overrides.get('cloudfront') or {}]
    whatif += [f'{t}.{k}' for t, items in (overrides.get('fastly') or {}).items() for k in items]
    whatif += [f'SR {k}' for k in overrides.get('stream_router') or {}]
    whatif += [f'SR secret {k}' for k in overrides.get('stream_router_secrets') or {}]
    if overrides.get('stream_router_wasm'):
        whatif.append('SR binary ' + overrides['stream_router_wasm'].split('/')[-1])
    if whatif:
        out.append({'level': 'what-if', 'node': None, 'text': 'values that are not deployed: ' + ', '.join(whatif)})
    if (trace.get('input') or {}).get('origin') == 'stub' and (kind == 'served' or step['hop'] == 'origin'):
        out.append({'level': 'info', 'node': 'origin', 'text': 'stub origin: the origin answer is synthetic'})
    return out


def annotate(trace):
    """Every step gets the topology node it belongs to (the browser groups the steps by node)."""
    for lane, steps in (trace.get('timelines') or {}).items():
        for step in steps:
            step['node'] = node_of(step, trace, lane)
    return trace


def body_of(trace, lane):
    """The last body the lane recorded: what the player receives (the Fastly lane records the middle's)."""
    body = None
    for s in trace['timelines'][lane]:
        if (s.get('env') or {}).get('body') is not None:
            body = s['env']['body']
    return body


def edge_url(trace, lane):
    """The URL the player asked the edge: https://<chosen host><path with the SID>."""
    for s in trace['timelines'][lane]:
        if s['hop'] in ('fastly', 'cloudfront') and (s.get('env') or {}).get('url'):
            chosen = trace.get('chosen_host') if trace.get('chosen') == lane else None
            host = chosen or (trace.get('hosts') or {}).get(lane)
            return f'https://{host}{s["env"]["url"]}'
    return None


def diff(a, b):
    """What changes between two verdicts of the same request (before / after)."""
    keys = ('status', 'kind', 'reason')
    changed = {k: [a.get(k), b.get(k)] for k in keys if a.get(k) != b.get(k)}
    if a['decided_by']['node'] != b['decided_by']['node']:
        changed['decided_by'] = [a['decided_by']['node'], b['decided_by']['node']]
    pa, pb = a.get('path') or [], b.get('path') or []
    return {'changed': bool(changed), 'fields': changed,
            'only_before': [n for n in pa if n not in pb], 'only_after': [n for n in pb if n not in pa]}
