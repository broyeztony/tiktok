import json
import os
import tempfile
import unittest

from tiktok.ui import matrix_api

HEADER = 'vector\tedge\trule\texpected\tobserved\tverdict\tms\n'


class MatrixApiTests(unittest.TestCase):
    def test_runs_and_summary_group_violations_by_profile(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'run-20261105-100000.tsv'), 'w') as f:
                f.write(HEADER + '13.0.0.0.0.0.0.0.1\tfastly\tR-MO-1\tmiddle:200\tfastly:403\trefused wrongly\t9\n'
                                 '13.0.0.0.0.0.0.0.1.0.2\tfastly\tR-MO-1\tmiddle:200\tfastly:403\trefused wrongly\t9\n'
                                 '2.0.2.0.0.0.0.0.6\tcloudfront\tR-MO-1\tmiddle:200\tcloudfront:200\tpass\t9\n')
            with open(os.path.join(d, 'run-20261105-090000.tsv'), 'w') as f:
                f.write(HEADER)
            with open(os.path.join(d, 'run-20261105-090000.json'), 'w') as f:
                json.dump({'traces': 0, 'counts': {}}, f)
            self.assertEqual([(r['name'], r['finished']) for r in matrix_api.runs(d)],
                             [('run-20261105-100000.tsv', False), ('run-20261105-090000.tsv', True)])
            s = matrix_api.summary(d, 'run-20261105-100000.tsv')
            detail = matrix_api.cluster(d, 'run-20261105-100000.tsv', 0)
            self.assertEqual((detail['varying'], detail['constant']['entry'], detail['shown']),
                             ({'srtoken': {'valid': 1, 'unknown_key': 1}}, 'sr', 2))
            with self.assertRaises(ValueError):
                matrix_api.summary(d, '../secrets.json')
        self.assertEqual(s['profiles'], {'m6web-prod-live · pools=twins_unused': {'pass': 1},
                                         'rtlde-rtlb2b-staging-vod': {'refused wrongly': 2}})
        self.assertEqual([(c['profile'], c['count'], c['vector'], c['cause']['id']) for c in s['clusters']],
                         [('rtlde-rtlb2b-staging-vod', 2, '13.0.0.0.0.0.0.0.1', 'fastly-absent-switch-on')])
        self.assertEqual(s['clusters'][0]['label'], 'sr · DASH from USP · nominal (every other Axis at its default)')


if __name__ == '__main__':
    unittest.main()
