"""The Axes of `tiktok matrix` and their Values (docs/matrix-plan.md). A vector has four blocks: the base (one of the
20 deployments, tenant x env x type), the config aspects (what a What-If changes on it), the request, the edge.
Restarted on 2026-12-08 (config_from and path removed, one fault Axis per token): older vectors do not parse.
Indices are frozen from here: append Values only."""

TENANTS = ('m6web', 'rtlhu', 'rtlde', 'rtlb2b', 'rtlnl')
# the catalogue id of each (tenant, env, type); a cell without a catalogue profile keeps <tenant>-<env>-<type>
_IDS = {('rtlb2b', 'staging', 'live'): 'rtlde-rtlb2b-staging-live', ('rtlb2b', 'staging', 'vod'): 'rtlde-rtlb2b-staging-vod'}
BASES = {_IDS.get((t, e, s), f'{t}-{e}-{s}'): (t, e, s)
         for t in TENANTS for e in ('staging', 'prod') for s in ('live', 'vod')}

AXES = [
    ('base', list(BASES)),
    # config aspects
    ('sr_revision', ['deployed', 'main']),
    ('pools', ['deployed', 'protected', 'twins_unused']),
    ('sr_mode', ['deployed', 'strict', 'optional', 'disabled']),
    ('edge_switch', ['deployed', 'on', 'off', 'absent']),
    ('geo', ['deployed', 'off', 'allowed', 'blocked_403', 'blocked_redirect']),
    ('rotation', ['steady', 'sr_first', 'edges_first', 'synced_waiting', 'active', 'none_eligible']),
    # request
    ('entry', ['sr', 'legacy-sr', 'proxylegacy-sr', 'dns_failover']),
    ('manifest', ['DASH static', 'DASH from USP', 'HLS static master', 'HLS variant', 'MSS', 'segment',
                  'DASH live', 'HLS live master', 'HLS live variant']),
    ('ip_family', ['ipv4', 'ipv6']),
    ('srtoken', ['valid', 'absent', 'unknown_key', 'tampered', 'expired', 'no_exp',
                 'other_path', 'no_r_hash', 'other_subnet', 'no_geo_ip']),
    ('sid_placement', ['as_issued', 'query_jwt', 'absent']),
    ('sid_fault', ['none', 'unknown_key', 'tampered', 'expired', 'sibling', 'dot_segment']),
    # output: one trace runs both edges, this Axis picks the Verdict
    ('edge', ['fastly', 'cloudfront']),
]
NAMES = [name for name, _ in AXES]
ASPECTS = ['sr_revision', 'pools', 'sr_mode', 'edge_switch', 'geo', 'rotation']
DERIVED = ('tenant', 'env', 'type')          # read from the base, never a coordinate

# One fault at a time: each Value of a fault Axis sets one field of the srtoken or SID the harness sends (the
# fields matrix/srtoken.py, matrix/sid.py and the Oracle Facts read); the others keep their first, valid Value.
# Two faults give the same expected refusal and each check runs on its own, so their combinations add nothing.
FIELDS = {'srtoken_present': True, 'srtoken_signature': 'valid', 'srtoken_exp': 'future',
          'srtoken_r_hash': 'this_path', 'srtoken_geo_ip': 'same_subnet',
          'sid_placement': 'as_issued', 'sid_signature': 'as_issued', 'sid_exp': 'valid', 'sid_scope': 'as_issued'}
