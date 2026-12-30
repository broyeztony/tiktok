"""srtokens minted by bff-go's own TokenBuilder, at the commit deployed for the Base (GitHub Deployments)."""
import functools
import json
import os
import subprocess
import sys
import tarfile
import time
import io

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)
BFF_GO = os.path.expanduser(os.environ.get('BFF_GO_DIR', '~/Documents/bff-go'))
SOURCE = os.path.join(os.path.expanduser(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')), 'integration-tests', 'fixtures', 'bff-go-minter', 'main.go')
CACHE = os.path.join(HERE, '.local', 'bff-go')
HOST, REPO = 'github.m6web.fr', 'Replay/bff-go'


def _gh(route):
    for attempt in range(3):
        result = subprocess.run(['gh', 'api', '--hostname', HOST, route], capture_output=True, text=True)
        if result.returncode == 0:
            return json.loads(result.stdout)
        time.sleep(2 ** attempt)
    raise RuntimeError(f'gh api {route}: {result.stderr.strip()}')


@functools.lru_cache(maxsize=None)
def deployed_commit(environment):
    """The commit of the last successful deployment of bff-go to this environment (e.g. rtlmutu-staging).
    When GitHub cannot be reached, the last one seen (with a warning): a run never silently changes minter."""
    known = os.path.join(CACHE, f'deployed-{environment}.txt')
    try:
        for deployment in _gh(f'repos/{REPO}/deployments?environment={environment}&per_page=20'):
            statuses = _gh(f'repos/{REPO}/deployments/{deployment["id"]}/statuses')
            if statuses and statuses[0]['state'] == 'success':
                os.makedirs(CACHE, mode=0o700, exist_ok=True)
                with open(known, 'w') as f:
                    f.write(deployment['sha'])
                return deployment['sha']
        raise RuntimeError(f'no successful bff-go deployment to {environment}')
    except RuntimeError as err:
        if not os.path.exists(known):
            raise
        print(f'warning: {err}; using the last deployed bff-go commit seen ({known})', file=sys.stderr)
        return open(known).read().strip()


@functools.lru_cache(maxsize=None)
def minter(commit):
    """The tiktok-mint binary built inside a pristine archive of that commit (built once, kept under .local/)."""
    directory = os.path.join(CACHE, commit)
    binary = os.path.join(directory, 'tiktok-mint')
    if os.path.exists(binary):
        return binary
    exists = ['git', '-C', BFF_GO, 'cat-file', '-e', f'{commit}^{{commit}}']
    if subprocess.run(exists, capture_output=True).returncode:      # deployed after the last fetch
        # by sha: a commit deployed from a PR branch is on no branch a plain fetch brings
        subprocess.run(['git', '-C', BFF_GO, 'fetch', '--quiet', 'origin', commit], check=True, stdin=subprocess.DEVNULL)
        subprocess.run(exists, check=True)
    archive = subprocess.run(['git', '-C', BFF_GO, 'archive', commit], check=True, capture_output=True).stdout
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # the real path: go resolves its cwd, so an overlay key through any symlink (.local, .local/bff-go) would not match
    directory = os.path.realpath(directory)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(directory)
    overlay = os.path.join(directory, 'overlay.json')
    with open(overlay, 'w') as f:
        json.dump({'Replace': {os.path.join(directory, 'cmd', 'tiktok-mint', 'main.go'): os.path.abspath(SOURCE)}}, f)
    subprocess.run(['go', 'build', '-overlay', overlay, '-o', binary, './cmd/tiktok-mint'], cwd=directory,
                   check=True, capture_output=True)
    return binary


def mint(commit, url, claims, key_b64, ttl=28800, now_offset=0):
    """One srtoken for url, the front JWT carrying claims, signed with the customer secret key_b64."""
    result = subprocess.run([minter(commit), '-url', url, '-claims', json.dumps(claims), '-ttl', str(ttl),
                             '-now-offset', str(now_offset)], capture_output=True, text=True,
                            env=dict(os.environ, TIKTOK_MINT_KEY=key_b64))
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()
