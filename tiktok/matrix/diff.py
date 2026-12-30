"""`tiktok matrix diff`: what changed between two runs (two bases, or one base before and after a fix).

Without a base, a Combination is matched across runs by its whole vector and its edge (the same run before and
after a fix). With a base on each side, only that base's rows, matched by the vector without its base coordinate:
the same question asked of m6web-staging-live and m6web-prod-live.
"""
import collections
import csv


def load(path, base=None):
    """{(vector, or the vector without its base when `base` (an id) is given, edge): 'rule verdict; …'} of one run TSV."""
    from tiktok.matrix import axes
    index = None
    if base is not None:
        if base not in axes.BASES:
            raise ValueError(f'unknown base {base}')
        index = str(list(axes.BASES).index(base))
    rows = collections.defaultdict(list)
    with open(path) as f:
        for r in csv.DictReader(f, delimiter='\t'):
            b, _, rest = r['vector'].partition('.')
            if index is None:
                rows[r['vector'], r['edge']].append(f'{r["rule"]} {r["verdict"]}')
            elif b == index:
                rows[rest, r['edge']].append(f'{r["rule"]} {r["verdict"]}')
    return {k: '; '.join(sorted(v)) for k, v in rows.items()}


def verdicts(outcome):
    return '; '.join(sorted({part.split(' ', 1)[1] for part in outcome.split('; ')}))


def compare(a, b):
    """[(count, outcome in a, outcome in b, an example key)], most frequent first; outcomes are Verdicts
    ('-' when the Combination is missing from that run)."""
    moves = collections.Counter()
    example = {}
    for key in a.keys() | b.keys():
        was, now = a.get(key), b.get(key)
        if was == now:
            continue
        move = (verdicts(was) if was else '-', verdicts(now) if now else '-')
        if move[0] == move[1]:                           # same Verdicts, another rule fired
            move = (was, now)
        moves[move] += 1
        example.setdefault(move, key)
    return [(n, was, now, example[was, now]) for (was, now), n in moves.most_common()]
