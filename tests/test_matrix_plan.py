import json
import os
import subprocess
import tempfile
import unittest

from tiktok.matrix import plan
from tests.test_matrix_transplant import snippet, vcl


def snip(name, kind, priority, content):
    return {'name': name, 'type': kind, 'priority': priority, 'content': content}


class PlanTests(unittest.TestCase):
    def test_fastly_applies_planned_snippets_and_tables(self):
        deployed = vcl('table token_config {\n    "enabled": "false",\n}\n',
                       '\n'.join([snippet('jwt-recv', 6, 'old jwt;'), snippet('recv-init', 10, 'init;'),
                                  snippet('gone', 20, 'gone;')]))
        before = [snip('jwt-recv', 'recv', 6, 'old jwt;'), snip('recv-init', 'recv', 10, 'init;'), snip('gone', 'recv', 20, 'gone;')]
        after = [snip('jwt-recv', 'recv', 6, 'new jwt;\n'), snip('recv-init', 'recv', 10, 'init;'),
                 snip('geo', 'recv', 8, 'geo;'), snip('deliver-x', 'deliver', 100, 'x;')]
        out = plan.fastly(deployed, before, after, {'token_config': {'enabled': 'true'}, 'jwt_keys': {'k1': 'v1'}})
        recv = out[out.index('sub vcl_recv'):out.index('sub vcl_deliver')]
        self.assertIn('new jwt;', recv)
        self.assertNotIn('old jwt;', out)
        self.assertNotIn('gone;', out)                                  # dropped by the plan
        self.assertLess(recv.index('new jwt;'), recv.index('geo;'))     # priority 6 < 8 < 10
        self.assertLess(recv.index('geo;'), recv.index('init;'))
        self.assertIn('x;', out[out.index('sub vcl_deliver'):])
        self.assertIn('table token_config {\n    "enabled": "true",\n}', out)
        self.assertIn('table jwt_keys {\n    "k1": "v1",\n}', out[:out.index('sub vcl_recv')])

    def test_build_touches_only_the_profile_of_the_planned_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, 'bundle')
            for hop in ('cloudfront-edge', 'cloudfront-middle'):
                os.makedirs(os.path.join(src, hop, 'functions'))
                with open(os.path.join(src, hop, 'snapshot.json'), 'w') as f:
                    json.dump({'functions': ['fn-edge'] if hop == 'cloudfront-edge' else []}, f)
            with open(os.path.join(src, 'cloudfront-edge', 'functions', 'fn-edge.js'), 'w') as f:
                f.write('old();')
            for name, text in (('edge.vcl', vcl('', snippet('jwt-recv', 6, 'old;'))),
                               ('legacy-edge.vcl', vcl('', snippet('jwt-recv', 6, 'legacy-old;'))), ('sr.json', '{}'),
                               ('profile.json', '{"name": "p"}')):
                with open(os.path.join(src, name), 'w') as f:
                    f.write(text)
            tgt = {'sr_config': os.path.join(src, 'sr.json'), 'vcl': os.path.join(src, 'edge.vcl'),
                   'edge_snapshot': os.path.join(src, 'cloudfront-edge'), 'middle_snapshot': os.path.join(src, 'cloudfront-middle')}
            change = lambda address, kind, after, before=None: {
                'address': address, 'type': kind, 'change': {'actions': ['update'], 'after': after, 'before': before or after}}
            plans = [{'resource_changes': [
                change('svc', 'fastly_service_vcl', {'id': 'S1', 'snippet': [snip('jwt-recv', 'recv', 6, 'new;')]},
                       {'id': 'S1', 'snippet': [snip('jwt-recv', 'recv', 6, 'old;')]}),
                change('other', 'fastly_service_vcl', {'id': 'S2', 'snippet': []}),
                change('legacy', 'fastly_service_vcl', {'id': 'S3', 'snippet': [snip('jwt-recv', 'recv', 6, 'legacy-new;')]},
                       {'id': 'S3', 'snippet': [snip('jwt-recv', 'recv', 6, 'legacy-old;')]}),
                change('fn', 'aws_cloudfront_function', {'name': 'fn-edge', 'code': 'new();'}),
            ]}]
            path, applied = plan.build(plans, {'fastly_service': 'S1'}, tgt, os.path.join(tmp, 'out'))
            self.assertEqual(applied, ['svc', 'fn'])
            with open(os.path.join(tmp, 'out', 'edge.vcl')) as f:
                self.assertIn('new;', f.read())
            # the legacy pair's service goes onto legacy_vcl, never onto vcl
            path, applied = plan.build(plans, {'fastly_service': 'S1', 'legacy_fastly_service': 'S3'},
                                       dict(tgt, legacy_vcl=os.path.join(src, 'legacy-edge.vcl')), os.path.join(tmp, 'out'))
            self.assertEqual(applied, ['svc', 'legacy', 'fn'])
            with open(os.path.join(tmp, 'out', 'legacy-edge.vcl')) as f:
                text = f.read()
                self.assertIn('legacy-new;', text)
                self.assertNotIn('legacy-old;', text)
            with open(os.path.join(tmp, 'out', 'edge.vcl')) as f:
                self.assertNotIn('legacy', f.read())
            with open(os.path.join(tmp, 'out', 'cloudfront-edge', 'functions', 'fn-edge.js')) as f:
                self.assertEqual(f.read(), 'new();')
            self.assertEqual(plan.build(plans, {'fastly_service': 'S9'}, dict(tgt, edge_snapshot=tgt['middle_snapshot']),
                                        os.path.join(tmp, 'none')), (None, []))


class TrapTests(unittest.TestCase):
    def rc(self, address, type_, actions, after=None):
        return {'address': address, 'type': type_, 'change': {'actions': actions, 'after': after or {}}}

    def test_plan_path_resolves_from_the_terraform_folder(self):
        with tempfile.TemporaryDirectory() as repo:
            os.makedirs(os.path.join(repo, '.cloud/terraform/60_fastly'))
            with open(os.path.join(repo, '.cloud/terraform/60_fastly/ws.json'), 'w') as f:
                json.dump({'resource_changes': []}, f)
            subprocess.run(['git', 'init', '-q', repo], check=True)
            here = os.getcwd()
            os.chdir(repo)
            try:
                self.assertEqual(plan.load('60_fastly/ws.json'), {'resource_changes': []})
                with self.assertRaises(SystemExit):
                    plan.load('60_fastly/missing.tfplan')
            finally:
                os.chdir(here)

    def test_all_creates_is_refused(self):
        p = {'resource_changes': [self.rc(f'fastly_service_vcl.s[{i}]', 'fastly_service_vcl', ['create']) for i in range(6)]}
        refuse, why = plan.traps([p])
        self.assertTrue(refuse)
        self.assertIn('tf-state-key', why[0])
        p['resource_changes'].append(self.rc('fastly_service_vcl.t', 'fastly_service_vcl', ['update']))
        self.assertFalse(plan.traps([p])[0])

    def test_secret_value_and_leading_slash_are_explained(self):
        p = {'resource_changes': [
            self.rc('aws_secretsmanager_secret_version.sid_key["6play"]', 'aws_secretsmanager_secret_version', ['update']),
            self.rc('aws_cloudfront_distribution.e', 'aws_cloudfront_distribution', ['update'],
                    {'ordered_cache_behavior': [{'path_pattern': '*/rtlde/*'}, {'path_pattern': '*rtlde/*'}]})]}
        refuse, why = plan.traps([p])
        self.assertFalse(refuse)
        self.assertEqual(len(why), 2)
        self.assertIn('*/rtlde/*', why[1])


if __name__ == '__main__':
    unittest.main()
