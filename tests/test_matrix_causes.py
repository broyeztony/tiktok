import unittest

from tiktok.matrix import axes, causes


def row(edge, rule, verdict, observed):
    return {'edge': edge, 'rule': rule, 'verdict': verdict, 'observed': observed}


class CauseTests(unittest.TestCase):
    def test_known_violations_get_their_cause_and_anything_else_is_unexplained(self):
        c = dict(axes.parse(''), entry='proxylegacy-sr')
        self.assertEqual(causes.explain(c, row('fastly', 'R-MO-1', 'refused wrongly', 'stream-router:498 no SID')).id,
                         'proxylegacy-without-101')
        c = dict(axes.parse(''), tenant='m6web', edge_switch='absent')
        self.assertEqual(causes.explain(c, row('fastly', 'R-MO-1', 'refused wrongly', 'fastly:403')).id,
                         'fastly-absent-switch-on')
        # deployed switch: only the service known with an empty token_config, else it is new
        self.assertEqual(causes.explain(dict(c, edge_switch='deployed'), row('fastly', 'R-MO-1', 'refused wrongly', 'fastly:403')).id,
                         'unexplained')
        self.assertEqual(causes.explain(c, row('fastly', 'R-MO-1', 'n.a.', 'not supported yet: …')).id, 'not-traced')
        self.assertEqual(causes.explain(c, row('fastly', 'R-ED-4', 'served wrongly', 'fastly:200 (edge without SID validation)')).id,
                         'edge-without-validation')
        self.assertEqual(causes.explain(c, row('cloudfront', 'R-MO-1', 'refused wrongly', 'cloudfront:403 (validates, SR issued no SID)')).id,
                         'validation-before-sid')
        self.assertEqual(causes.explain(dict(c, rotation='none_eligible'), row('fastly', 'R-MO-1', 'refused wrongly', 'fastly:403')).id,
                         'sid-fallback-unsynced-key')


if __name__ == '__main__':
    unittest.main()
