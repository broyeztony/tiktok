import unittest

import json, os, tempfile

from tiktok.guardrails import Refused, check, key_values, redact


class Guardrails(unittest.TestCase):
    def test_reads_pass(self):
        for command in (['terraform', 'plan', '-out=x.tfplan'], ['terraform', 'show', '-json', 'x.tfplan'],
                        ['terraform', 'workspace', 'select', 'rtlde-staging'],
                        ['fastly', 'service', 'describe', '--service-id=X', '--json'],
                        ['fastly', 'vcl', 'snippet', 'list', '--service-id', 'X', '--version', '3'],
                        ['fastly', 'compute', 'build'],
                        ['aws', 'cloudfront', 'list-distributions', '--profile', 'p'],
                        ['aws', 'sts', 'get-caller-identity'], ['aws', 's3', 'ls', 's3://b/'],
                        ['aws', 's3', 'cp', 's3://b/k', '/tmp/k'], ['git', 'push']):
            check(command)

    def test_writes_refused(self):
        for command in (['terraform', 'apply', 'x.tfplan'], ['terraform', 'destroy'], ['terraform', 'import', 'a', 'b'],
                        ['terraform', 'state', 'rm', 'a'], ['terraform', 'workspace', 'delete', 'w'],
                        ['/usr/local/bin/terraform', 'apply'],
                        ['fastly', 'service-version', 'activate', '--service-id=X'],
                        ['fastly', 'dictionary-entry', 'update', '--key=k'], ['fastly', 'purge', '--all'],
                        ['aws', 'cloudfront', 'update-distribution'], ['aws', 'cloudfront-keyvaluestore', 'put-key'],
                        ['aws', 'secretsmanager', 'put-secret-value'], ['aws', 's3', 'cp', '/tmp/k', 's3://b/k'],
                        ['aws', 's3', 'rm', 's3://b/k']):
            with self.assertRaises(Refused, msg=command):
                check(command)

    def test_key_values_are_redacted(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'b1'))
            with open(os.path.join(d, 'b1', 'secrets.json'), 'w') as f:
                json.dump({'sid_key_bedrock_v1': 'c2VjcmV0LWtleS12YWx1ZS0x', 'short': 'abc'}, f)
            out = redact('{"k": "c2VjcmV0LWtleS12YWx1ZS0x", "abc": 1}', key_values(d))
        self.assertNotIn('c2VjcmV0LWtleS12YWx1ZS0x', out)
        self.assertIn('"abc"', out)


if __name__ == '__main__':
    unittest.main()
