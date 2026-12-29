"""Oracle of `tiktok matrix`: what the pipeline MUST answer to one Combination, written from intent
(docs/adr/0001-scenario-matrix.md), never from what the code does.

Each rule carries its formula, the text the team reviews and every Verdict cites, next to the Python
predicate that applies it. Rules are tried hop by hop, in pipeline order; within a hop exactly one rule
holds (checked), and the rules of a hop say explicitly when they apply: no catch-all. `python3 -m matrix.oracle` prints the table for review.
"""
from dataclasses import dataclass
from typing import Callable

SERVED, REFUSED, BYPASS, PASS = 'served', 'refused', 'accepted bypass', 'pass'


@dataclass(frozen=True)
class Facts:
    """One Combination resolved against its base and aspects: the Axis Values plus the deployed config they select."""
    entry: str = 'sr'                     # sr | legacy | proxylegacy | dns_failover
    sr_mode: str = 'strict'               # effective mode: strict | optional | disabled
    sr_route: bool = True                 # routing resolves to a pool host (else hard fallback)
    sid_issued: bool = True               # the chosen host carries a sidConfig
    srtoken_present: bool = True          # the request carries a srtoken where an SR source reads it
    srtoken_signature: str = 'valid'      # valid | unknown_key | tampered
    srtoken_exp: str = 'future'           # future | past | absent
    srtoken_r_hash: str = 'this_path'     # this_path | other_path | absent
    srtoken_geo_ip: str = 'same_subnet'   # same_subnet | other_subnet | absent (viewer IP, not the proxy's)
    geo: str = 'off'                      # off | allowed | blocked_403 | blocked_redirect (effective)
    edge_equipped: bool = True            # the edge runs SID validation (Fastly token_config, CloudFront function): config, not a switch
    edge_validation: bool = True          # effective switch (absent = off on both edges)
    protected: bool = True                # the path is content the edge must protect (intent, not its config)
    sid_placement: str = 'as_issued'      # as_issued | path | query_jwt | absent
    sid_signature: str = 'as_issued'      # as_issued | unknown_key | tampered
    sid_exp: str = 'valid'                # valid | expired
    sid_scope: str = 'as_issued'          # as_issued | sibling | dot_segment


# What each Fact means: the reference the rules page shows next to its domain
FACT_DOC = {
    'entry': 'the entry point of the request (the entry Axis)',
    'sr_mode': 'the srtoken mode the Stream Router runs (sr_mode Axis; deployed reads the base)',
    'sr_route': 'the Stream Router routing resolves to a pool host (else a hard fallback)',
    'sid_issued': 'the host the Stream Router chose has a sidConfig: the SR issues a SID',
    'srtoken_present': 'the request carries a srtoken where a source of the SR reads it (a token elsewhere is unseen)', 'srtoken_signature': 'the srtoken signature',
    'srtoken_exp': 'the srtoken expiry claim', 'srtoken_r_hash': 'the srtoken path binding claim',
    'srtoken_geo_ip': 'the srtoken viewer address claim',
    'geo': 'the effective geo filter of the edge for this viewer',
    'edge_equipped': 'the edge runs SID validation at all (Fastly token_config, CloudFront function)',
    'edge_validation': 'the effective SID validation switch of the edge (absent = off)',
    'protected': 'the path is content the edge must protect (intent, not the edge config)',
    'sid_placement': 'where the SID is sent', 'sid_signature': 'the SID signature', 'sid_exp': 'the SID expiry',
    'sid_scope': 'the requested path against the SID scope',
}

# The helper predicates the rules use, as formulas over the Facts
PREDICATES = [
    ('srtoken_valid', 'srtoken_present ∧ srtoken_signature = valid ∧ srtoken_exp = future '
                      '∧ srtoken_r_hash = this_path ∧ srtoken_geo_ip = same_subnet'),
    ('srtoken_checked', 'sr_mode ∈ {strict, optional} ∧ srtoken_present'),
    ('sr_lets_through', '(sr_mode ≠ strict ∧ ¬srtoken_checked) ∨ srtoken_valid'),
    ('geo_blocks', 'geo ∈ {blocked_403, blocked_redirect}'),
    ('validates', 'edge_validation ∨ ¬edge_equipped'),
    ('sid_out_of_path', 'sid_placement = absent'),
    ('sid_forged', 'sid_signature ≠ as_issued ∨ sid_exp = expired ∨ sid_scope ≠ as_issued'),
    ('sid_altered', 'sid_out_of_path ∨ sid_forged'),
]

