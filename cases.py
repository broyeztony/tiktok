#!/usr/bin/env python3
# cases.py — the taxonomy of tiktok cases, and the single place it is declared.
#
# Every test in e2e_test.py carries a @case(...) describing which token is under test, what is
# wrong with it, which validator sees it, where the token comes from and what it proves. Entries
# with no test at all (known gaps, and findings we only record) live in REGISTRY below. The CLI
# menus, the coverage matrix and TEST_PLAN.md are all derived from this, so they cannot drift.
#
#   ./cases.py --matrix     print the coverage matrix
#   ./cases.py --plan       print TEST_PLAN.md on stdout
#   ./cases.py --check      verify the declarations (naming, duplicates, justified forgeries)
#
# Adding a case is one edit here plus the test: pick the token, fault and validator, name the
# method test_<validator-short>_<token>_<fault>, and say what it proves.
import argparse
import importlib
import inspect
import os
import sys
import unittest
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- which token is under test
SRTOKEN = 'srtoken'          # inbound, HS512, minted by the BFF minter
SID = 'sid'                  # outbound, HS256, minted by Stream Router

TOKENS = (SRTOKEN, SID)

# ---------------------------------------------------------------- which validator sees it
BFF_MINTER = 'bff-minter'         # the real StreamRouterTokenBuilder, from a BFF checkout
STREAM_ROUTER = 'stream-router'   # Go localjwt, in Viceroy
FASTLY_VCL = 'fastly-vcl'         # the active m6web VCL, via falco
CLOUDFRONT_FN = 'cloudfront-fn'   # the published edge function, via cf-simulate
CHAIN = 'chain'                   # whole pipeline, no single validator

# ---------------------------------------------------------------- what is wrong with the token
VALID = 'valid'
ABSENT = 'absent'
SIG_TAMPERED = 'sig-tampered'
UNKNOWN_KEY = 'unknown-key'
EXPIRED = 'expired'
WRONG_RESOURCE = 'wrong-resource'   # srtoken: r_hash. SID: scope directory.
WRONG_CLIENT = 'wrong-client'       # srtoken: geo.ip /24. SID: ip claim.
ALG_CONFUSION = 'alg-confusion'     # alg:none, or HS256 against an HS512 source
DENYLISTED = 'denylisted'           # the edge ban tables: bl_ip, bl_acct, bl_dev, bl_tok

FAULTS = (VALID, ABSENT, SIG_TAMPERED, UNKNOWN_KEY, EXPIRED, WRONG_RESOURCE, WRONG_CLIENT,
          ALG_CONFUSION, DENYLISTED)

# ---------------------------------------------------------------- status of an entry
COVERED = 'covered'   # a real test is attached
PLANNED = 'planned'   # a known gap, no test yet
FINDING = 'finding'   # asserts current behaviour that is a finding, not a guarantee

# ---------------------------------------------------------------- where the token comes from
#
# This is what makes a test's "partial" shape a declared property rather than an accident. Most
# faults cannot be produced by an honest minter: Stream Router always signs correctly with the
# real key, and the SID TTL is eight hours, so a bad signature or an expired SID has to be built
# by hand at the point the validator reads it. A *misuse* of a legitimate token needs no forging
# and must be driven from the top of the chain instead.
MINTED = 'minted'     # produced by the real minter (BFF minter, or Stream Router itself)
FORGED = 'forged'     # built by hand because the real minter cannot produce this fault
OMITTED = 'omitted'   # there is no token

ORIGINS = (MINTED, FORGED, OMITTED)

# ---------------------------------------------------------------- validators, in menu order
VALIDATORS = [
    {'key': CHAIN, 'brief': 'whole pipeline', 'short': 'chain', 'enables': None,
     'label': 'WHOLE PIPELINE  (srtoken -> Stream Router -> edge -> manifest)',
     'cuts': 'the arrows end to end',
     'about': 'one request walked end to end on the real hosts; run this for a yes/no on the pipeline'},
    {'key': BFF_MINTER, 'brief': 'BFF minter', 'short': 'bff', 'enables': None,
     'label': 'Step: BFF minter (the real StreamRouterTokenBuilder)', 'cuts': 'cuts arrow 0',
     'about': "where the srtoken comes from: the BFF's own PHP class, not our reimplementation"},
    {'key': STREAM_ROUTER, 'brief': 'Stream Router inbound', 'short': 'sr', 'enables': None,
     'label': 'Step: Stream Router inbound', 'cuts': 'cuts arrow 1',
     'about': 'BFF srtoken -> Stream Router: signature, expiry, r_hash, geo.ip, then the SID redirect'},
    {'key': FASTLY_VCL, 'brief': 'Fastly edge', 'short': 'fastly', 'enables': 'vcl',
     'label': 'Step: Fastly edge (falco on the real m6web VCL)', 'cuts': 'cuts arrow 3a',
     'about': 'the SID Stream Router just issued, replayed against the generated VCL'},
    {'key': CLOUDFRONT_FN, 'brief': 'CloudFront edge', 'short': 'cf', 'enables': 'cf',
     'label': 'Step: CloudFront edge (cf-simulate on the published function)', 'cuts': 'cuts arrow 3b',
     'about': "the same SID, replayed against the distribution's behaviors, function and stores"},
]
BY_KEY = {v['key']: v for v in VALIDATORS}

