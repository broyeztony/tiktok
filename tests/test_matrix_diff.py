import os
import tempfile
import unittest

from tiktok.matrix import diff

HEADER = 'vector\tedge\trule\texpected\tobserved\tverdict\tms\n'


def tsv(d, name, rows):
    path = os.path.join(d, name)
    with open(path, 'w') as f:
        f.write(HEADER + ''.join(f'{v}\t{e}\t{r}\t-\t-\t{verdict}\t1\n' for v, e, r, verdict in rows))
    return path


class DiffTests(unittest.TestCase):
    def test_runs_are_matched_without_their_base_and_grouped_by_verdict_move(self):
        with tempfile.TemporaryDirectory() as d:
            # m6web-staging-live (0) against m6web-prod-live (2), matched without the base coordinate
            a = diff.load(tsv(d, 'a.tsv', [('0.1.0', 'fastly', 'R-ED-3', 'refused wrongly'),
                                           ('0.2.0', 'fastly', 'R-ED-3', 'refused wrongly'),
                                           ('0.3.0', 'cloudfront', 'R-MO-1', 'pass'),
                                           ('0.4.0', 'fastly', 'R-MO-1', 'pass')]), 'm6web-staging-live')
            b = diff.load(tsv(d, 'b.tsv', [('2.1.0', 'fastly', 'R-ED-3', 'pass'),
                                           ('2.2.0', 'fastly', 'R-ED-3', 'pass'),
                                           ('2.3.0', 'cloudfront', 'R-MO-1', 'pass'),
                                           ('2.5.0', 'fastly', 'R-MO-1', 'pass')]), 'm6web-prod-live')
            both = tsv(d, 'both.tsv', [('0.1.0', 'fastly', 'R-ED-3', 'refused wrongly'), ('5.1.0', 'fastly', 'R-ED-3', 'pass')])
            self.assertEqual(diff.compare(diff.load(both, 'm6web-staging-live'), diff.load(both, 'rtlhu-staging-vod'))[0][:3],
                             (1, 'refused wrongly', 'pass'))
            self.assertEqual(set(diff.load(both)), {('0.1.0', 'fastly'), ('5.1.0', 'fastly')})   # no base: whole vector
        moves = diff.compare(a, b)
        self.assertEqual(moves[0][:3], (2, 'refused wrongly', 'pass'))
        self.assertEqual(sorted(m[1:3] for m in moves[1:]), [('-', 'pass'), ('pass', '-')])


if __name__ == '__main__':
    unittest.main()
