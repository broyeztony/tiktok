"""Offline tests of the rules table (matrix/ruletable.py): its rows say exactly when each Oracle rule holds."""
import random
import unittest
from dataclasses import fields

from tiktok.matrix import axes, oracle, ruletable
from tiktok.matrix.engine import FIXED_FACTS


def matches(row, facts):
    return all(getattr(facts, n) in values for n, values in row.items())


class RuleTableTests(unittest.TestCase):
    def test_a_rule_holds_exactly_when_one_of_its_rows_matches(self):
        table = {r['id']: r['rows'] for r in ruletable.table()['rules']}
        rng = random.Random(0)
        for _ in range(20000):
            f = oracle.Facts(**dict({k: rng.choice(v) for k, v in oracle.DOMAINS.items()}, **FIXED_FACTS))
            for rule in oracle.RULES:
                self.assertEqual(rule.holds(f), any(matches(row, f) for row in table[rule.id]), (rule.id, f))

    def test_rows_read_the_axes_as_the_example_says(self):
        rows = {r['id']: r['rows'] for r in ruletable.table()['rules']}
        self.assertEqual(rows['R-SR-1'], [{'sr_mode': ['strict'], 'srtoken_present': [False]}])
        self.assertEqual(rows['R-SR-3'], [])                 # sr_route is always yes: never reached by the matrix
        self.assertEqual(next(r for r in ruletable.table()['rules'] if r['id'] == 'R-SR-3')['never'], {'sr_route': [False]})
        self.assertEqual(rows['R-MO-1'], [{}])               # any Value

    def test_every_axis_and_fact_has_its_place(self):
        t = ruletable.table()
        self.assertEqual([a['axis'] for a in t['axes']], axes.NAMES)
        for a in t['axes']:                                  # read by the Oracle (a Fact) or explained (indirect)
            self.assertTrue(bool(a['facts']) != bool(a['indirect']), a['axis'])
            for v in a['values']:
                self.assertTrue(v['doc'], (a['axis'], v['value']))
                for fact, values in (v['facts'] or {}).items():
                    self.assertIn(fact, a['facts'])
                    self.assertTrue(set(values) <= set(oracle.DOMAINS[fact]), (a['axis'], v))
        srtoken = {v['value']: v['facts'] for v in next(a for a in t['axes'] if a['axis'] == 'srtoken')['values']}
        self.assertEqual(srtoken['expired'], {'srtoken_exp': ['past']})     # one fault, one field
        self.assertEqual(srtoken['valid'], {})
        for f in t['facts']:                                 # every Fact is set by an Axis, the base, or fixed
            self.assertEqual(sum(x is not None for x in (f['axis'], f['base'], f['fixed'])), 1, f['fact'])
        self.assertEqual({f['fact'] for f in t['facts']}, {f.name for f in fields(oracle.Facts)})

    def test_a_probe_on_an_unknown_name_fails_loudly(self):
        with self.assertRaises(AttributeError):
            ruletable.rows(lambda f: f.not_a_fact)


if __name__ == '__main__':
    unittest.main()
