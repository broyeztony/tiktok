import unittest

from tiktok.ui import jobs


class JobsTests(unittest.TestCase):
    def test_the_screen_picks_among_fixed_commands(self):
        self.assertEqual(jobs.commands('run', {'aspects': 'pools=protected', 'bases': ['m6web-prod-live']}),
                         [['matrix', 'run', '--base=m6web-prod-live', '--aspects=pools=protected']])
        self.assertEqual(jobs.commands('run', {}), [['matrix', 'run']])
        self.assertEqual(jobs.commands('refresh', {})[-2:], [['inventory', 'refresh', '--prod'], ['reconfig']])
        for kind, options in (('run', {'bases': ['0;rm']}), ('run', {'aspects': 'pools=x'}), ('run', {'bases': [1]}),
                              ('shell', {})):
            with self.subTest(kind=kind, options=options), self.assertRaises(ValueError):
                jobs.commands(kind, options)


if __name__ == '__main__':
    unittest.main()
