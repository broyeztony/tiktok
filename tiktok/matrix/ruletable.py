"""The Oracle rules as a table: one row per set of Axis Values that makes a rule hold, one column per Axis.

Computed from the rule predicates themselves, never written by hand: each predicate runs on a probe Facts object that
branches on every Fact it reads, so the rows are exact (every Facts on which a rule holds matches one of its rows, and
only those). `python3 -m matrix.ruletable` prints the JSON the Explorer's /rules.html page reads (/api/rules).
"""
import functools
import itertools
import json

from . import axes, oracle
from .engine import FACT_ENTRY, FIXED_FACTS

# An Axis the Oracle reads: for each Value, the Fact values it gives ({Fact: [values]}; "deployed" gives what the
# base runs: several values). A fault Axis names only the field it changes; the other fields stay valid.
def _fault(axis):
    return {v: {f: [x] for f, x in axes.fields({axis: v}).items() if x != axes.FIELDS[f]} for v in dict(axes.AXES)[axis]}


READ = {
    'entry': {v: {'entry': [f]} for v, f in FACT_ENTRY.items()},
    'sr_mode': {'deployed': {'sr_mode': ['strict', 'optional', 'disabled']}, 'strict': {'sr_mode': ['strict']},
                'optional': {'sr_mode': ['optional']}, 'disabled': {'sr_mode': ['disabled']}},
    # an edge without SID validation deployed has no switch: edge_validation is false whatever the Value
    'edge_switch': {'deployed': {'edge_validation': [True, False]}, 'on': {'edge_validation': [True]},
                    'off': {'edge_validation': [False]}, 'absent': {'edge_validation': [False]}},
    # a deployed geo filter that is on is n.a. (engine.Base.geo): deployed judges only "off"
    'geo': {'deployed': {'geo': ['off']}, **{v: {'geo': [v]} for v in ('off', 'allowed', 'blocked_403', 'blocked_redirect')}},
    **{a: _fault(a) for a in axes.FAULTS},
}
# the Facts each read Axis sets (a fault Axis: every field it can change)
SETS = {a: sorted({f for facts in m.values() for f in facts}, key=list(oracle.DOMAINS).index) for a, m in READ.items()}

# Facts that no Axis sets: the base config the request meets
FROM_BASE = {'sid_issued': 'the host the Stream Router chose has a sidConfig (the SR issues a SID)',
             'edge_equipped': 'the edge runs SID validation (Fastly token_config, CloudFront function)'}

# The Axes the Oracle does not read: what they change, through which Facts
INDIRECT = {
    'base': 'the deployment: its Stream Router config and edges give sr_mode (deployed), sid_issued, edge_equipped',
    'sr_revision': 'the Stream Router code the base runs: what it answers, not what it must answer',
    'pools': 'which edges the Stream Router picks (protected or nominal): sid_issued, edge_equipped; a nominal prod '
             'edge gets no edge rule (SR hop only)',
    'rotation': 'the SID keys of the SR and of the edges: a SID as issued must pass in every phase (R-ED-5)',
    'manifest': 'the material; every material is protected content (protected = yes)',
    'ip_family': 'the viewer address family (proxylegacy-sr only): the same expectation',
    'edge': 'which edge of the trace gives the Verdict; dns_failover is CloudFront only',
}


class _Branch(Exception):
    pass


class _Probe:
    """A Facts stand-in: a Fact not assigned yet stops the predicate, which runs again once per Value of it."""
    def __init__(self, assigned):
        self._assigned = assigned

    def __getattr__(self, name):
        if name in self._assigned:
            return self._assigned[name]
        if name not in oracle.DOMAINS:
            raise AttributeError(name)
        raise _Branch(name)


def leaves(predicate, fixed):
    """[(partial assignment, holds)]: the paths of the predicate, each with the Facts it read on the way."""
    out, stack = [], [dict(fixed)]
    while stack:
        assigned = stack.pop()
        try:
            out.append((assigned, bool(predicate(_Probe(assigned)))))
        except _Branch as branch:
            name = branch.args[0]
            stack += [dict(assigned, **{name: v}) for v in reversed(oracle.DOMAINS[name])]
    return out


def rows(predicate, fixed=FIXED_FACTS):
    """An exact cover of the Facts on which the predicate holds: [{Fact: [Values]}], an absent Fact is any Value. Rows
    may overlap: each true path is widened to every Value that keeps it true, then a row inside another is dropped.
    The fixed Facts are pinned, so a rule that needs another value of them has no row."""
    free = [n for n in oracle.DOMAINS if n not in fixed]
    paths = leaves(predicate, fixed)
    false = [a for a, holds in paths if not holds]

    def true_only(cube):                            # no false path meets the cube
        return not any(all(a[n] in cube[n] for n in free if n in a) for a in false)

    cubes = []
    for a, holds in paths:
        if not holds:
            continue
        cube = {n: {a[n]} if n in a else set(oracle.DOMAINS[n]) for n in free}
        for n in free:
            for v in oracle.DOMAINS[n]:
                if v not in cube[n] and true_only(dict(cube, **{n: cube[n] | {v}})):
                    cube[n] = cube[n] | {v}
        cubes.append(cube)
    kept = []
    for i, c in enumerate(cubes):
        inside = [k for k, d in enumerate(cubes) if k != i and all(c[n] <= d[n] for n in free)
                  and (c != d or k < i)]
        if not inside:
            kept.append(c)
    order = {n: {v: k for k, v in enumerate(oracle.DOMAINS[n])} for n in free}
    out = [{n: sorted(c[n], key=order[n].get) for n in free if len(c[n]) < len(oracle.DOMAINS[n])} for c in kept]
    return sorted(out, key=lambda r: [tuple(order[n][v] for v in r.get(n, oracle.DOMAINS[n])) for n in free])


