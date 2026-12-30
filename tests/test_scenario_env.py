import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tiktok import scenario_env


class ScenarioEnvironmentTests(unittest.TestCase):
    def test_missing_runtime_gives_make_command_without_installing(self):
        with patch.object(scenario_env, 'PYTHON', Path('/missing/python')), \
                patch.object(scenario_env.subprocess, 'run') as run, \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(scenario_env.run(['run', 'case.yaml']), 1)
            self.assertIn('e2e-setup', output.getvalue())
            self.assertIn('no venv activation', output.getvalue())
            run.assert_not_called()

    def test_ready_runtime_replaces_cli_preserving_arguments(self):
        with tempfile.NamedTemporaryFile() as python, \
                patch.object(scenario_env, 'PYTHON', Path(python.name)), \
                patch.object(scenario_env.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(scenario_env.os, 'execv') as execv:
            args = ['run', 'path with spaces.yaml', '--gif=demo.gif', '--var', 'x=a b']
            scenario_env.run(args)
            self.assertEqual(run.call_args.args[0][-1], 'gif')
            self.assertEqual(execv.call_args.args[0], python.name)
            self.assertEqual(execv.call_args.args[1][2:], args)

    def test_broken_or_outdated_runtime_does_not_start_scenario(self):
        with tempfile.NamedTemporaryFile() as python, \
                patch.object(scenario_env, 'PYTHON', Path(python.name)), \
                patch.object(scenario_env.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)), \
                patch.object(scenario_env.os, 'execv') as execv, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(scenario_env.run(['run', 'case.yaml']), 1)
            execv.assert_not_called()

    def test_help_does_not_require_runtime(self):
        with patch.object(scenario_env.subprocess, 'run') as run, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
            scenario_env.run(['--help'])
        self.assertEqual(result.exception.code, 0)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