# Which validator ever sees which token. Makes "not applicable" a declared state: an srtoken
# never reaches an edge, and that should read as deliberate rather than as a hole.
SEES = {
    SRTOKEN: (CHAIN, BFF_MINTER, STREAM_ROUTER),
    SID: (CHAIN, STREAM_ROUTER, FASTLY_VCL, CLOUDFRONT_FN),
}

# Narrower still, where a validator only ever meets one kind of that token: Stream Router mints
# the SID, so it emits valid ones and never receives a broken one. Everything outside this is a
# declared "not applicable" rather than an unclaimed hole.
ONLY = {
    (SID, STREAM_ROUTER): (VALID,),
    # The minter only ever emits well-formed tokens; a fault is something done to one afterwards.
    (SRTOKEN, BFF_MINTER): (VALID,),
}

MATRIX_COLUMNS = [(BFF_MINTER, 'BFF minter'), (STREAM_ROUTER, 'Stream Router'),
                  (FASTLY_VCL, 'Fastly VCL'), (CLOUDFRONT_FN, 'CloudFront Fn')]

MARKS = {COVERED: '✓', PLANNED: '·', FINDING: '!', 'n/a': '–', 'hole': ' '}
LEGEND = ('✓ covered   · planned   ! finding   – not applicable   (blank) applicable, undeclared'
          '\n  A mark says whether a case is tested, not how it ends: the expected outcome is in '
          'the tables below.')

DIAGRAM = """BFF minter ──▶ srtoken ──▶ Stream Router ──▶ SID ──┬─▶ Fastly VCL ──────▶ manifest
                                                   └─▶ CloudFront Fn ───▶ manifest"""


# ---------------------------------------------------------------- expected outcome
def accept(**expect):
    """The request must go through. accept(status=302), accept(status=200, body='manifest')."""
    return dict(expect, kind='accept')


def reject(reason=None, status=None):
    """The request must be refused, optionally with a decision reason or an exact status."""
    return {'kind': 'reject', 'reason': reason, 'status': status}


def outcome(expect):
    if not expect:
        return ''
    if expect['kind'] == 'accept':
        return 'accept ' + ' '.join(f'{k}={v}' for k, v in expect.items() if k != 'kind')
    bits = [b for b in (expect.get('reason'), expect.get('status')) if b]
    return 'reject' + (' ' + ' '.join(str(b) for b in bits) if bits else '')


# ---------------------------------------------------------------- an entry
@dataclass
class Entry:
    token: str
    fault: str
    validator: str
    proves: str
    origin: str
    status: str = COVERED
    expect: dict = None
    variant: str = ''
    note: str = ''
    test: str = ''         # "Class.method", empty for entries with no test
    primary: bool = True   # False when another method's test is the one asserting this

    @property
    def method(self):
        return self.test.split('.')[-1]

    @property
    def title(self):
        return f'{self.token} {self.fault}' + (f'  ({self.variant})' if self.variant else '')

    @property
    def name_prefix(self):
        return f"test_{BY_KEY[self.validator]['short']}_{self.token}_{self.fault.replace('-', '_')}"


def case(token, fault, validator, proves, origin, expect=None, status=COVERED, variant='',
         note='', primary=True):
    """Declare what a test method proves. Only hangs attributes: discovery is unaffected.

    Stack several on one method when one test asserts several cases; the first one listed is the
    primary and gives the method its name.
    """
    meta = dict(token=token, fault=fault, validator=validator, proves=proves, origin=origin,
                expect=expect, status=status, variant=variant, note=note, primary=primary)

    def decorate(fn):
        fn._cases = [meta] + list(getattr(fn, '_cases', []))
        return fn
    return decorate


# ---------------------------------------------------------------- entries with no test
def _entry(status, **kw):
    return Entry(status=status, **kw)


