"""Stream Router at another revision (an open PR, or the one deployed), built once from a pristine `git archive`
under .local/."""
import functools
import hashlib
import io
import os
import subprocess
import tarfile

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
SR_ROOT = os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router'))
CACHE = os.path.join(HERE, '.local', 'sr')


@functools.lru_cache(maxsize=None)
def stream_router(commit):
    """{'wasm': the Compute binary, 'proxy_tf': the proxylegacy Terraform} of that stream-router commit."""
    directory = os.path.join(CACHE, commit)
    wasm = os.path.join(directory, 'src', 'bin', 'main.wasm')
    out = {'wasm': wasm, 'proxy_tf': os.path.join(directory, '.cloud', 'terraform', '35_legacy_vcl_proxy', 'main.tf')}
    if os.path.exists(wasm):
        return out
    archive = subprocess.run(['git', '-C', SR_ROOT, 'archive', commit], check=True, capture_output=True).stdout
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(directory)
    build = subprocess.run(['fastly', 'compute', 'build'], cwd=os.path.join(directory, 'src'), capture_output=True, text=True)
    if build.returncode or not os.path.exists(wasm):
        raise RuntimeError(f'stream-router {commit[:9]}: build failed\n{build.stdout[-800:]}{build.stderr[-800:]}')
    return out


def merged(pr, head):
    """The tree of PR head merged into origin/main, both fetched first (git merge-tree: no commit, no ref moved)."""
    _git('fetch', '-q', 'origin', 'main', f'pull/{pr}/head')
    tree = subprocess.run(['git', '-C', SR_ROOT, 'merge-tree', '--write-tree', 'origin/main', head],
                          capture_output=True, text=True)
    if tree.returncode:
        raise RuntimeError(f'stream-router #{pr} does not merge into origin/main:\n{tree.stdout[-800:]}')
    return tree.stdout.split()[0]


def _git(*args):
    return subprocess.run(['git', '-C', SR_ROOT, *args], check=True, capture_output=True, text=True).stdout


@functools.lru_cache(maxsize=None)
def _blob_sha256(blob):
    content = subprocess.run(['git', '-C', SR_ROOT, 'cat-file', 'blob', blob], check=True, capture_output=True).stdout
    return hashlib.sha256(content).hexdigest()


def src_hash(commit):
    """30_compute's src_hash of commit: sha256 of the sorted src/**/*.go and src/go.{mod,sum} file sha256s."""
    files = []
    for line in _git('ls-tree', '-r', commit, 'src/').splitlines():
        meta, path = line.split('\t', 1)
        rel = path[len('src/'):]
        if rel.endswith('.go') or rel in ('go.mod', 'go.sum'):
            files.append((rel, meta.split()[2]))
    return hashlib.sha256(''.join(_blob_sha256(blob) for _, blob in sorted(files)).encode()).hexdigest()


@functools.lru_cache(maxsize=None)
def commit_for(wanted, limit=300):
    """The newest local commit (any ref) whose src/ gives src_hash wanted, or None (not fetched, or a dirty tree)."""
    return next((c for c in _git('rev-list', '--all', '-n', str(limit), '--', 'src').split() if src_hash(c) == wanted),
                None)
