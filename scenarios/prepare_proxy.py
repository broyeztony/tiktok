"""Build pinned base/PR WASM and extract the actual Terraform proxy recv snippets.

Run from any directory; writes only a new ignored .local/proxy-review directory.
No deployment, secret decryption, or changes to the working checkout.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')).expanduser()   # the stream-router checkout
FIXTURES = ROOT / 'integration-tests/fixtures'
TOKEN = 'tiktok-local-proxy-token'


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args], text=True).strip()


def recv_snippets(text):
    pieces = []
    for name in ('x-forwarded-proto', 'sr-client-ip', 'pass-all'):
        match = re.search(r'name\s*=\s*"' + name + r'"[\s\S]*?content\s*=\s*(<<-VCL\n([\s\S]*?)\n\s*VCL|("(?:\\.|[^"\\])*"))', text)
        if match:
            pieces.append(match[2] if match[2] is not None else json.loads(match[3]))
    if not pieces or 'return(pass)' not in pieces[-1]:
        raise ValueError('Could not extract proxy recv snippets from Terraform')
    result = '\n'.join(pieces).replace('${local.proxy_token}', TOKEN)
    if '${' in result:
        raise ValueError('Unresolved Terraform interpolation')
    return result + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', default='origin/feat/proxy-viewer-ip')
    parser.add_argument('--base')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1] / '.local/proxy-review')
    args = parser.parse_args()
    candidate = git('rev-parse', args.candidate + '^{commit}')
    base = git('rev-parse', args.base + '^{commit}') if args.base else git('merge-base', candidate, 'origin/main')
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    revisions = {'base': base, 'candidate': candidate}
    (output / 'revisions.json').write_text(json.dumps(revisions, indent=2))
    for label, ref in revisions.items():
        source = output / label
        source.mkdir()
        archive = subprocess.Popen(['git', '-C', str(ROOT), 'archive', ref, 'src'], stdout=subprocess.PIPE)
        subprocess.run(['tar', '-x', '-C', str(source)], stdin=archive.stdout, check=True)
        archive.stdout.close()
        if archive.wait():
            raise RuntimeError('git archive failed')
        print(f'Building {label}: {ref}', flush=True)
        subprocess.run(['tinygo', 'build', '-tags=fsthttp_guest_cache,fastlyinternalsetparseuri',
                        '-target=wasip1', '-opt=2', '-gc=leaking', '-o', str(output / f'{label}.wasm'), './'],
                       cwd=source / 'src', check=True)
        text = git('show', f'{ref}:.cloud/terraform/35_legacy_vcl_proxy/main.tf')
        (output / f'{label}-recv.vcl').write_text(recv_snippets(text))
    secrets = json.loads((FIXTURES / 'secret_store.json').read_text())
    secrets['proxy_token'] = TOKEN
    for label, values in [('secrets', secrets), ('missing-secret', {k: v for k, v in secrets.items() if k != 'proxy_token'})]:
        file = output / f'{label}.json'
        file.write_text(json.dumps(values))
        file.chmod(0o600)
    subprocess.run([sys.executable, str(FIXTURES / 'build_config_store.py')],
                   env=dict(os.environ, CONFIG_STORE_OUTPUT=str(output / 'config.json')), check=True)
    print(f'Ready: {output}')


if __name__ == '__main__':
    main()
