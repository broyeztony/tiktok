"""Offline tests of the matrix Oracle: each rule has a case that triggers it and one that does not."""
from dataclasses import replace
import random
import re
import unittest

from tiktok.matrix import oracle

from tiktok.matrix.oracle import BYPASS, DOMAINS, POSTCONDITIONS, PREDICATES, REFUSED, SERVED, Facts, RULES, expect, render

NOMINAL = Facts()


def formula_to_python(text):
    """A formula of the rules page as a Python expression on `f`: Facts are attributes, PREDICATES calls, other
    words Values; ∧ ∨ ¬ = ≠ ∈ {…} as Python operators."""
    out = []
    for token in re.findall(r'[A-Za-z_][\w]*|∧|∨|¬|≠|=|∈|[{}(),]', text):
        if token in DOMAINS:
            out.append(f'f.{token}')
        elif token in dict(PREDICATES):
            out.append(f'{token}(f)')
        elif token == 'true':
            out.append('True')
        else:
            out.append({'∧': ' and ', '∨': ' or ', '¬': ' not ', '≠': '!=', '=': '==', '∈': ' in ',
                        '{': '(', '}': ',)', '(': '(', ')': ')', ',': ','}.get(token, repr(token)))
    return ' '.join(out)


class OracleTests(unittest.TestCase):
    def check(self, facts, rule_id, outcome, status):
        e = expect(facts)
        self.assertEqual((e.rule.id, e.outcome, e.status), (rule_id, outcome, status))

    def test_nominal_request_is_served(self):
        self.check(NOMINAL, 'R-MO-1', SERVED, (200,))

    def test_dns_failover_is_an_accepted_bypass_even_without_srtoken(self):
        self.check(replace(NOMINAL, entry='dns_failover', srtoken_present=False), 'R-E-1', BYPASS, (200,))
        self.check(replace(NOMINAL, entry='dns_failover', geo='blocked_redirect'), 'R-ED-2', REFUSED, (302,))  # geo still applies

    def test_strict_without_srtoken_is_refused_but_disabled_passes(self):
        self.check(replace(NOMINAL, srtoken_present=False), 'R-SR-1', REFUSED, (498,))
        self.check(replace(NOMINAL, sr_mode='disabled', srtoken_present=False), 'R-MO-1', SERVED, (200,))

    def test_invalid_srtoken_is_refused_in_strict_and_where_optional_reads_it(self):
        for field, value in (('srtoken_exp', 'absent'), ('srtoken_r_hash', 'other_path'),
                             ('srtoken_geo_ip', 'other_subnet'), ('srtoken_signature', 'tampered')):
            for mode in ('strict', 'optional'):  # optional validates a ?srtoken= it finds (stream-router #116)
                self.check(replace(NOMINAL, sr_mode=mode, **{field: value}), 'R-SR-2', REFUSED, (498,))
            self.check(replace(NOMINAL, sr_mode='disabled', **{field: value}), 'R-MO-1', SERVED, (200,))
        for mode in ('optional', 'disabled'):  # no token where a source reads it (auth.go): nothing to check
            self.check(replace(NOMINAL, sr_mode=mode, srtoken_present=False), 'R-MO-1', SERVED, (200,))

    def test_no_route_is_a_hard_fallback_bypass(self):
        self.check(replace(NOMINAL, sr_route=False), 'R-SR-3', BYPASS, (302,))

    def test_geo_comes_before_the_sid(self):
        self.check(replace(NOMINAL, geo='blocked_403', sid_placement='absent'), 'R-ED-1', REFUSED, (403,))
        self.check(replace(NOMINAL, geo='blocked_redirect'), 'R-ED-2', REFUSED, (302,))
        self.check(replace(NOMINAL, geo='allowed'), 'R-MO-1', SERVED, (200,))

    def test_missing_or_forged_sid_is_refused_only_when_validating_a_protected_path(self):
        self.check(replace(NOMINAL, sid_placement='absent'), 'R-ED-3', REFUSED, (403,))
        self.check(replace(NOMINAL, sid_placement='query_jwt'), 'R-MO-1', SERVED, (200,))  # ?jwt= as the path (cdn-video #326)
        self.check(replace(NOMINAL, sid_placement='query_jwt', sid_signature='tampered'), 'R-ED-4', REFUSED, (403,))
        for field, value in (('sid_signature', 'tampered'), ('sid_exp', 'expired'), ('sid_scope', 'dot_segment')):
            self.check(replace(NOMINAL, **{field: value}), 'R-ED-4', REFUSED, (403,))
        self.check(replace(NOMINAL, sid_placement='absent', edge_validation=False), 'R-MO-1', SERVED, (200,))
        self.check(replace(NOMINAL, sid_exp='expired', protected=False), 'R-MO-1', SERVED, (200,))

    def test_an_edge_that_stays_must_validate_even_without_validation_deployed(self):
        stays = replace(NOMINAL, edge_equipped=False, edge_validation=False)   # m6web staging legacy Fastly
        self.check(stays, 'R-MO-1', SERVED, (200,))
        self.check(replace(stays, sid_placement='absent'), 'R-ED-3', REFUSED, (403,))
        self.check(replace(stays, sid_signature='tampered'), 'R-ED-4', REFUSED, (403,))
        self.check(replace(stays, geo='blocked_403'), 'R-ED-1', REFUSED, (403,))   # geo before the SID

    def test_postconditions_only_bind_sid_bearing_manifests(self):
        p1, p2 = POSTCONDITIONS
        self.assertFalse(p1.holds({'sid': True, 'cache_control': 'max-age=31536000, immutable', 'refs_without_sid': 0}))
        self.assertTrue(p1.holds({'sid': True, 'cache_control': 'private, no-store', 'refs_without_sid': 0}))
        self.assertTrue(p1.holds({'sid': False, 'cache_control': 'max-age=60', 'refs_without_sid': 3}))
        self.assertFalse(p2.holds({'sid': True, 'cache_control': 'no-store', 'refs_without_sid': 2}))

    def test_a_sid_as_issued_or_none_issued_is_served_by_a_validating_edge(self):
        # the key and the rollout order are not Facts: the edge must accept what SR issued, else refused wrongly
        self.check(replace(NOMINAL, sid_issued=False), 'R-MO-1', SERVED, (200,))
        self.check(replace(NOMINAL, sid_issued=False, sid_placement='absent'), 'R-ED-3', REFUSED, (403,))

    def test_exactly_one_rule_holds_per_hop_on_random_combinations(self):
        import random
        from dataclasses import fields
        domains = DOMAINS
        self.assertEqual(set(domains), {f.name for f in fields(Facts)})
        rng = random.Random(0)
        for _ in range(20000):
            expect(Facts(**{k: rng.choice(v) for k, v in domains.items()}))  # raises unless exactly one rule holds

    def test_each_formula_says_what_its_code_does(self):
        rng = random.Random(1)
        rules = [(r.id, formula_to_python(r.formula), r.holds) for r in RULES]
        preds = [(n, formula_to_python(f), getattr(oracle, n)) for n, f in PREDICATES]
        for _ in range(20000):
            f = Facts(**{k: rng.choice(v) for k, v in DOMAINS.items()})
            for name, text, code in rules + preds:
                self.assertEqual(eval(text, {'f': f, **vars(oracle)}), bool(code(f)), (name, text, f))

    def test_every_rule_is_reachable_and_rendered(self):
        table = render()
        for rule in RULES:
            self.assertIn(rule.id, table)


if __name__ == '__main__':
    unittest.main()