def planned(**kw):
    """A known gap: no test yet, and `proves` written as the assertion it would make."""
    return _entry(PLANNED, **kw)


def finding(**kw):
    """A fact about what the system does not enforce, recorded but not asserted anywhere."""
    return _entry(FINDING, **kw)


REGISTRY = [
    # ---- planned gaps, roughly by value
    planned(token=SID, fault=VALID, validator=STREAM_ROUTER, origin=MINTED,
            variant='cwt, hmac, eqnx, query mode',
            proves='each SID format the code implements is emitted in the shape its edge expects, '
                   'in query mode as well as path mode',
            note='only jwt in path mode is exercised; configs.token already configures all four'),
    planned(token=SID, fault=VALID, validator=STREAM_ROUTER, origin=MINTED,
            variant='key rotation',
            proves='selectSigningKeyRef picks the newest activated key and the edges accept it',
            note='the __meta synced/activation logic; the edge dictionary carries '
                 'sid_key_bedrock_v2, which no test uses'),
    planned(token=SRTOKEN, fault=WRONG_CLIENT, validator=STREAM_ROUTER, origin=MINTED,
            variant='same ASN, other subnet or family',
            proves='an srtoken whose geo.ip is in another /24, /64 or address family but in the ISP (geo.asn) '
                   'of the client is accepted, so login and playback on two addresses of one home still play',
            note='the policy proposed after the prod incident of 2026-12-09 (stream-router not changed yet); '
                 'Viceroy gives no ASN to a loopback client, so the harness needs an injected ASN first'),
    planned(token=SRTOKEN, fault=WRONG_CLIENT, validator=STREAM_ROUTER, origin=MINTED,
            variant='report mode',
            proves='in report mode an srtoken that strict refuses is served (302, a SID without account) and '
                   'logged token_result report:<reason>',
            note='stream-router branch feat/tokens-report-mode, unit-tested in auth_bff_test.go; the harness runs '
                 'one strict SR config, report needs a second one'),
    planned(token=SRTOKEN, fault=ABSENT, validator=STREAM_ROUTER, origin=OMITTED,
            variant='optional mode',
            proves='in optional mode a request with no srtoken is served instead of refused',
            note='only strict mode is exercised'),
    planned(token=SRTOKEN, fault=VALID, validator=STREAM_ROUTER, origin=MINTED,
            variant='segments, type=location, type=no_redirect',
            proves='media segments, type=location and type=no_redirect each produce their own '
                   'response shape rather than a manifest redirect',
            note='only manifests in redirect mode are exercised'),
    planned(token=SID, fault=DENYLISTED, validator=FASTLY_VCL, origin=MINTED,
            proves='a SID whose ip, account, device or token id is in bl_ip, bl_acct, bl_dev or '
                   'bl_tok is refused by the VCL',
            note='the tables exist in both edges and are never touched'),
    planned(token=SID, fault=DENYLISTED, validator=CLOUDFRONT_FN, origin=MINTED,
            proves='the same four ban tables are honoured by the CloudFront Function',
            note='the tables exist in both edges and are never touched'),
    planned(token=SRTOKEN, fault=VALID, validator=CHAIN, origin=MINTED, variant='DASH',
            proves='a DASH manifest walks the same chain as HLS end to end',
            note='the CLI offers a DASH path but no test pins it'),
    # ---- VoD parity, cdn-video .knowledge/token-security-prod-readiness.md (V rows)
    planned(token=SID, fault=VALID, validator=STREAM_ROUTER, origin=MINTED, variant='VoD',
            proves='Stream Router, on the VoD bundle config, answers a VoD manifest with a 302 to a '
                   'bedrock VoD edge carrying a token-sec SID in the path, as for live',
            note='V1: test_sr_sid_valid_vod; needs Stream Router started on the VoD bundle config'),
    planned(token=SID, fault=VALID, validator=CLOUDFRONT_FN, origin=FORGED, variant='VoD, middle',
            proves='the VoD middle receives the ?token= the edge moved there (it logs it) and keeps '
                   'it out of its cache key, under explicit cache and origin request policies',
            note='V11: test_cf_sid_valid_vod_middle, on the middle snapshot'),
    planned(token=SID, fault=VALID, validator=FASTLY_VCL, origin=FORGED, variant='VoD, origin restart',
            proves='a valid SID survives the VoD VCL restart on an origin 500/503: the request is '
                   'not refused as tokenless after the restart',
            note='V20: test_fastly_sid_valid_vod_restart; needs a falco origin that answers 500'),
    planned(token=SRTOKEN, fault=WRONG_RESOURCE, validator=STREAM_ROUTER, origin=MINTED, variant='VoD',
            proves='a BFF srtoken minted for one VoD manifest is refused on another VoD path '
                   '(r_hash), as on live',
            note='V12: test_sr_srtoken_wrong_resource_vod; needs the VoD store with a bff-jwt source'),
    planned(token=SRTOKEN, fault=ABSENT, validator=STREAM_ROUTER, origin=OMITTED, variant='VoD',
            proves='a VoD manifest request with no srtoken is refused by Stream Router in strict '
                   'mode, as on live',
            note='V12: test_sr_srtoken_absent_vod'),
    planned(token=SID, fault=VALID, validator=STREAM_ROUTER, origin=MINTED, variant='VoD, fallback',
            proves='a VoD request that hits a routing or pool error falls back to a VoD edge that '
                   'enforces SIDs, never to an origin host',
            note='V13: test_sr_sid_valid_vod_fallback; fallback_hosts.json targets'),
    planned(token=SID, fault=VALID, validator=STREAM_ROUTER, origin=MINTED,
            variant='VoD, inbound token stripped',
            proves='the VoD redirect carries the SID in the path and neither the srtoken nor an '
                   'inbound ?token= in its query',
            note='V14: test_sr_sid_valid_vod_query_stripped; queryParamSets on every VoD rule'),
]