FAULTS = {
    'srtoken': {'valid': {}, 'absent': {'srtoken_present': False},
                'unknown_key': {'srtoken_signature': 'unknown_key'}, 'tampered': {'srtoken_signature': 'tampered'},
                'expired': {'srtoken_exp': 'past'}, 'no_exp': {'srtoken_exp': 'absent'},
                'other_path': {'srtoken_r_hash': 'other_path'}, 'no_r_hash': {'srtoken_r_hash': 'absent'},
                'other_subnet': {'srtoken_geo_ip': 'other_subnet'}, 'no_geo_ip': {'srtoken_geo_ip': 'absent'}},
    'sid_placement': {v: ({} if v == 'as_issued' else {'sid_placement': v}) for v in ('as_issued', 'query_jwt', 'absent')},
    'sid_fault': {'none': {}, 'unknown_key': {'sid_signature': 'unknown_key'}, 'tampered': {'sid_signature': 'tampered'},
                  'expired': {'sid_exp': 'expired'}, 'sibling': {'sid_scope': 'sibling'},
                  'dot_segment': {'sid_scope': 'dot_segment'}},
}


def fields(c):
    """The srtoken and SID fields of a Combination (its fault Axes expanded): {srtoken_present: …, sid_scope: …}."""
    out = dict(FIELDS)
    for axis, values in FAULTS.items():
        out.update(values[c.get(axis, dict(AXES)[axis][0])])
    return out


def parse(text):
    """'0.0.0.0.6…' -> {axis name: Value, plus tenant, env and type of the base, plus the srtoken and SID fields};
    missing trailing coordinates are 0."""
    idx = [int(i) for i in text.split('.')] if text else []
    if len(idx) > len(AXES):
        raise ValueError(f'{len(idx)} coordinates for {len(AXES)} Axes')
    idx += [0] * (len(AXES) - len(idx))
    for i, (name, values) in zip(idx, AXES):
        if not 0 <= i < len(values):
            raise ValueError(f'{name}: no Value {i} (0..{len(values) - 1})')
    out = {name: values[i] for i, (name, values) in zip(idx, AXES)}
    return dict(out, **dict(zip(DERIVED, BASES[out['base']])), **fields(out))


def vector(values):
    """{axis name: Value} (unnamed Axes at index 0; tenant, env, type and the token fields ignored) -> the dotted vector."""
    unknown = set(values) - set(NAMES) - set(DERIVED) - set(FIELDS) - {'case'}
    if unknown:
        raise ValueError(f'unknown Axes: {", ".join(sorted(unknown))}')
    return '.'.join(str(vals.index(values.get(name, vals[0]))) for name, vals in AXES)


