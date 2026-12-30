"""Offline test of the `tiktok inventory show` filters."""
import tempfile
import unittest

from tiktok import cli


class InventoryFilterTests(unittest.TestCase):
    def test_every_filter_is_a_case_insensitive_substring_of_its_column(self):
        with tempfile.NamedTemporaryFile('w', suffix='.tsv') as f:
            f.write('tenant\tservice\ttier\tkind\n'
                    'rtlmutu/rtlhu\tvod\tlegacy\tfastly edge (vcl)\n'
                    'rtlmutu/rtlhu\tlive\tnominal\tstream-router (compute)\n'
                    'rtlde/rtlde\tvod\tlegacy\tfastly edge (vcl)\n')
            f.flush()
            rows = cli.inventory_rows(f.name, {'tenant': 'HU', 'kind': 'fastly'})
        self.assertEqual([r[0] for r in rows], ['tenant', 'rtlmutu/rtlhu'])
        self.assertEqual(rows[1][1], 'vod')

    def test_legacy_filter_keeps_protected_legacy_and_excludes_it_from_no(self):
        with tempfile.NamedTemporaryFile('w', suffix='.tsv') as f:
            f.write('tier\tlegacy\tdistribution\n'
                    'protected\tyes\tprotected-legacy-edge-cf.live\n'
                    'protected\tno\tprotected-edge-cf.live\n'
                    'legacy\tyes\tlegacy-edge-cf.live\n')
            f.flush()
            legacy = [r[2] for r in cli.inventory_rows(f.name, {'legacy': 'yes'})[1:]]
            not_legacy = [r[2] for r in cli.inventory_rows(f.name, {'legacy': 'no', 'tier': 'protected'})[1:]]
        self.assertEqual(legacy, ['protected-legacy-edge-cf.live', 'legacy-edge-cf.live'])
        self.assertEqual(not_legacy, ['protected-edge-cf.live'])



class GuideTests(unittest.TestCase):
    def test_every_command_of_the_guide_exists(self):
        for _, _, steps in cli.GUIDE:
            for command, _ in steps:
                with self.subTest(command=command):
                    self.assertIn(command.split()[1], cli.BY_NAME)

if __name__ == '__main__':
    unittest.main()


class ManifestTests(unittest.TestCase):
    CATALOGUE = {
        'rtlde-staging-vod': {'service': 'vod', 'env': 'staging', 'tenant': 'rtlde',
                              'hosts': {'middle': 'middle.vod', 'cloudfront': 'edge-cf.vod'},
                              'material': {'DASH static': '/a.mpd'}, 'material_follow_up': {'MSS': '/a.ismc'}},
        'rtlde-staging-live': {'service': 'live', 'env': 'staging', 'tenant': 'rtlde',
                               'hosts': {'middle': 'middle.live'}, 'material': {'DASH live': '/l.mpd'}},
    }

    def test_filters_and_host_build_the_urls(self):
        rows = cli.manifest_rows(self.CATALOGUE, {'type': 'vod', 'host': 'cloudfront'})
        self.assertEqual([(r['kind'], r['follow_up'], r['url']) for r in rows],
                         [('DASH static', False, 'https://edge-cf.vod/a.mpd'), ('MSS', True, 'https://edge-cf.vod/a.ismc')])
        self.assertEqual([r['url'] for r in cli.manifest_rows(self.CATALOGUE, {'profile': 'rtlde-staging-live'})],
                         ['https://middle.live/l.mpd'])

    def test_classify_reads_relativity(self):
        from tiktok.material import classify
        fmt, refs = classify.refs_of('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n#EXT-X-MEDIA:URI="/a.m3u8"\n')
        self.assertEqual(fmt, 'master')
        self.assertEqual(classify.refs_of('\x00\x00\x00 ftyp')[0], 'not a manifest')
        self.assertEqual([classify.relativity(u) for _, u in refs], ['relative', 'path-absolute'])


class RefreshTests(unittest.TestCase):
    def test_keeps_what_plays_replaces_broken_roots_and_rederives_children(self):
        from unittest import mock
        from tiktok.material import refresh
        d = '/t/output/' + 'a' * 40
        entry = {'hosts': {'middle': 'm'}, 'material': {'DASH static': '/old.mpd', 'HLS static master': '/ok.m3u8'},
                 'material_follow_up': {'DASH from USP': '/old.ism/Manifest.mpd'}}
        good = {'/ok.m3u8', d + '/static/new.mpd', d + '/e.ism/Manifest.mpd'}
        with mock.patch.object(refresh, 'plays', lambda bases, p, fmt: bases[0] if p in good else None), \
             mock.patch.object(refresh, 'derive', lambda kind, url: d + '/e.ism/Manifest.mpd'):
            rows = refresh.refresh(entry, refresh.Cached(lambda: ['/x/static/a.m3u8', '/broken/static/b.mpd', d + '/static/new.mpd']))
        self.assertEqual([(k, n, w) for _, k, _, w, n in rows], [
            ('DASH static', 'replaced', d + '/static/new.mpd'),
            ('HLS static master', 'plays', '/ok.m3u8'),
            ('DASH from USP', 'derived from DASH static', d + '/e.ism/Manifest.mpd')])

    def test_discovery_runs_only_when_a_root_is_broken(self):
        from unittest import mock
        from tiktok.material import refresh
        calls = []
        with mock.patch.object(refresh, 'plays', lambda bases, p, fmt: bases[0]):
            refresh.refresh({'hosts': {'middle': 'm'}, 'material': {'DASH live': '/a.mpd'}},
                            refresh.Cached(lambda: calls.append(1) or []))
        self.assertEqual(calls, [])
