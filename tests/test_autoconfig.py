"""Offline setup tests: a failed refresh must never replace a working selection."""
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tiktok import autoconfig


class AuthenticationTests(unittest.TestCase):
    def test_protected_twin_is_the_same_deployment(self):
        profiles = {'m6web-prod-live': {'tenant': 'm6web', 'service': 'live', 'env': 'prod'},
                    'm6web-prod-live-protected': {'tenant': 'm6web', 'service': 'live', 'env': 'prod', 'tier': 'protected'},
                    'm6web-staging-live': {'tenant': 'm6web', 'service': 'live', 'env': 'staging'}}
        self.assertEqual(autoconfig.protected_twin(profiles, 'm6web-prod-live'), 'm6web-prod-live-protected')
        self.assertIsNone(autoconfig.protected_twin(profiles, 'm6web-staging-live'))
        self.assertIsNone(autoconfig.protected_twin(profiles, 'm6web-prod-live-protected'))

    def test_aws_authentication_failures_are_classified_without_leaking_output(self):
        import subprocess
        cases = [(['aws', 'sts', 'get-caller-identity'], 'Unable to locate credentials'),
                 (['aws', 'sts', 'get-caller-identity'], 'An error occurred (ExpiredToken) when calling the GetCallerIdentity operation'),
                 (['aws', 'sts', 'get-caller-identity'], 'Error loading SSO Token: Token does not exist'),
                 (['aws', 'sts', 'get-caller-identity'], 'The config profile (fixture) could not be found'),
                 (['python3', '/fixtures/fetch_cloudfront.py'],
                  'An error occurred (AccessDeniedException) when calling the ListKeys operation: Authentication failed')]
        for command, message in cases:
            with self.subTest(message=message), patch.object(autoconfig.subprocess, 'run', return_value=
                    subprocess.CompletedProcess(command, 1, '', message + ' secret-value')):
                with self.assertRaises(autoconfig.AwsAuthenticationRequired) as error:
                    autoconfig.run(command)
                self.assertNotIn('secret-value', str(error.exception))

    def test_permissions_and_fastly_errors_are_not_aws_login_failures(self):
        import subprocess
        for command, message in [(['aws', 'cloudfront-keyvaluestore', 'list-keys'], 'An error occurred (AccessDenied) when calling the ListKeys operation'),
                                 (['fastly', 'service', 'list'], 'Authentication failed')]:
            with self.subTest(command=command), patch.object(autoconfig.subprocess, 'run', return_value=
                    subprocess.CompletedProcess(command, 1, '', message)):
                with self.assertRaises(RuntimeError) as error:
                    autoconfig.run(command)
                self.assertNotIsInstance(error.exception, autoconfig.AwsAuthenticationRequired)

    def test_interactive_login_retries_same_profile(self):
        entry = {'aws_profile': '6cloud-staging', 'account': '311275790335'}
        with patch.object(autoconfig, 'configure', side_effect=[
                autoconfig.AwsAuthenticationRequired('expired'), '/ready']) as configure, \
                patch.object(autoconfig.sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', return_value='') as prompt, \
                patch('sys.stderr') as stderr:
            self.assertEqual(autoconfig.configure_with_auth('m6', entry, True, False), '/ready')
            self.assertEqual(configure.call_count, 2)
            self.assertEqual(configure.call_args_list[0], configure.call_args_list[1])
            prompt.assert_called_once()
            printed = ''.join(str(c.args[0]) for c in stderr.write.call_args_list)
            self.assertIn('6cloud-staging', printed)
            self.assertIn('311275790335', printed)

    def test_noninteractive_or_skipped_auth_never_retries(self):
        entry = {'aws_profile': '6cloud-staging', 'account': '311275790335'}
        for interactive, response in [(False, ''), (True, 's'), (True, EOFError())]:
            with self.subTest(interactive=interactive, response=response), \
                    patch.object(autoconfig, 'configure', side_effect=
                                 autoconfig.AwsAuthenticationRequired('expired')) as configure, \
                    patch.object(autoconfig.sys.stdin, 'isatty', return_value=interactive), \
                    patch('builtins.input', side_effect=[response]) as prompt, patch('sys.stderr'):
                with self.assertRaisesRegex(autoconfig.AwsAuthenticationRequired, '6cloud-staging'):
                    autoconfig.configure_with_auth('m6', entry)
                self.assertEqual(configure.call_count, 1)
                self.assertEqual(prompt.call_count, int(interactive))

    def test_retry_is_bounded(self):
        with patch.object(autoconfig, 'configure', side_effect=
                          autoconfig.AwsAuthenticationRequired('expired')) as configure, \
                patch.object(autoconfig.sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', return_value='') as prompt, patch('sys.stderr'):
            with self.assertRaises(autoconfig.AwsAuthenticationRequired):
                autoconfig.configure_with_auth('m6', {'aws_profile': 'test', 'account': '123'})
            self.assertEqual(configure.call_count, 2)
            prompt.assert_called_once()

    def test_skipped_login_continues_other_catalog_profiles(self):
        profiles = {'m6': {'aws_profile': 'test', 'account': '123'}, 'rtlde': {}}
        with patch.object(autoconfig, 'read_json', return_value={'profiles': profiles}), \
                patch.object(autoconfig, 'dependencies'), patch.object(autoconfig, 'ensure_runtime'), \
                patch.object(autoconfig.sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', return_value='s'), patch('sys.stderr'), \
                patch.object(autoconfig, 'configure', side_effect=[
                    autoconfig.AwsAuthenticationRequired('expired'), '/ready']) as configure:
            self.assertEqual(autoconfig.command([]), 1)
            self.assertEqual([c.args[0] for c in configure.call_args_list], ['m6', 'rtlde'])


class BatchTests(unittest.TestCase):
    def test_aws_failure_names_operation_without_echoing_sensitive_output(self):
        import subprocess
        error = ('An error occurred (AccessDeniedException) when calling the ListKeys operation: '
                 'secret-token https://private.example/signed')
        with patch.object(autoconfig.subprocess, 'run', return_value=
                          subprocess.CompletedProcess(['python3'], 1, '', error)):
            with self.assertRaisesRegex(RuntimeError, 'AWS ListKeys failed') as failure:
                autoconfig.run(['python3'])
            self.assertNotIn('secret-token', str(failure.exception))
            self.assertNotIn('private.example', str(failure.exception))

    def test_bundle_fetch_takes_keys_from_the_edges_else_generates_them(self):
        cfg = {'tokensConfig': {'mode': 'strict', 'sources': [{
            'format': 'bff-jwt', 'algo': 'HS512', 'keyRefs': ['front'],
            'extract': {'from': 'query', 'name': 'srtoken'}}]},
            'sidConfigs': {'token': {'format': 'jwt', 'algo': 'HS256', 'keyRefs': ['sid', 'fastly', 'nowhere']}}}
        entry = dict(name='fixture', account='123', aws_profile='test', fastly_service='svc',
                     stream_router_store='store', cloudfront_edge='edge', cloudfront_middle='middle',
                     service='live', request_hosts=[], hosts={}, presets=[])
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            autoconfig.write_private(directory / 'cloudfront-edge/kvs/store.json', {
                'front': json.dumps({'key': 'ZnJvbnQ='}), 'sid': json.dumps({'key': 'c2lk'})})
            vcl = 'table jwt_keys {\n  "fastly": "ZmFzdGx5",\n  "sid": "b3RoZXI=",\n}\nsub vcl_recv {}'
            responses = ['{"Account":"123"}', '{"ActiveVersion":44}', json.dumps({'Content': vcl}),
                         json.dumps([{'ItemKey': 'cfg:live', 'ItemValue': json.dumps(cfg)}]), '', '']
            with patch.object(autoconfig, 'run', side_effect=responses), \
                    patch.object(autoconfig, 'stream_router_build', return_value=('abc', None)):
                autoconfig.fetch_bundle(entry, directory)
            secrets = autoconfig.read_json(directory / 'secrets.json')
            generated = base64.b64decode(secrets.pop('nowhere'))
            self.assertEqual((len(generated), b'\0' in generated), (64, False))
            self.assertEqual(secrets, {'front': 'ZnJvbnQ=', 'frontauth': 'ZnJvbnQ=', 'sid': 'c2lk', 'fastly': 'ZmFzdGx5'})
            self.assertEqual((directory / 'secrets.json').stat().st_mode & 0o777, 0o600)
            profile = autoconfig.read_json(directory / 'profile.json')
            self.assertEqual((profile['secret_store'], profile['token_mode'], profile['generated_keys']),
                             ('secrets.json', 'bff-kvs', ['nowhere']))
            self.assertEqual(profile['stream_router_build'], 'abc')
            self.assertEqual(profile['limits'], ['key sid differs between Fastly and CloudFront: the Stream Router '
                                                 'signs with the CloudFront one'])

    def test_bundle_fetch_gives_compute_the_token_the_deployed_proxy_sends(self):
        entry = dict(name='fixture', account='123', aws_profile='test', fastly_service='svc', proxylegacy_service='px',
                     stream_router_store='store', cloudfront_edge='edge', cloudfront_middle='middle',
                     service='vod', request_hosts=[], hosts={}, presets=[])
        responses = [json.dumps({'Account': '123'}), json.dumps({'ActiveVersion': 5}),
                     json.dumps({'Content': 'sub vcl_recv { }'}), '[]', '', '']
        recv = 'set req.http.X-SR-Proxy-Token = "tok123";\nreturn(pass);\n'
        with tempfile.TemporaryDirectory() as tmp, patch.object(autoconfig, 'run', side_effect=responses), \
                patch.object(autoconfig, 'proxy_recv', return_value=recv), \
                patch.object(autoconfig, 'stream_router_build', side_effect=RuntimeError('aws failed')):
            autoconfig.fetch_bundle(entry, Path(tmp))
            self.assertEqual(autoconfig.read_json(Path(tmp) / 'secrets.json')['proxy_token'], 'tok123')
            profile = autoconfig.read_json(Path(tmp) / 'profile.json')
        self.assertIsNone(profile['stream_router_build'])                  # unreadable state: a limit, not a failure
        self.assertIn('not identified (RuntimeError)', profile['limits'][-1])

    def test_stream_router_build_is_the_state_src_hash_only_when_fastly_runs_that_package(self):
        entry = {'tenant': 'm6web', 'service': 'live', 'bff_environment': 'rtlmutu-staging'}
        state = {'resources': [
            {'type': 'null_resource', 'instances': [{'attributes': {'triggers': {'src_hash': 'src1'}}}]},
            {'type': 'fastly_service_compute', 'instances': [
                {'index_key': 'm6web_live', 'attributes': {'id': 'S1', 'package': [{'source_code_hash': 'pkg1'}]}}]}]}
        def api(files_hash):
            return lambda path, token: ({'active_version': {'number': 7}} if path.endswith('/details')
                                        else {'metadata': {'files_hash': files_hash}})
        with patch.dict(os.environ, {'FASTLY_API_KEY': 'k'}), \
                patch.object(autoconfig, 'run', return_value=json.dumps(state)) as run:
            with patch.object(autoconfig, 'fastly_api', side_effect=api('pkg1')):
                self.assertEqual(autoconfig.stream_router_build(entry), ('src1', None))
            self.assertIn('s3://6cloud-tfstates/fastly-m6web-staging/', run.call_args.args[0][3])
            with patch.object(autoconfig, 'fastly_api', side_effect=api('other')):
                self.assertIn('Terraform did not deploy', autoconfig.stream_router_build(entry)[1])
            self.assertIn('not in the 30_compute state',
                          autoconfig.stream_router_build(dict(entry, service='vod'))[1])
        with patch.dict(os.environ, {'FASTLY_API_KEY': ''}), patch.object(autoconfig, 'run', return_value=json.dumps(state)):
            self.assertIn('FASTLY_API_KEY is not set', autoconfig.stream_router_build(entry)[1])

    def test_no_arguments_prepares_every_profile_without_selecting_each(self):
        profiles = {'m6': {}, 'rtlde': {}}
        with patch.object(autoconfig, 'read_json', return_value={'profiles': profiles}), \
                patch.object(autoconfig, 'dependencies'), patch.object(autoconfig, 'ensure_runtime'), \
                patch.object(autoconfig, 'configure', return_value='/bundle') as configure:
            self.assertEqual(autoconfig.command([]), 0)
            self.assertEqual([c.args[0] for c in configure.call_args_list], ['m6', 'rtlde'])
            self.assertTrue(all(c.kwargs == {'select': False} for c in configure.call_args_list))

    def test_failed_profile_does_not_prevent_remaining_downloads(self):
        with patch.object(autoconfig, 'read_json', return_value={'profiles': {'m6': {}, 'rtlde': {}}}), \
                patch.object(autoconfig, 'dependencies'), patch.object(autoconfig, 'ensure_runtime'), \
                patch.object(autoconfig, 'configure', side_effect=[RuntimeError('login required'), '/ok']) as configure:
            self.assertEqual(autoconfig.command([], refresh=True), 1)
            self.assertEqual(configure.call_count, 2)
            self.assertTrue(all(c.args[2] for c in configure.call_args_list))

    def test_explicit_profile_remains_targeted(self):
        with patch.object(autoconfig, 'read_json', return_value={'profiles': {'m6': {}, 'rtlde': {}}}), \
                patch.object(autoconfig, 'dependencies'), patch.object(autoconfig, 'ensure_runtime'), \
                patch.object(autoconfig, 'configure', return_value='/ok') as configure:
            self.assertEqual(autoconfig.command(['--profile', 'rtlde']), 0)
            configure.assert_called_once_with('rtlde', {}, False, select=True)


class ConfigurationTests(unittest.TestCase):
    def test_batch_preserves_selection_and_selects_first_on_fresh_install(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch):
            autoconfig.configure('m6', self.entry, local=self.local, select=False)
            autoconfig.configure('rtlde', self.entry, local=self.local, select=False)
            self.assertEqual(autoconfig.registry(self.local)['selected'], 'm6')
            autoconfig.configure('rtlde', self.entry, local=self.local, select=True)
            autoconfig.configure('m6', self.entry, True, self.local, select=False)
            self.assertEqual(autoconfig.registry(self.local)['selected'], 'rtlde')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.local = Path(self.tmp.name)
        self.entry = {'token_mode': 'none', 'name': 'fixture'}

    @staticmethod
    def fetch(entry, directory):
        autoconfig.write_private(directory / 'profile.json', {'fixture': entry['name']})
        return {'fastly_version': 1}

    def configure(self, refresh=False):
        return autoconfig.configure('fixture', self.entry, refresh, self.local)

    def test_publish_then_reuse_without_fetch(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch) as fetch:
            first = self.configure()
            self.assertEqual(self.configure(), first)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(autoconfig.selected_profile(local=self.local), first)
            self.assertEqual(Path(first).stat().st_mode & 0o777, 0o600)
            manifest = autoconfig.read_json(Path(first).parent / 'manifest.json')
            self.assertIn('fetched_at', manifest)
            self.assertIn('profile.json', manifest['sha256'])

    def test_refresh_keeps_previous_generation(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch):
            first = self.configure()
            second = self.configure(refresh=True)
            self.assertNotEqual(first, second)
            self.assertTrue(Path(first).exists())
            self.assertEqual(autoconfig.selected_profile(local=self.local), second)

    def test_failed_download_leaves_registry_byte_identical(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch):
            first = self.configure()
        before = (self.local / 'delivery-selection.json').read_bytes()
        with patch.object(autoconfig, 'fetch_bundle', side_effect=RuntimeError('network failed')):
            with self.assertRaisesRegex(RuntimeError, 'network failed'):
                self.configure(refresh=True)
        self.assertEqual((self.local / 'delivery-selection.json').read_bytes(), before)
        self.assertTrue(Path(first).exists())

    def test_validation_failure_does_not_select_partial_bundle(self):
        with patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch), \
                patch.object(autoconfig, 'load_profile', side_effect=ValueError('wrong account')):
            with self.assertRaisesRegex(ValueError, 'wrong account'):
                self.configure()
        self.assertFalse((self.local / 'delivery-selection.json').exists())
        self.assertEqual(list((self.local / 'delivery-bundles').iterdir()), [])

    def test_changed_catalog_fetches_new_bundle(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch) as fetch:
            first = self.configure()
            self.entry['name'] = 'changed'
            self.assertNotEqual(self.configure(), first)
            self.assertEqual(fetch.call_count, 2)

    def test_changed_artifact_is_refetched(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch) as fetch:
            first = self.configure()
            Path(first).write_text('{"modified": true}')
            self.assertNotEqual(self.configure(), first)
            self.assertEqual(fetch.call_count, 2)

    def test_missing_artifact_is_refetched(self):
        with patch.object(autoconfig, 'load_profile'), \
                patch.object(autoconfig, 'fetch_bundle', side_effect=self.fetch) as fetch:
            first = self.configure()
            Path(first).unlink()
            self.assertNotEqual(self.configure(), first)
            self.assertEqual(fetch.call_count, 2)

    def test_dependency_error_names_missing_tools(self):
        with patch.object(autoconfig.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'aws, fastly, falco'):
                autoconfig.dependencies()

    def test_credentials_are_not_echoed_on_failure(self):
        import subprocess
        with patch.object(autoconfig.subprocess, 'run', return_value=
                          subprocess.CompletedProcess(['aws'], 1, 'secret-token', 'secret-token')):
            with self.assertRaises(RuntimeError) as error:
                autoconfig.run(['aws', 'sts', 'get-caller-identity'])
            self.assertNotIn('secret-token', str(error.exception))

    def test_fetch_pins_active_version_object(self):
        entry = dict(name='fixture', account='123', aws_profile='test', fastly_service='svc',
                     stream_router_store='store', cloudfront_edge='edge', cloudfront_middle='middle',
                     service='vod', token_mode='none', request_hosts=[], hosts={}, presets=[])
        responses = [json.dumps({'Account': '123'}), json.dumps({'ActiveVersion': {'Number': 5}}),
                     json.dumps({'Content': 'sub vcl_recv { }'}), '[]', '', '']
        with patch.object(autoconfig, 'run', side_effect=responses) as run, \
                patch.object(autoconfig, 'stream_router_build', return_value=(None, None)):
            versions = autoconfig.fetch_bundle(entry, self.local)
            self.assertEqual(versions['fastly_version'], 5)
            self.assertIn('--version=5', run.call_args_list[2].args[0])

    def test_prod_profile_hands_its_fastly_token_to_the_cli(self):
        entry = dict(name='fixture', account='123', aws_profile='test', fastly_service='svc', fastly_token_env='TK',
                     stream_router_store='store', cloudfront_edge='edge', cloudfront_middle='middle',
                     service='vod', token_mode='none', request_hosts=[], hosts={}, presets=[])
        responses = [json.dumps({'Account': '123'}), json.dumps({'ActiveVersion': 5}),
                     json.dumps({'Content': 'sub vcl_recv { }'}), '[]', '', '']
        with patch.dict(os.environ, {'TK': 'prod-token'}), patch.object(autoconfig, 'run', side_effect=responses) as run, \
                patch.object(autoconfig, 'stream_router_build', return_value=(None, None)):
            autoconfig.fetch_bundle(entry, self.local)
        fastly = [c for c in run.call_args_list if c.args[0][0] == 'fastly']
        self.assertEqual([c.kwargs.get('env') for c in fastly], [{'FASTLY_API_TOKEN': 'prod-token'}] * 3)
        with patch.dict(os.environ, {'TK': ''}), patch.object(autoconfig, 'run', return_value='{"Account":"123"}'):
            with self.assertRaisesRegex(ValueError, 'TK is not set'):
                autoconfig.fetch_bundle(entry, self.local)

    def test_wrong_aws_account_stops_before_fastly(self):
        with patch.object(autoconfig, 'run', return_value='{"Account":"wrong"}') as run:
            with self.assertRaisesRegex(ValueError, 'AWS account'):
                autoconfig.fetch_bundle({'aws_profile': 'test', 'account': '123'}, self.local)
            self.assertEqual(run.call_count, 1)

    def test_proxy_recv_keeps_the_deployed_recv_snippets_without_backend_routing(self):
        snippets = [{'Name': 'pass-all', 'Type': 'recv', 'Priority': '100', 'Content': 'return(pass);'},
                    {'Name': 'route-sr-legacy-live', 'Type': 'recv', 'Priority': '10', 'Content': 'set req.backend = F_x;'},
                    {'Name': 'x-forwarded-proto', 'Type': 'recv', 'Priority': '50', 'Content': 'set req.http.X = 1;'}]
        with patch.object(autoconfig, 'run', side_effect=[json.dumps({'ActiveVersion': 3}), json.dumps(snippets)]) as run:
            out = autoconfig.proxy_recv('svc')
        self.assertIn('--version=3', run.call_args.args[0])
        self.assertNotIn('F_x', out)
        self.assertLess(out.index('X = 1'), out.index('return(pass)'))     # by priority