# every Value each Fact can take: the domain the coverage test and the rules page (matrix/ruletable.py) enumerate
DOMAINS = {'entry': ['sr', 'legacy', 'proxylegacy', 'dns_failover'], 'sr_mode': ['strict', 'optional', 'disabled'],
           'sr_route': [True, False], 'sid_issued': [True, False],
           'srtoken_present': [True, False], 'srtoken_signature': ['valid', 'unknown_key', 'tampered'],
           'srtoken_exp': ['future', 'past', 'absent'], 'srtoken_r_hash': ['this_path', 'other_path', 'absent'],
           'srtoken_geo_ip': ['same_subnet', 'other_subnet', 'absent'],
           'geo': ['off', 'allowed', 'blocked_403', 'blocked_redirect'], 'edge_equipped': [True, False],
           'edge_validation': [True, False], 'protected': [True, False],
           'sid_placement': ['as_issued', 'path', 'query_jwt', 'absent'], 'sid_signature': ['as_issued', 'unknown_key', 'tampered'],
           'sid_exp': ['valid', 'expired'], 'sid_scope': ['as_issued', 'sibling', 'dot_segment']}


@dataclass(frozen=True)
class Rule:
    id: str
    hop: str
    formula: str                          # the condition over the Facts and PREDICATES (test_matrix_oracle checks it)
    holds: Callable[[Facts], bool]
    outcome: str                          # SERVED | REFUSED | BYPASS | PASS (go on to the next hop)
    status: tuple = ()                    # expected HTTP statuses when the rule decides
    note: str = ''                        # what the rule means, in words


def srtoken_valid(f):
    return (f.srtoken_present and f.srtoken_signature == 'valid' and f.srtoken_exp == 'future'
            and f.srtoken_r_hash == 'this_path' and f.srtoken_geo_ip == 'same_subnet')


def sid_forged(f):
    """The viewer altered the SID SR issued: another key, a tampered signature, past expiry or another scope."""
    return f.sid_signature != 'as_issued' or f.sid_exp == 'expired' or f.sid_scope != 'as_issued'


def sid_out_of_path(f):
    """The viewer removed the SID. In the path or in `?jwt=` it is checked alike on both edges (cdn-video #326,
    which reverses the path-only decision of 2026-11-04)."""
    return f.sid_placement == 'absent'


def sid_altered(f):
    """The viewer removed or forged the SID. A SID that SR did not issue (no sidConfig) is not an alteration."""
    return sid_out_of_path(f) or sid_forged(f)


def validates(f):
    """The edge must check the SID: its switch when it is equipped; unequipped, always (the nominal prod edges, which never
    get the SID configs, are not judged at the edge: engine.judge)."""
    return f.edge_validation or not f.edge_equipped


def srtoken_checked(f):
    """Stream Router validates the srtoken when it is strict or optional and a token sits where an enabled source
    reads it: a token elsewhere is not seen (auth.go validateAuth); disabled never."""
    return f.sr_mode in ('strict', 'optional') and f.srtoken_present


def sr_lets_through(f):
    return f.sr_mode != 'strict' and not srtoken_checked(f) or srtoken_valid(f)


def geo_blocks(f):
    return f.geo in ('blocked_403', 'blocked_redirect')


