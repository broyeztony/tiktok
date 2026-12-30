import unittest

from tiktok.matrix import transplant


def vcl(tables, recv):
    return (f'{tables}\nsub vcl_recv {{\n#--FASTLY RECV BEGIN\n  set req.x = 1;\n{recv}\n#--FASTLY RECV END\n}}\n\n'
            'sub vcl_deliver {\n#--FASTLY DELIVER BEGIN\n#--FASTLY DELIVER END\n}\n')


def snippet(name, priority, body):
    return f'# Snippet {name} : {priority}\n{body}\n# Snippet {name} end'


class TransplantTests(unittest.TestCase):
    def test_fastly_gets_the_reference_snippets_by_priority_and_its_tables(self):
        staging = vcl('table jwt_keys {\n    "k": "v",\n}\n\nacl geo_ips {\n}\n',
                      '\n'.join([snippet('jwt-recv', 6, 'jwt;'), snippet('recv-init', 10, 'init;'),
                                 snippet('cors', 80, 'cors staging;')]))
        prod = vcl('table geoblock {\n}\n', '\n'.join([snippet('recv-init', 10, 'init;'), snippet('cors', 100, 'cors prod;')]))
        out = transplant.fastly(staging, prod, lambda text: text)
        recv = out[out.index('sub vcl_recv'):out.index('sub vcl_deliver')]
        self.assertLess(recv.index('jwt;'), recv.index('init;'))           # priority 6 before 10
        self.assertIn('cors staging;', recv)
        self.assertNotIn('cors prod;', out)                                # a different snippet is replaced
        self.assertEqual(out.count('# Snippet recv-init : 10'), 1)         # an identical one is left alone
        head = out[:out.index('sub vcl_recv')]
        self.assertIn('table jwt_keys', head)
        self.assertIn('acl geo_ips', head)
        self.assertIn('table geoblock', head)                              # the target's own tables stay

    def test_snippets_follow_the_target_customer(self):
        staging = vcl('', snippet('recv-geo', 5, 'if (req.url ~ "^/out/v1/6play/") { }'))
        out = transplant.fastly(staging, vcl('', ''), lambda text: text.replace('6play', 'rtlde'))
        self.assertIn('/out/v1/rtlde/', out)


if __name__ == '__main__':
    unittest.main()