# What each Axis means and what each Value does: the reference the rules page (/rules.html) shows.
# {axis: (title, definition, {Value: description})}; a base Value describes itself (tenant env type).
DOC = {
    'base': ('Base', 'The deployment the request meets: one tenant × env × type of the catalogue, with its Stream '
             'Router, its nominal, protected and legacy edges, and its middle.',
             {b: f'{t} · {e} · {s}' for b, (t, e, s) in BASES.items()}),
    'sr_revision': ('Stream Router revision', 'The Stream Router code that runs on the base.',
                    {'deployed': 'the commit Fastly runs (autoconfig reads its src_hash)',
                     'main': 'origin/main, built once from a git archive'}),
    'pools': ('Pools', 'Which edges the Stream Router pools send a viewer to. The canary splits viewers with a '
              'rendezvous hash: a viewer is entirely on one side, so each side is one Value.',
              {'deployed': 'the pools as deployed',
               'protected': 'the canary config, every pool on the protected twins (the 1 % side)',
               'twins_unused': 'the canary config, the twins declared but the pools unmoved (the 99 % side)'}),
    'sr_mode': ('SR token mode', 'How the Stream Router checks the srtoken (tokensConfig.mode).',
                {'deployed': 'the mode the base runs', 'strict': 'every request needs a valid srtoken',
                 'optional': 'a srtoken is checked only where the configured source reads it',
                 'disabled': 'no srtoken check'}),
    'edge_switch': ('Edge switch', 'The SID validation switch of the edges: Fastly token_config.enabled, '
                    'CloudFront KVS token_config. An edge without SID validation deployed has no switch.',
                    {'deployed': 'the switch as deployed', 'on': 'validation on', 'off': 'validation off',
                     'absent': 'the switch item removed: off on both edges'}),
    'geo': ('Geo', 'The geo filter of the edges, moved around the viewer (FR, AS 3215).',
            {'deployed': 'as deployed (a filter that is on is n.a.)', 'off': 'filter off',
             'allowed': 'filter on, the viewer allowed', 'blocked_403': 'filter on, the viewer blocked with a 403',
             'blocked_redirect': 'filter on, the viewer blocked with a redirect'}),
    'rotation': ('SID key rotation', 'A phase of a SID key rotation, with test keys: the keys the SR store holds '
                 '(and which one it may sign with) and the keys the edges hold.',
                 {'steady': 'no rotation: the deployed keys',
                  'sr_first': 'the SR store has the new key, not synced: the SR signs with the current key',
                  'edges_first': 'the edges hold the new key, the SR not yet: the SR signs with the current key',
                  'synced_waiting': 'both hold the new key, activateAt not reached: the SR signs with the current key',
                  'active': 'the new key is active: the SR signs with it, the edges hold it',
                  'none_eligible': 'a second rotation before activateAt: no key is eligible, the SR falls back to '
                                   'keyRefs[0]'}),
    'entry': ('Entry point', 'The host the player calls first.',
              {'sr': 'sr-<tenant>…: the Stream Router, which redirects to an edge',
               'legacy-sr': 'legacy-sr-… (TLS 1.0+): the same Stream Router, which redirects to the legacy edges',
               'proxylegacy-sr': 'proxylegacy-sr-… (plain HTTP, a VCL proxy) in front of legacy-sr',
               'dns_failover': 'the SR is down: Route 53 answers the SR hostname with the CloudFront edge; no SID'}),
    'manifest': ('Manifest kind', 'The material requested, from the catalogue (delivery-catalog.json).',
                 {'DASH static': 'a VoD DASH manifest', 'DASH from USP': 'a VoD DASH manifest packaged by USP',
                  'HLS static master': 'a VoD HLS master playlist', 'HLS variant': 'a VoD HLS variant playlist',
                  'MSS': 'a Smooth Streaming manifest', 'segment': 'a media segment',
                  'DASH live': 'a live DASH manifest', 'HLS live master': 'a live HLS master playlist',
                  'HLS live variant': 'a live HLS variant playlist'}),
    'ip_family': ('Viewer IP family', 'The address family of the viewer.',
                  {'ipv4': 'IPv4', 'ipv6': 'IPv6 (behind proxylegacy-sr only)'}),
    'srtoken': ('srtoken', 'The srtoken the player sends to the Stream Router: valid, or with one fault.',
                {'valid': 'minted by bff-go for this path and viewer',
                 'absent': 'no srtoken where the SR reads it (a token under another name is the same)',
                 'unknown_key': 'signed with another key', 'tampered': 'the signature changed',
                 'expired': 'exp in the past', 'no_exp': 'no exp claim', 'other_path': 'r_hash of another path',
                 'no_r_hash': 'no r_hash claim', 'other_subnet': 'geo.ip of another subnet',
                 'no_geo_ip': 'no geo.ip claim'}),
    'sid_placement': ('SID placement', 'Where the request to the edge carries the SID the SR issued.',
                      {'as_issued': 'where the SR put it (the first path segment today)',
                       'query_jwt': 'moved to ?jwt=', 'absent': 'removed'}),
    'sid_fault': ('SID fault', 'The SID the request carries: as issued, or with one fault.',
                  {'none': 'as the SR issued it', 'unknown_key': 're-signed with a random key',
                   'tampered': 'the signature changed', 'expired': 're-signed with exp 60 s in the past',
                   'sibling': 'a path in a sibling directory (cmaf_other), outside the scope',
                   'dot_segment': 'a path that starts in the scope, then climbs out with %2e%2e'}),
    'edge': ('Edge', 'Which edge of the trace the Verdict is about: one trace runs both.',
             {'fastly': 'the Fastly edge', 'cloudfront': 'the CloudFront edge'}),
}
