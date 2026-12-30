"""The Matrix screen (static/matrix.html): the runs of `tiktok matrix`, their Verdicts per profile and the clusters
of violations, and *Open in Tracer*, which replays one Combination in this Tracer."""
import collections
import csv
import glob
import json
import os

from tiktok.matrix import axes, causes, engine, oracle

OK = {'pass', 'pass (SR only)'}                 # Verdicts the clusters leave out


def runs(directory):
    """Every run, newest first: its TSV name and, when the run finished, its counts (`run-<date>.json`)."""
    out = []
    for tsv in sorted(glob.glob(os.path.join(directory, 'run-*.tsv')), reverse=True):
        meta = {}
        if os.path.exists(tsv[:-4] + '.json'):
            with open(tsv[:-4] + '.json') as f:
                meta = json.load(f)
        out.append({'name': os.path.basename(tsv), 'finished': bool(meta), 'traces': meta.get('traces'),
                    'counts': meta.get('counts')})
    return out


VERDICTS = {
    'pass': 'the chain answered what the intent expects',
    'pass (SR only)': 'Stream Router answered as expected; the edge after it is not simulated (legacy edges)',
    'n.a.': 'not traced: the Tracer cannot reproduce this Combination on this profile (the row says why)',
    'refused wrongly': 'a viewer the intent serves was refused (4xx)',
    'served wrongly': 'a request the intent refuses was served',
    'wrong answer': 'refused or served as expected, but not with the expected status or by the expected hop',
    'harness error': 'the harness failed (trace or profile setup), not a Verdict on the chain',
    # runs before 2026-11-25 only: the Oracle now judges both states (pass or a violation)
    'forbidden state': 'old runs: a state the Axes forced, not judged (now judged by R-ED-5, or n.a. when the '
                       'rollout order excludes it)',
    'forbidden state (deployed)': 'old runs: an edge without SID validation (now SR only on the nominal prod '
                                  'edges, R-ED-3/4 elsewhere)',
}
DEFAULTS = {name: values[0] for name, values in axes.AXES}
CONTEXT = ('base', 'tenant', 'env', 'type', 'edge')     # shown as the cluster's profile and edge


def describe(c):
    """A Combination for a human: entry and material, then every Axis off its default ('nominal' when none)."""
    faults = [f'{n} = {v}' for n, v in c.items() if n in DEFAULTS and n not in CONTEXT + ('entry', 'manifest')
              and v != DEFAULTS[n]]
    return f'{c["entry"]} · {c["manifest"]} · ' + (', '.join(faults) or 'nominal (every other Axis at its default)')


def _rows(directory, name):
    if os.path.basename(name) != name or not name.startswith('run-') or not name.endswith('.tsv'):
        raise ValueError('Expected a run name from /api/matrix/runs')
    with open(os.path.join(directory, name)) as f:
        for r in csv.DictReader(f, delimiter='\t'):
            yield axes.parse(r['vector']), r


def profile_label(c):
    """The base and its session aspects off their default: 'm6web-prod-live · pools=protected'."""
    return c['base'] + ''.join(f' · {k}={c[k]}' for k in engine.DEFAULT_ASPECTS if c[k] != DEFAULTS[k])


def _key(c, r):
    cause = causes.explain(c, r)
    return (profile_label(c), r['edge'], r['rule'], r['verdict'], r['expected'],
            r['observed'], cause.id)


def summary(directory, name):
    """{profiles: {"<base>[ · <aspect>=<value>]": {Verdict: rows}}, by_rule: {profile: {Verdict: {rule: rows}}},
    clusters: [violation rows grouped by profile, edge, rule, Verdict, expected, observed and cause, most first]}."""
    profiles = collections.defaultdict(collections.Counter)
    by_rule = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    clusters, example = collections.Counter(), {}
    for c, r in _rows(directory, name):
        profile = profile_label(c)
        profiles[profile][r['verdict']] += 1
        by_rule[profile][r['verdict']][r['rule']] += 1
        if r['verdict'] in OK:
            continue
        key = _key(c, r)
        clusters[key] += 1
        example.setdefault(key, r['vector'])
    fields = ('profile', 'edge', 'rule', 'verdict', 'expected', 'observed')
    known = {cause.id: cause for cause in causes.CAUSES + [causes.UNEXPLAINED, causes.NOT_TRACED]}
    return {'profiles': {p: dict(v) for p, v in sorted(profiles.items())},
            'by_rule': {p: {v: dict(rules) for v, rules in verdicts.items()} for p, verdicts in by_rule.items()},
            'clusters': [dict(zip(fields, key), count=n, vector=example[key], label=describe(axes.parse(example[key])),
                              cause={k: getattr(known[key[6]], k) for k in ('id', 'status', 'text', 'ref')})
                         for key, n in clusters.most_common()]}


