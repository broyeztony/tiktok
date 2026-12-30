"""Known causes of the violations: the team's triage, so a run's report says why a row fails and what is new.

Each Cause matches rows of a run (the Combination, decoded, and its TSV row). The first match wins; a violation no
Cause matches is *unexplained*: a new problem to look at. Statuses:
  waits     the fix exists or is planned (ref), not deployed or not in this base yet
  accepted  kept on purpose (team decision)
  finding   a defect of the deployed config, reported, no fix planned yet
"""
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Cause:
    id: str
    status: str
    text: str
    ref: str
    match: Callable[[dict, dict], bool]


def _status(row):
    """The status code the row observed, e.g. 'fastly:403' -> 403."""
    head = row['observed'].split(' ', 1)[0]
    return int(head.rsplit(':', 1)[1]) if ':' in head and head.rsplit(':', 1)[1].isdigit() else None


CAUSES = [
    Cause('edge-without-validation', 'finding',
          'The edge runs no SID validation (Fastly VCL without jwt-recv/token_config/jwt_keys, CloudFront edge without '
          'function): a missing or forged SID passes. Every edge that stays must validate (e.g. the m6web staging '
          'legacy Fastly: geo snippet only); the prod nominal edges are not judged at the edge (protected edges only).',
          'deploy jwt-recv + token_config + jwt_keys on that service',
          lambda c, r: '(edge without SID validation)' in r['observed']),
    Cause('validation-before-sid', 'finding',
          'The edge validates while Stream Router issues no SID for it (its cdnHost has no sidConfig): every viewer '
          'is refused. The rollout order is broken: Stream Router must issue the SID before the edge validates.',
          'a sidConfig on that cdnHost, or the edge switch off',
          lambda c, r: '(validates, SR issued no SID)' in r['observed']),
    Cause('sid-fallback-unsynced-key', 'finding',
          'No key is eligible (a second rotation before activateAt: rotate.ts checks synced only) and '
          'selectSigningKeyRef falls back to keyRefs[0]: with keyRefs [v1, v2] it signs with the unsynced v1, '
          'which the edges may not hold yet, and every SID is refused.',
          'team decision: fallback to the highest synced key, or no SID; rotate.ts to refuse before activateAt',
          lambda c, r: (c['rotation'] == 'none_eligible' and r['verdict'] == 'refused wrongly' and _status(r) == 403
                        and not r['observed'].startswith('stream-router'))),
    Cause('proxylegacy-without-101', 'waits',
          'Stream Router refuses the request coming through proxylegacy (498) before any edge: the deployed proxy and '
          'Stream Router do not carry the viewer through yet.',
          'stream-router #101 (merged, not deployed; sr_revision=main runs it)',
          lambda c, r: c['entry'] == 'proxylegacy-sr' and r['observed'].startswith('stream-router:498')),
    Cause('dns-failover-refused', 'waits',
          'DNS failover: the viewer reaches the CloudFront edge directly, without SID, and the edge function refuses it. '
          'Intent: this bypass is accepted (only geo applies).',
          'edge-function change "option B"',
          lambda c, r: c['entry'] == 'dns_failover' and r['edge'] == 'cloudfront' and _status(r) == 403),
    Cause('fastly-absent-switch-on', 'waits',
          'The deployed Fastly VCL validates when token_config has no "enabled" item; intent (and CloudFront): '
          'absent = off.',
          'cdn-video #290 5cb83d7 (not deployed)',
          # shortcut: the deployed tables are not in the TSV, so "deployed and absent" names the one service known
          # with an empty token_config (rtlb2b staging VoD); record the deployed switch in the run to drop the list
          lambda c, r: (r['edge'] == 'fastly' and _status(r) == 403 and r['verdict'] == 'refused wrongly'
                        and (c['edge_switch'] == 'absent'
                             or (c['edge_switch'] == 'deployed' and (c['tenant'], c['type']) in {('rtlb2b', 'vod')})))),
    Cause('rtlhu-vod-path', 'finding',
          'The rtlhu VoD CloudFront edge has no behavior for /rtl.hu/ (its behaviors are built from customer "rtlhu"): '
          'the default behavior sends it to the nothing bucket.',
          'separate cdn-video PR, after the matrix',
          lambda c, r: (c['tenant'], c['type'], r['edge']) == ('rtlhu', 'vod', 'cloudfront') and _status(r) in (403, 404)
          and c['entry'] != 'dns_failover' and r['rule'] == 'R-MO-1'),
    Cause('videoland-master-function', 'waits',
          'videoland staging runs the edge function of cdn-video master: it checks the SID before geo, so a geo-blocked '
          'viewer gets 403 instead of the redirect.',
          'cdn-video #290 (geo before the SID) on videoland',
          lambda c, r: c['tenant'] == 'rtlnl' and r['edge'] == 'cloudfront' and r['rule'] in ('R-ED-1', 'R-ED-2')),
    Cause('sr-strict-without-source', 'finding',
          'Stream Router in strict mode with no enabled token source lets every request through (auth.go:213).',
          'stream-router #109 5140f7b refuses such a config at plan time',
          lambda c, r: r['rule'] == 'R-SR-1' and r['verdict'] == 'served wrongly'),
    Cause('srtoken-without-exp', 'waits',
          'A srtoken without exp is accepted by Stream Router, a token that never expires; the fix refuses it (498).',
          'stream-router #113 (merged, not deployed; sr_revision=main runs it)',
          lambda c, r: r['rule'] == 'R-SR-2' and c['srtoken_exp'] == 'absent' and r['verdict'] == 'served wrongly'),
    Cause('sr-optional-fixed-locations', 'waits',
          'Stream Router in optional mode looks for the srtoken in a hard-coded list, not where the sources read it: '
          'a forged ?srtoken= passes, a token elsewhere can be refused.',
          'stream-router #116 (merged; sr_revision=main runs it)',
          lambda c, r: (c['sr_mode'] == 'optional' and r['observed'].startswith('stream-router:')
                        and r['verdict'] in ('served wrongly', 'refused wrongly'))),
    Cause('fastly-query-jwt', 'waits',
          'The Fastly edge refuses a SID passed as ?jwt= (403 No token); CloudFront accepts it, and so must Fastly '
          '(same checks as the path SID).',
          'cdn-video #326 (on #290)',
          lambda c, r: c['sid_placement'] == 'query_jwt' and r['edge'] == 'fastly' and r['verdict'] == 'refused wrongly'),
]
UNEXPLAINED = Cause('unexplained', 'new', 'No known cause: look at it.', '', lambda c, r: True)
NOT_TRACED = Cause('not-traced', 'n.a.', 'Not traced: the observed column says what the Tracer cannot reproduce.', '',
                   lambda c, r: r['verdict'] == 'n.a.')


def explain(c, row):
    """The first Cause that matches a violation row (UNEXPLAINED when none)."""
    return next((cause for cause in [NOT_TRACED] + CAUSES if cause.match(c, row)), UNEXPLAINED)