# ---------------------------------------------------------------- derivation
def collect(module=None):
    """(entries, orphans): every declared case, plus any test method carrying no declaration."""
    if module is None:
        sys.path.insert(0, HERE)
        module = importlib.import_module('e2e_test')
    entries, orphans = [], []
    for cls_name, cls in sorted(vars(module).items()):
        if not (inspect.isclass(cls) and issubclass(cls, unittest.TestCase)):
            continue
        for name in sorted(vars(cls)):
            fn = getattr(cls, name)
            if not name.startswith('test') or not callable(fn):
                continue
            declared = getattr(fn, '_cases', [])
            if not declared:
                orphans.append(f'{cls_name}.{name}')
                continue
            for meta in declared:
                entries.append(Entry(test=f'{cls_name}.{name}', **meta))
    return entries + list(REGISTRY), orphans


def _sort_key(entry):
    return (FAULTS.index(entry.fault), entry.variant, entry.token)


def groups(entries):
    """[(validator dict, letter, [entries], counts)] in menu order."""
    out = []
    for i, validator in enumerate(VALIDATORS):
        mine = sorted((e for e in entries if e.validator == validator['key']), key=_sort_key)
        counts = {s: sum(1 for e in mine if e.status == s) for s in (COVERED, PLANNED, FINDING)}
        counts['tests'] = len({e.test for e in mine if e.test})
        out.append((validator, 'abcdefgh'[i], mine, counts))
    return out


def counts_line(counts):
    """"8 covered, 1 finding", and "6 covered in 1 test" where one test asserts several cases."""
    asserted = counts[COVERED] + counts[FINDING]
    shown = ', '.join(f'{n} {name}' + ('s' if name == FINDING and n > 1 else '')
                      for name, n in counts.items() if n and name != 'tests')
    tests = counts.get('tests', 0)
    if tests and asserted > tests:
        shown += f' in {tests} test' + ('s' if tests > 1 else '')
    return shown


def matrix(entries):
    """(rows, chain_entries): rows are (token, fault, [(mark, [entries]) per column])."""
    rows = []
    for token in TOKENS:
        for fault in FAULTS:
            cells, seen = [], False
            for key, _ in MATRIX_COLUMNS:
                mine = [e for e in entries if (e.token, e.fault, e.validator) == (token, fault, key)]
                seen = seen or bool(mine)
                if key not in SEES[token] or fault not in ONLY.get((token, key), FAULTS):
                    cells.append((MARKS['n/a'], mine))
                elif any(e.status == FINDING for e in mine):
                    cells.append((MARKS[FINDING], mine))
                elif any(e.status == COVERED for e in mine):
                    cells.append((MARKS[COVERED], mine))
                elif mine:
                    cells.append((MARKS[PLANNED], mine))
                else:
                    cells.append((MARKS['hole'], mine))
            if seen:
                rows.append((token, fault, cells))
    return rows, sorted((e for e in entries if e.validator == CHAIN), key=_sort_key)