def cluster(directory, name, index, limit=200):
    """One cluster of summary(): its rule, the Axes constant across its rows and those that vary (with counts),
    and its Combinations, each described for a human."""
    target = summary(directory, name)['clusters'][int(index)]
    key = tuple(target[k] for k in ('profile', 'edge', 'rule', 'verdict', 'expected', 'observed')) + (target['cause']['id'],)
    members = [(c, r['vector']) for c, r in _rows(directory, name) if r['verdict'] not in OK and _key(c, r) == key]
    values = {n: collections.Counter(c[n] for c, _ in members) for n in axes.NAMES if n not in CONTEXT}
    rule = next((x for x in oracle.RULES if x.id == target['rule']), None)
    return {**target, 'rule_formula': rule.formula if rule else None,
            'constant': {n: next(iter(v)) for n, v in values.items() if len(v) == 1},
            'varying': {n: dict(v.most_common()) for n, v in values.items() if len(v) > 1},
            'combinations': [{'vector': v, 'label': describe(c)} for c, v in members[:limit]],
            'shown': min(len(members), limit)}


def gap(reference=None, target=None):
    """What `target` lacks to be configured like `reference` (matrix/gap.py), and the profiles to choose from.
    Without both: the profiles only."""
    from tiktok import autoconfig
    from tiktok.ui import delivery
    from tiktok.matrix import gap as gaps
    catalogue = engine.profiles()
    choices = [{'id': k, 'name': e['name'], 'env': e.get('env', 'staging')} for k, e in catalogue.items()]
    if not (reference and target):
        return {'profiles': choices}
    if reference not in catalogue or target not in catalogue:
        raise ValueError('Expected two profile ids from the catalogue')
    found = [gaps.facts(delivery.load_profile(autoconfig.selected_profile(p))) for p in (reference, target)]
    fields = ('component', 'item', 'reference', 'target', 'status')
    return {'profiles': choices, 'reference': reference, 'target': target,
            'rows': [dict(zip(fields, row)) for row in gaps.compare(*found)]}


def material():
    """The manifests each profile traces, by kind (the `manifest` Axis): a kind a profile lacks is n.a. there."""
    kinds = dict(axes.AXES)['manifest']
    return {'kinds': kinds, 'bases': engine.BASES, 'profiles': [{'id': k, 'name': e['name'], 'env': e.get('env', 'staging'), 'tenant': e['tenant'],
                                          'type': e['service'], 'material': e.get('material', {})}
                                         for k, e in engine.profiles().items()]}


def legend():
    """What the screen's words mean: Verdicts, the Oracle's rules, the known causes."""
    return {'verdicts': VERDICTS,
            'rules': [{'id': r.id, 'hop': r.hop, 'formula': r.formula, 'note': r.note, 'outcome': r.outcome, 'status': list(r.status)}
                      for r in oracle.RULES],
            'causes': [{k: getattr(c, k) for k in ('id', 'status', 'text', 'ref')} for c in causes.CAUSES]}


def trace(vector):
    """Select the Combination's profile in this Tracer, trace it as `tiktok matrix replay` does, and judge it:
    {trace: the /api/trace result, verdicts: [{edge, rule, expected, observed, verdict}], profile_id}."""
    c = engine.combination(vector)
    why = engine.aspect_na(c['base'], engine.aspects_of(c))
    if why:
        raise ValueError(f'n.a.: {why}')
    base = engine.Base(c['base'], engine.aspects_of(c))
    profile = base.bundle_id
    missing = engine.not_traced(c, base)
    if missing:
        raise ValueError(f'n.a.: not supported yet: {", ".join(missing)}')
    result = engine._call('POST', '/api/trace', engine.request(c, base), base.tracer)
    fields = ('rule', 'expected', 'observed', 'verdict')
    return {'trace': result, 'profile_id': profile,
            'verdicts': [dict(zip(fields, engine.judge(c, c['edge'], result, base)), edge=c['edge'])]}