@functools.cache                                    # about 1 s; the rules change only with the code
def table():
    """What /rules.html shows: the hops, the rules (formula, meaning, exact rows, expectation), the predicates and
    post-conditions, the Facts, and every Axis with its definition, its Values and how the Oracle reads it."""
    hops = []
    for k, hop in enumerate(oracle.HOPS):
        before = [r.id for r in oracle.RULES if k and r.hop == oracle.HOPS[k - 1] and r.outcome == oracle.PASS]
        hops.append({'hop': hop, 'after': before})
    setters = {f: a for a, fs in SETS.items() for f in fs}
    out_axes = []
    for k, (name, values) in enumerate(axes.AXES):
        title, definition, docs = axes.DOC[name]
        out_axes.append({'axis': name, 'index': k, 'block': block(name), 'title': title, 'definition': definition,
                         'facts': SETS.get(name, []), 'indirect': INDIRECT.get(name),
                         'values': [{'value': v, 'index': i, 'doc': docs[v], 'facts': READ.get(name, {}).get(v)}
                                    for i, v in enumerate(values)]})
    return {
        'hops': hops,
        'rules': [{'id': r.id, 'hop': r.hop, 'formula': r.formula, 'note': r.note, 'outcome': r.outcome,
                   'status': list(r.status), 'rows': rows(r.holds), 'never': never(r)} for r in oracle.RULES],
        'predicates': [{'name': n, 'formula': f} for n, f in oracle.PREDICATES],
        'postconditions': [{'id': p.id, 'formula': p.formula} for p in oracle.POSTCONDITIONS],
        'facts': [{'fact': f, 'doc': oracle.FACT_DOC[f], 'values': oracle.DOMAINS[f],
                   'axis': setters.get(f), 'base': FROM_BASE.get(f),
                   'fixed': FIXED_FACTS.get(f)} for f in oracle.DOMAINS],
        'axes': out_axes,
    }


def never(rule):
    """A rule without rows: the fixed Facts it needs another value of ({Fact: [Values]}); {} when it has rows."""
    if rows(rule.holds):
        return {}
    return {n: v for row in rows(rule.holds, fixed={}) for n, v in row.items() if n in FIXED_FACTS}


def block(axis):
    if axis == 'base':
        return 'base'
    if axis in axes.ASPECTS:
        return 'aspect'
    return 'output' if axis == 'edge' else 'request'


def _facts(assignment):
    """{Fact: set of values} that an assignment of the read Axes gives (a field no fault Axis changes keeps its valid
    value; a Fact the base gives is absent: any value)."""
    out = {f: {v} for f, v in axes.FIELDS.items()}
    for axis, v in assignment.items():
        out.update({f: set(vals) for f, vals in READ[axis][v].items()})
    return out


def _inside(facts, row):
    return all(facts.get(f, set(oracle.DOMAINS[f])) <= set(vals) for f, vals in row.items())


@functools.cache
def cases():
    """[(case id, {read Axis: Value})]: one witness per rule row (the assignment inside the row with the fewest Values
    off their first), then its neighbours (one read Axis moved: the boundary of the row). The first id wins."""
    names = list(READ)
    defaults = {a: dict(axes.AXES)[a][0] for a in names}
    every = [dict(zip(names, vs)) for vs in itertools.product(*(dict(axes.AXES)[a] for a in names))]
    every.sort(key=lambda a: sum(v != defaults[n] for n, v in a.items()))
    facts = [_facts(a) for a in every]
    out, seen = [], set()

    def add(case, a):
        key = tuple(a.values())
        if key not in seen:
            seen.add(key)
            out.append((case, a))
    witnesses = []
    for r in oracle.RULES:
        for i, row in enumerate(rows(r.holds)):
            witness = next((a for a, f in zip(every, facts) if _inside(f, row)), None)
            if witness is not None:                 # None: the row needs a base Fact (edge_equipped) no Axis sets
                witnesses.append((f'{r.id}#{i}', witness))
                add(f'{r.id}#{i}', witness)
    for case, witness in witnesses:
        for n in names:
            for v in dict(axes.AXES)[n]:
                if v != witness[n]:
                    add(f'{case}~{n}={v}', dict(witness, **{n: v}))
    return out


if __name__ == '__main__':
    print(json.dumps(table(), indent=1))
