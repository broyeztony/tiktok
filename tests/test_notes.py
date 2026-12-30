"""knowledge/notes.yaml stays servable: valid notes, real refs and commands, and the right note at the right time."""
import json
import os
import subprocess
import tempfile
import unittest
import sys

from tiktok import cli
from tiktok import notes

NOTES = notes.load()


class TestFile(unittest.TestCase):
    def test_ids_unique_and_kebab(self):
        ids = [n['id'] for n in NOTES]
        self.assertEqual(len(ids), len(set(ids)), 'duplicate ids')
        for i in ids:
            self.assertRegex(i, r'^[a-z0-9]+(-[a-z0-9]+)*$')

    def test_fields(self):
        for n in NOTES:
            with self.subTest(n['id']):
                self.assertIn(n['kind'], notes.KINDS)
                self.assertTrue(n.get('for'), 'no for')
                self.assertLessEqual(set(n) - {'id', 'kind', 'for', 'scope', 'when', 'text', 'ref'}, set())
                self.assertLessEqual(set(n.get('scope') or {}), set(notes.SCOPES))
                self.assertLessEqual(len(n['text'].splitlines()), notes.MAX_LINES)
                if n.get('when'):
                    m = notes.WHEN.match(n['when'])
                    self.assertTrue(m, n['when'])
                    self.assertIn(m.group(2), notes.FACTS)

    def test_for_names_a_real_command(self):
        for n in NOTES:
            for p in notes.patterns(n):
                words = p.split()
                with self.subTest(n['id'], pattern=p):
                    self.assertIn(words[0], notes.TOOLS)
                    if words[0] == 'tiktok' and len(words) > 1:
                        self.assertIn(words[1], cli.BY_NAME)

    def test_refs_exist(self):
        for n in NOTES:
            if n.get('ref'):
                repo = n['ref'].partition(':')[0]
                if not os.path.isdir(notes.ROOTS.get(repo, '')):
                    continue                      # cdn-video checkout absent on this machine
                with self.subTest(n['id']):
                    self.assertTrue(notes.ref_exists(n['ref']), n['ref'])

    def test_at_most_ten_global_musts(self):
        self.assertLessEqual(len(notes.global_musts(NOTES)), notes.MAX_GLOBAL_MUST)


class TestParse(unittest.TestCase):
    def test_subset(self):
        got = notes.parse('# c\n- id: a\n  for: [\'*\', git push]\n  scope: {layer: [10_x, 20_y], env: prod}\n'
                          '  when: f != "v"\n  text: |\n    one: two\n    # not a comment\n- id: b\n  text: x\n')
        self.assertEqual(got, [{'id': 'a', 'for': ['*', 'git push'], 'scope': {'layer': ['10_x', '20_y'], 'env': 'prod'},
                                'when': 'f != "v"', 'text': 'one: two\n# not a comment'}, {'id': 'b', 'text': 'x'}])


def checkout(name, origin, layer):
    """A checkout named `name` with that origin; the directory of its layer, not initialised."""
    root = os.path.join(tempfile.mkdtemp(), name)
    subprocess.run(['git', 'init', '-q', root], check=True)
    subprocess.run(['git', '-C', root, 'remote', 'add', 'origin', origin], check=True)
    d = os.path.join(root, '.cloud', 'terraform', layer)
    os.makedirs(os.path.join(d, '.terraform'))
    return d


