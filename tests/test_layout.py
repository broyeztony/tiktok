"""Entrypoints and resource paths survive the package move without a working-directory dependency."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tiktok import autoconfig, cli, notes, scenario_env
from tiktok.explorer import server as explorer_server
from tiktok.paths import PACKAGE, ROOT
from tiktok.ui import server as tracer_server


class LayoutTests(unittest.TestCase):
    def run_python(self, *args, cwd=ROOT):
        return subprocess.run([sys.executable, *map(str, args)], cwd=cwd,
                              capture_output=True, text=True, timeout=15, check=True)

    def test_module_and_legacy_cli_have_the_same_guide(self):
        legacy = self.run_python(ROOT / 'cli.py', 'guide', '--json')
        package = self.run_python('-m', 'tiktok', 'guide', '--json')
        self.assertEqual(json.loads(legacy.stdout), json.loads(package.stdout))
        self.assertEqual(legacy.stderr, package.stderr)

    def test_installed_symlink_works_outside_checkout(self):
        with tempfile.TemporaryDirectory(prefix='tiktok layout ') as directory:
            launcher = Path(directory) / 'tiktok'
            launcher.symlink_to(ROOT / 'cli.py')
            result = self.run_python(launcher, 'notes', '--for=git push', '--json', cwd=directory)
        payload = json.loads(result.stdout)
        self.assertTrue(payload['ok'])
        self.assertIn('no-commit-without-order', [note['id'] for note in payload['result']])

    def test_scenario_launcher_works_outside_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.run_python(ROOT / 'scenario.py', '--help', cwd=directory)
        self.assertIn('usage:', result.stdout)
        self.assertNotIn('Traceback', result.stderr)

    def test_runtime_state_and_ui_assets_keep_their_locations(self):
        self.assertEqual(Path(cli.LOCAL), ROOT / '.local')
        self.assertEqual(autoconfig.LOCAL, ROOT / '.local')
        self.assertEqual(scenario_env.PYTHON, ROOT / '.local/scenario-venv/bin/python')
        self.assertEqual(Path(notes.FILE), ROOT / 'knowledge/notes.yaml')
        self.assertEqual(Path(explorer_server.LOCAL), ROOT / '.local')
        self.assertEqual(Path(tracer_server.LOCAL), ROOT / '.local')
        for directory in (tracer_server.STATIC, explorer_server.STATIC):
            with self.subTest(directory=directory):
                self.assertTrue(Path(directory).is_relative_to(PACKAGE))
                self.assertTrue(Path(directory, 'index.html').is_file())
                self.assertTrue(Path(directory, 'app.js').is_file())
        self.assertEqual(Path(explorer_server.ALIASES['ui.css']), PACKAGE / 'ui/static/style.css')
        self.assertTrue(os.path.isfile(explorer_server.ALIASES['ui.css']))


if __name__ == '__main__':
    unittest.main()