def render_matrix(entries):
    rows, chain = matrix(entries)
    width = max(len(h) for _, h in MATRIX_COLUMNS) + 2
    out = [DIAGRAM, '']
    for e in chain:
        out.append(f'  {MARKS[e.status]} whole pipeline: {e.title}'
                   + (f' — {e.method}' if e.test else '') + ' — spans every column below')
    out.append('')
    out.append(' ' * 29 + ''.join(h.center(width) for _, h in MATRIX_COLUMNS))
    last_token = None
    for token, fault, cells in rows:
        shown = token if token != last_token else ''
        last_token = token
        out.append(f'  {shown:<9}{fault:<18}' + ''.join(m.center(width) for m, _ in cells))
    out += ['', '  ' + LEGEND]
    return '\n'.join(out)


def render_plan(entries):
    lines = ['# tiktok test plan', '',
             '<!-- Generated by `make e2e-plan` from cases.py and e2e_test.py. Do not edit. -->', '',
             'Every case of the token securization chain: what is under test, which validator sees',
             'it, whether a test is attached, and where the token comes from.', '',
             '## Coverage matrix', '', '```', render_matrix(entries), '```', '']
    for validator, letter, mine, counts in groups(entries):
        if not mine:
            continue
        lines += [f"## {validator['label']}", '',
                  f"{validator['cuts']} — {counts_line(counts)}", '',
                  '| | case | origin | expected | proves | test |',
                  '|---|---|---|---|---|---|']
        for e in mine:
            test = f'`{e.method}`' + ('' if e.primary else ' (asserted there)') if e.test else '—'
            lines.append(f'| {MARKS[e.status]} | {e.title} | {e.origin} | {outcome(e.expect) or "—"} '
                         f'| {e.proves} | {test} |')
        lines.append('')
        notes = [e for e in mine if e.note]
        if notes:
            lines.append('<details><summary>notes</summary>')
            lines.append('')
            lines += [f'- **{e.title}** — {e.note}' for e in notes]
            lines += ['', '</details>', '']
    lines += ['---', '', f'`{LEGEND}`', '',
              'Origins: `minted` is driven from the real minter, `forged` is built by hand because',
              'the real minter cannot produce that fault, `omitted` has no token at all.', '']
    return '\n'.join(lines)


# ---------------------------------------------------------------- self-check
def check(entries=None, orphans=None):
    """Enforce the convention, so the taxonomy stays mechanical. Returns a list of problems."""
    if entries is None:
        entries, orphans = collect()
    bad = [f'{name}: no @case declaration' for name in orphans or []]
    seen = {}
    for e in entries:
        where = e.test or f'REGISTRY {e.title}'
        if e.token not in TOKENS or e.fault not in FAULTS or e.validator not in BY_KEY:
            bad.append(f'{where}: unknown token, fault or validator')
        if e.origin not in ORIGINS:
            bad.append(f'{where}: unknown origin {e.origin!r}')
        key = (e.token, e.fault, e.validator, e.variant)
        if key in seen:
            bad.append(f'{where}: same case already declared by {seen[key]}')
        seen[key] = where
        named = e.primary and e.test and e.validator != CHAIN
        if named and not e.method.startswith(e.name_prefix):
            bad.append(f'{where}: name should start with {e.name_prefix}')
        if named and e.variant and e.method == e.name_prefix:
            bad.append(f'{where}: a variant needs a suffix in the method name')
        if e.origin == FORGED and not e.note:
            bad.append(f'{where}: forged cases must say why the real minter cannot produce it')
        if e.status == COVERED and not e.test:
            bad.append(f'{where}: covered but no test attached')
        if e.status == PLANNED and e.test:
            bad.append(f'{where}: planned but a test is attached')
        if e.status == FINDING and not e.test and not e.note:
            bad.append(f'{where}: a finding with no test must say what it would take')
        if not e.proves:
            bad.append(f'{where}: no proves line')
    return bad


def main():
    parser = argparse.ArgumentParser(description='the taxonomy of tiktok cases')
    parser.add_argument('--matrix', action='store_true', help='print the coverage matrix')
    parser.add_argument('--plan', action='store_true', help='print TEST_PLAN.md on stdout')
    parser.add_argument('--check', action='store_true', help='verify the declarations')
    args = parser.parse_args()
    entries, orphans = collect()
    if args.check or not (args.matrix or args.plan):
        bad = check(entries, orphans)
        for problem in bad:
            print(f'cases: {problem}', file=sys.stderr)
        print(f'{len(entries)} entries, {len(bad)} problems', file=sys.stderr)
        if bad:
            return 1
    if args.matrix:
        print(render_matrix(entries))
    if args.plan:
        print(render_plan(entries), end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
