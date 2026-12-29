import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).parent))
import proxylegacy
import recorder
import delivery


class ProxyTests(unittest.TestCase):
    def test_local_recv_uses_checkout_without_scenario(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(proxylegacy.local_recv(d))
            self.assertIn('return(pass)', file.read_text())
            self.assertIn('X-Forwarded-Proto', file.read_text())
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_local_recv_uses_active_secret_and_never_invents_one(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / 'main.tf'
            source.write_text('name = "sr-client-ip"\ncontent = <<-VCL\n'
                              'set req.http.X-SR-Proxy-Token = "${local.proxy_token}";\nVCL\n'
                              'name = "pass-all"\ncontent = "return(pass);"\n')
            secret = Path(d) / 'secrets.json'
            with self.assertRaisesRegex(ValueError, 'proxy_token'):
                proxylegacy.local_recv(d, secret, source)
            secret.write_text(json.dumps({'proxy_token': 'local-test-token'}))
            file = proxylegacy.local_recv(d, secret, source)
            self.assertIn('"local-test-token"', Path(file).read_text())

    def test_url_selects_route_and_rejects_unrelated_hosts(self):
        self.assertEqual(delivery.request_route('http://proxylegacy-sr-m6web.live.staging.6cloud.fr/a'), 'proxylegacy')
        self.assertEqual(delivery.request_route('https://sr-m6web.live.staging.6cloud.fr/a', fallback='proxylegacy'), 'direct')
        self.assertEqual(delivery.request_route('/a'), 'direct')
        for url in ('https://proxylegacy-sr-m6web.live.staging.6cloud.fr.evil.test/a',
                    'https://user@sr-m6web.live.staging.6cloud.fr/a',
                    'http://sr-m6web.live.staging.6cloud.fr:7690/a'):
            with self.assertRaises(ValueError):
                delivery.request_route(url)

    def test_catalog_adds_proxy_to_existing_bundle_without_refresh(self):
        profile = {'account': '374115518324', 'service': 'vod',
                   'request_hosts': ['sr.vod.staging.rtlde.bedrock.tech']}
        self.assertEqual(delivery.request_route('http://proxylegacy-sr.vod.staging.rtlde.bedrock.tech/a', profile), 'proxylegacy')
        with self.assertRaises(ValueError):
            delivery.request_route('http://proxylegacy-sr-m6web.live.staging.6cloud.fr/a', profile)

    def test_router_rejection_stops_both_timelines(self):
        trace = recorder.build({'path': '/a', 'route': 'direct'}, {
            'sr_url': 'http://127.0.0.1/a', 'sr': {'status': 498, 'headers': {},
            'observed': {'client_ip': '127.0.0.1'}}, 'stop_at_router': True}, {})
        for edge in ('fastly', 'cloudfront'):
            self.assertEqual([s['hop'] for s in trace['timelines'][edge]], ['player', 'sr', 'player'])
            self.assertEqual(trace['outcome'][edge]['status'], 498)

    def test_validation(self):
        for inp in ({'route': 'other'}, {'viewer_ip': '192.0.2.10'},
                    {'headers': {'X-Test': 'bad\r\nvalue'}}, {'headers': {'Content-Length': '4'}}):
            with self.assertRaises(ValueError):
                proxylegacy.request_options(inp)
        self.assertEqual(proxylegacy.request_options({'route': 'proxylegacy', 'viewer_ip': '192.0.2.10'})[3], '192.0.2.10')

    def test_direct_viewer_alias(self):
        with mock.patch.object(proxylegacy, 'alias_ready', return_value=True):
            self.assertEqual(proxylegacy.request_options({'viewer_ip': '127.0.2.2'})[1], '127.0.2.2')
        with mock.patch.object(proxylegacy, 'alias_ready', return_value=False):
            with self.assertRaisesRegex(ValueError, 'sudo ifconfig lo0 alias 127.0.2.2'):
                proxylegacy.request_options({'viewer_ip': '127.0.2.2'})

    def test_observed_fields_are_not_inferred(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'sr.log'
            p.write_text(json.dumps({'path': '/a', 'status_code': 498, 'client_ip': '127.0.0.1',
                                     'token_result': 'reject', 'sid': 'must-not-export'}) + '\n')
            row = proxylegacy.observed_request(p, 0, '/a')
            self.assertEqual(row['client_ip'], '127.0.0.1')
            self.assertNotIn('sid', row)

    @unittest.skipUnless(shutil.which('falco'), 'Falco is required')
    def test_real_vcl_overwrites_forgery_and_reaches_backend(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(302)
                self.send_header('Location', 'https://example.invalid/manifest')
                self.end_headers()
            def log_message(self, *args):
                pass
        backend = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / 'recv.vcl'
                p.write_text('if (fastly.ff.visits_this_service == 0 && req.restarts == 0) {\n'
                             'set req.http.X-SR-Client-IP = client.ip;\n'
                             'set req.http.X-SR-Proxy-Token = "dummy-local-secret";\n}\n'
                             'set req.hash_ignore_busy = true;\nreturn(pass);\n')
                answer, evidence = proxylegacy.run(str(p), backend.server_port, '/manifest',
                    '192.0.2.10', {'X-SR-Client-IP': 'forged', 'X-SR-Proxy-Token': 'forged'}, d)
                self.assertEqual(answer['status'], 302)
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0]['x-sr-client-ip'], '192.0.2.10')
                self.assertEqual(seen[0]['x-sr-proxy-token'], 'dummy-local-secret')
                self.assertEqual(evidence['forwarded_ip'], '192.0.2.10')
                self.assertNotIn('dummy-local-secret', json.dumps(evidence))
        finally:
            backend.shutdown()
            backend.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