class DeployedMovesTests(unittest.TestCase):
    def test_a_stream_router_weight_change_is_a_move(self):
        # m6web prod live, 2026-12: the pools went 95/5 -> 0/100 with no Fastly version change
        from tiktok import cli
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'sr.json').write_text(json.dumps({'cfg:live': '{"w": 95}', 'routing:live': '{}'}))
            entry = {'fastly_service': 'svc', 'stream_router_store': 'store1'}
            manifest = {'versions': {'fastly_version': 14}, '_path': os.path.join(tmp, 'profile.json')}
            with patch.object(autoconfig, 'active_version', return_value=14), \
                 patch.object(autoconfig, 'stream_router_store',
                              return_value={'cfg:live': '{"w": 0}', 'routing:live': '{}'}):
                moved, unknown = cli.deployed_moves(entry, manifest)
            self.assertIsNone(unknown)
            self.assertEqual(moved, ['Stream Router store store1 changed: cfg:live'])
            with patch.object(autoconfig, 'active_version', return_value=14), \
                 patch.object(autoconfig, 'stream_router_store',
                              return_value={'cfg:live': '{"w": 95}', 'routing:live': '{}'}):
                self.assertEqual(cli.deployed_moves(entry, manifest), ([], None))


if __name__ == '__main__':
    unittest.main()
