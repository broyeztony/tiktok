import hashlib
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tiktok.matrix import revisions


class RevisionTests(unittest.TestCase):
    def test_commit_for_finds_the_commit_of_30_compute_src_hash(self):
        with tempfile.TemporaryDirectory() as repo, patch.object(revisions, 'SR_ROOT', repo):
            git = lambda *a: subprocess.run(['git', '-C', repo, *a], check=True, capture_output=True, text=True).stdout
            git('init', '-q')
            os.makedirs(os.path.join(repo, 'src', 'pkg'))
            files = {'src/main.go': b'package main\n', 'src/go.mod': b'module x\n', 'src/pkg/a.go': b'package a\n',
                     'src/README.md': b'not hashed\n'}
            for path, content in files.items():
                with open(os.path.join(repo, path), 'wb') as f:
                    f.write(content)
            git('add', '.')
            git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'one')
            first = git('rev-parse', 'HEAD').strip()
            # Terraform: sha256(join("", [filesha256(f) for f in sort(src files)])), paths relative to src/
            wanted = hashlib.sha256(''.join(hashlib.sha256(files['src/' + f]).hexdigest()
                                            for f in sorted(['main.go', 'go.mod', 'pkg/a.go'])).encode()).hexdigest()
            self.assertEqual(revisions.src_hash(first), wanted)
            with open(os.path.join(repo, 'src/main.go'), 'ab') as f:
                f.write(b'// changed\n')
            git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', 'two')
            revisions.commit_for.cache_clear()
            self.assertEqual(revisions.commit_for(wanted), first)       # the older commit, not HEAD
            self.assertIsNone(revisions.commit_for('0' * 64))


if __name__ == '__main__':
    unittest.main()