RULES = [
    Rule('R-SR-1', 'stream-router', 'sr_mode = strict ∧ ¬srtoken_present',
         lambda f: f.sr_mode == 'strict' and not f.srtoken_present, REFUSED, (498,),
         note='a strict Stream Router refuses a request without srtoken'),
    Rule('R-SR-2', 'stream-router', 'srtoken_checked ∧ ¬srtoken_valid',
         lambda f: srtoken_checked(f) and not srtoken_valid(f), REFUSED, (498,),
         note='a srtoken the Stream Router checks and finds invalid is refused'),
    Rule('R-SR-3', 'stream-router', 'sr_lets_through ∧ ¬sr_route',
         lambda f: sr_lets_through(f) and not f.sr_route, BYPASS, (302,),
         note='no pool host: a hard fallback redirect without SID, an accepted bypass'),
    Rule('R-SR-4', 'stream-router', 'sr_lets_through ∧ sr_route',
         lambda f: sr_lets_through(f) and f.sr_route, PASS, (302,),
         note='a redirect to the chosen edge, with a SID if and only if that host has a sidConfig'),

    Rule('R-ED-1', 'edge', 'geo = blocked_403',
         lambda f: f.geo == 'blocked_403', REFUSED, (403,), note='the geo filter blocks the viewer'),
    Rule('R-ED-2', 'edge', 'geo = blocked_redirect',
         lambda f: f.geo == 'blocked_redirect', REFUSED, (302,),
         note='the geo filter sends the viewer to the redirection URL'),
    Rule('R-E-1', 'edge', 'entry = dns_failover ∧ ¬geo_blocks',
         lambda f: f.entry == 'dns_failover' and not geo_blocks(f), BYPASS, (200,),
         note='the DNS failover serves without SID: an accepted bypass (geo still applies)'),
    Rule('R-ED-3', 'edge', 'entry ≠ dns_failover ∧ ¬geo_blocks ∧ validates ∧ protected ∧ sid_out_of_path',
         lambda f: f.entry != 'dns_failover' and not geo_blocks(f) and validates(f) and f.protected and sid_out_of_path(f),
         REFUSED, (403,), note='an edge that must validate refuses protected content without SID'),
    Rule('R-ED-4', 'edge',
         'entry ≠ dns_failover ∧ ¬geo_blocks ∧ validates ∧ protected ∧ ¬sid_out_of_path ∧ sid_forged',
         lambda f: (f.entry != 'dns_failover' and not geo_blocks(f) and validates(f) and f.protected
                    and not sid_out_of_path(f) and sid_forged(f)),
         REFUSED, (403,), note='an edge that must validate refuses a forged SID (path or ?jwt=): another key, '
                               'a changed signature, a past exp, another scope'),
    # a SID as SR issued it (or none, when SR issues none) is always accepted: in every rotation phase, the edge
    # holds the key SR signs with (the interlock), and an edge validates only once SR issues its SIDs (rollout order)
    Rule('R-ED-5', 'edge',
         'entry ≠ dns_failover ∧ ¬geo_blocks ∧ (¬protected ∨ (edge_equipped ∧ ¬edge_validation) ∨ (validates ∧ ¬sid_altered))',
         lambda f: (f.entry != 'dns_failover' and not geo_blocks(f)
                    and (not f.protected or (f.edge_equipped and not f.edge_validation) or (validates(f) and not sid_altered(f)))),
         PASS, note='the edge forwards to the middle: content it does not protect, validation off, or a SID as issued'),

    Rule('R-MO-1', 'middle', 'true', lambda f: True, SERVED, (200,), note='the middle serves the manifest'),
]
HOPS = ['stream-router', 'edge', 'middle']


@dataclass(frozen=True)
class Postcondition:
    """A property every served manifest must have; checked on the observed response."""
    id: str
    formula: str
    holds: Callable[[dict], bool]   # observed: {'sid': bool, 'cache_control': str, 'refs_without_sid': int}


POSTCONDITIONS = [
    Postcondition('P-1', 'served ∧ SID in the request ⇒ Cache-Control ∋ no-store ∨ private (I6)',
                  lambda o: not o['sid'] or any(t in o['cache_control'] for t in ('no-store', 'private'))),
    Postcondition('P-2', 'served ∧ SID in the request ⇒ no absolute path or absolute URL reference without the SID (I4)',
                  lambda o: not o['sid'] or o['refs_without_sid'] == 0),
]


@dataclass(frozen=True)
class Expectation:
    outcome: str
    status: tuple
    rule: Rule


def expect(f: Facts) -> Expectation:
    """Hop by hop, exactly one rule holds; a hop that answers PASS hands over to the next one."""
    for hop in HOPS:
        if hop == 'stream-router' and f.entry == 'dns_failover':
            continue
        held = [r for r in RULES if r.hop == hop and r.holds(f)]
        if len(held) != 1:
            raise AssertionError(f'{hop}: {len(held)} rules hold for {f} ({[r.id for r in held]})')
        if held and held[0].outcome != PASS:
            return Expectation(held[0].outcome, held[0].status, held[0])
    raise AssertionError('the middle hop always decides')


def render():
    """The review table: one line per rule, in evaluation order."""
    lines = ['| Rule | Hop | Formula | Outcome | Status | Meaning |', '|---|---|---|---|---|---|']
    for r in RULES:
        lines.append(f"| {r.id} | {r.hop} | `{r.formula}` | {r.outcome} | {', '.join(map(str, r.status)) or '–'} | {r.note} |")
    lines += ['', '| Predicate | Formula |', '|---|---|'] + [f'| {n} | `{f}` |' for n, f in PREDICATES]
    lines += ['', '| Post-condition | Formula |', '|---|---|']
    lines += [f'| {p.id} | `{p.formula}` |' for p in POSTCONDITIONS]
    return '\n'.join(lines)


if __name__ == '__main__':
    print(render())