class TestSelection(unittest.TestCase):
    KEY = 'github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/60_fastly.tfstate'

    def ids(self, command, cwd, **kw):
        return [n['id'] for n in notes.applicable(command, cwd=cwd, **kw)]

    def test_state_key_note_before_init_without_key(self):
        layer = checkout('cdn-video', 'git@github.m6web.fr:Blackburst/cdn-video.git', '60_fastly')
        self.assertIn('tf-state-key', self.ids('terraform init', layer, kinds=['gotcha']))
        self.assertNotIn('tf-state-key', self.ids(f'terraform init -reconfigure -backend-config="key={self.KEY}"', layer))
        self.assertIn('tf-state-key', self.ids('terraform plan -var-file=vars/rtlde-staging.tfvars', layer))
        with open(os.path.join(layer, '.terraform', 'terraform.tfstate'), 'w') as f:
            json.dump({'backend': {'config': {'key': self.KEY}}}, f)
        self.assertNotIn('tf-state-key', self.ids('terraform plan', layer))
        self.assertNotIn('tf-state-key', self.ids('tfplan 60_fastly rtlde-staging', layer))

    def test_scope_from_the_command(self):
        ctx = notes.context('cd .cloud/terraform/10_secrets && FASTLY_API_KEY=x terraform plan -var-file=vars/rtlmutu-prod.tfvars',
                            cwd='/tmp')
        self.assertEqual((ctx['layer'], ctx['tenant'], ctx['env']), ('10_secrets', 'rtlmutu', 'prod'))
        ctx = notes.context('tfplan 30_compute fastly-rtlde-staging', cwd='/tmp')
        self.assertEqual((ctx['layer'], ctx['tenant'], ctx['env']), ('30_compute', 'rtlde', 'staging'))

    def test_scope_filters(self):
        only = [n for n in NOTES if n['id'] == 'tf-kvs-seeded-once']
        self.assertTrue(notes.applicable('tfplan 60_cloudfront rtlde-staging', given={'repo': 'cdn-video'}, notes=only))
        self.assertFalse(notes.applicable('tfplan 60_fastly rtlde-staging', given={'repo': 'cdn-video'}, notes=only))
        self.assertFalse(notes.applicable('tfplan 60_cloudfront x', given={'repo': 'stream-router'}, notes=only))
        sops = [n for n in NOTES if n['id'] == 'tf-prod-sops-techlead']
        self.assertTrue(notes.applicable('tfplan 60_fastly videoland-prod', given={'repo': 'cdn-video'}, notes=sops))
        self.assertFalse(notes.applicable('tfplan 60_fastly videoland-staging', given={'repo': 'cdn-video'}, notes=sops))

    def test_globs_and_flags(self):
        self.assertIn('rewriter-variants', self.ids('pnpm build:manifest-rewriter-mpv2', '/tmp'))
        self.assertNotIn('tiktok-falco-proxy', self.ids('tiktok falco x.vcl --port 3130', '/tmp'))
        self.assertIn('tiktok-falco-proxy', self.ids('tiktok falco x.vcl --proxy', '/tmp'))

    def test_json_answers_carry_only_triggered_notes(self):
        self.assertTrue(all(n.get('when') for n in notes.applicable('tiktok falco --proxy', when_only=True)))

    def test_silent_for_unrelated_commands(self):
        self.assertEqual(self.ids('ls -la', '/tmp'), [])

    def test_heredocs_and_quotes_are_data(self):
        self.assertEqual(self.ids("python3 - <<'EOF'\nx = 'a && terraform apply'\nterraform apply\nEOF\necho ok", '/tmp'), [])
        self.assertEqual(self.ids('echo "terraform apply; tfapply 60_fastly x"', '/tmp'), [])
        self.assertIn('never-apply', self.ids("cat > f <<EOF\nx\nEOF\nterraform -chdir=y apply z.tfplan", '/tmp'))
        self.assertEqual([p for p, _ in notes.segments('A=1 terraform -chdir=x plan | tee o; git push && gh pr create')],
                         [['terraform', 'plan'], ['tee', 'o'], ['git', 'push'], ['gh', 'pr', 'create']])


class TestHook(unittest.TestCase):
    def pre_bash(self, command, cwd='/tmp', event='pre-bash', key='command'):
        import contextlib, io, sys
        out, stdin = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(json.dumps({'tool_input': {key: command}, 'cwd': cwd}))
        try:
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.hook(event), 0)
        finally:
            sys.stdin = stdin
        return json.loads(out.getvalue())['hookSpecificOutput'] if out.getvalue() else None

    def test_silent_explains_or_denies(self):
        self.assertIsNone(self.pre_bash('ls -la'))
        said = self.pre_bash('git push')
        self.assertIn('no-commit-without-order', said['additionalContext'])
        self.assertNotIn('permissionDecision', said)
        self.assertEqual(self.pre_bash('tf' + 'apply 60_fastly rtlde-staging')['permissionDecision'], 'deny')

    def test_write_explains_never_denies(self):
        runbook = 'tfplan 60_fastly videoland-prod\ntf' + 'apply 60_fastly videoland-prod\n'
        said = self.pre_bash(runbook, event='pre-write', key='content')
        self.assertIn('fastly-key-per-env', said['additionalContext'])
        self.assertNotIn('permissionDecision', said)
        self.assertIn('fastly-key-per-env', self.pre_bash(runbook, event='pre-write', key='new_string')['additionalContext'])
        self.assertIsNone(self.pre_bash('x = 1\n', event='pre-write', key='content'))


class TestNotesCLI(unittest.TestCase):
    def test_notes_without_companion_checkouts(self):
        with tempfile.TemporaryDirectory() as root:
            env = dict(os.environ, STREAM_ROUTER=os.path.join(root, 'missing-router'),
                       CDN_VIDEO=os.path.join(root, 'missing-cdn'))
            result = subprocess.run([sys.executable, os.path.join(notes.HERE, 'cli.py'), 'notes',
                                     '--for=git push', '--json'], cwd=root, env=env,
                                    capture_output=True, text=True, check=True)
        payload = json.loads(result.stdout)
        self.assertTrue(payload['ok'])
        self.assertIn('no-commit-without-order', [note['id'] for note in payload['result']])


if __name__ == '__main__':
    unittest.main()
