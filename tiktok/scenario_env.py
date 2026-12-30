"""Select the repository-managed scenario runtime without changing the user's shell."""
import os
import shlex
import subprocess
import sys

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = PROJECT_ROOT
PYTHON = HERE / '.local/scenario-venv/bin/python'
REQUIREMENTS = HERE / 'requirements-scenario.txt'
PROBE = '''
import sys
from pathlib import Path
from importlib.metadata import version
import yaml, PIL, playwright
for line in Path(sys.argv[1]).read_text().splitlines():
    if line.strip() and not line.startswith('#'):
        name, expected = line.strip().split('==')
        if version(name) != expected:
            raise RuntimeError('Scenario dependencies need updating')
if sys.argv[2] == 'gif':
    from playwright.sync_api import sync_playwright
    with sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).is_file():
            raise RuntimeError('Chromium is missing')
'''


def run(args):
    # Help/argument discovery must work before setup and must not download anything.
    if not args or '--help' in args or '-h' in args:
        from tiktok import scenario
        return scenario.command(args)
    setup = f'make -C {shlex.quote(str(HERE))} e2e-setup'
    try:
        if not PYTHON.is_file():
            raise OSError('Missing managed Python')
        gif = any(arg == '--gif' or arg.startswith('--gif=') for arg in args)
        result = subprocess.run([str(PYTHON), '-c', PROBE, str(REQUIREMENTS),
                                 'gif' if gif else 'check'], capture_output=True, timeout=30)
        if result.returncode:
            raise OSError('Missing or outdated scenario dependencies')
        # Replace the CLI process: exit codes and Ctrl-C reach the scenario runner directly.
        os.execv(str(PYTHON), [str(PYTHON), str(HERE / 'scenario.py'), *args])
    except (OSError, subprocess.TimeoutExpired):
        print(f'Scenario runtime is missing, incomplete or outdated. Run:\n  {setup}\n'
              'Then retry the same tiktok command; no venv activation is needed.', file=sys.stderr)
        return 1
