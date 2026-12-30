import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tiktok.matrix import bffgo


class MinterTests(unittest.TestCase):
    def test_overlay_key_is_the_real_path_when_the_cache_is_a_symlink(self):
        """go resolves its cwd: an overlay key through a symlink (a worktree linking .local/bff-go) matches nothing."""
        empty_tar = io.BytesIO()
        tarfile.open(fileobj=empty_tar, mode='w').close()
        builds = []

        def run(cmd, **kw):
            if cmd[0] == 'go':
                with open(cmd[cmd.index('-overlay') + 1]) as f:
                    builds.append((kw['cwd'], json.load(f)['Replace']))
            return subprocess.CompletedProcess(cmd, 0, stdout=empty_tar.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, 'real')
            os.mkdir(real)
            os.symlink(real, os.path.join(tmp, 'link'))
            with patch.object(bffgo, 'CACHE', os.path.join(tmp, 'link')), patch.object(bffgo.subprocess, 'run', run):
                bffgo.minter.__wrapped__('abc')
            real = os.path.realpath(real)
            (cwd, replace), = builds
            self.assertEqual(cwd, os.path.join(real, 'abc'))
            self.assertEqual(list(replace), [os.path.join(real, 'abc', 'cmd', 'tiktok-mint', 'main.go')])


if __name__ == '__main__':
    unittest.main()
