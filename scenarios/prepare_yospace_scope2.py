"""Build the inputs of yospace-scope2.yaml: Stream Router before and after the change (stream-router #123), and the
protected edges a cdn-video branch would deploy (VCL and edge function). Reads local git only; fetches and deploys
nothing. The output holds a prod VCL with its keys: it stays under .local/."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from tiktok.matrix import revisions  # noqa: E402


def sha(repo, ref):
    return subprocess.check_output(['git', '-C', str(repo), 'rev-parse', ref], text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cdn-video', type=Path, default=HERE.parent / 'cdn-video')
    parser.add_argument('--cdn-video-ref', default='feat/edge-sid-scope2')
    parser.add_argument('--sr-before', default='origin/main')
    parser.add_argument('--sr-after', default='fix/sid-scope-yospace-upstream')
    parser.add_argument('--profile', default='rtlnl-prod-live-protected+canary')
    parser.add_argument('--output', type=Path, default=HERE / '.local/yospace-scope2')
    args = parser.parse_args()
    vcl = HERE / '.local/canary' / args.profile / 'edge.vcl'
    if not vcl.is_file():
        parser.error(f'{vcl} is missing: the canary bundle of the profile (matrix pools=protected) prepares it')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest = {'profile': args.profile, 'cdn_video': sha(args.cdn_video, args.cdn_video_ref)}
    for side, ref in (('before', args.sr_before), ('after', args.sr_after)):
        commit = manifest[f'stream_router_{side}'] = sha(revisions.SR_ROOT, ref)
        link = args.output / f'{side}.wasm'
        link.unlink(missing_ok=True)
        link.symlink_to(revisions.stream_router(commit)['wasm'])
    # the review suggestion on #123, yo.up as is: the attack of yospace-scope2-attack.yaml
    nocheck = Path(revisions.CACHE) / f'{manifest["stream_router_after"]}-nocheck'
    if not (nocheck / 'src/bin/main.wasm').exists():
        nocheck.mkdir(mode=0o700, parents=True, exist_ok=True)
        archive = subprocess.check_output(['git', '-C', revisions.SR_ROOT, 'archive', manifest['stream_router_after']])
        subprocess.run(['tar', '-x', '-C', str(nocheck)], input=archive, check=True)
        sid = nocheck / 'src/streamrouter/sid.go'
        code = sid.read_text()
        if ' && sameChannel(u.Path, up.Path)' not in code:
            parser.error(f'{sid}: no sameChannel call to remove')
        sid.write_text(code.replace(' && sameChannel(u.Path, up.Path)', ''))
        subprocess.run(['fastly', 'compute', 'build'], cwd=nocheck / 'src', check=True, capture_output=True)
    (args.output / 'nocheck.wasm').unlink(missing_ok=True)
    (args.output / 'nocheck.wasm').symlink_to(nocheck / 'src/bin/main.wasm')
    for name, path in (('jwt_recv.vcl', '.cloud/terraform/60_fastly/vcl/jwt_recv.vcl'),
                       ('edge-function.js', 'packages/edge-function/edge-function-protected.js')):
        content = subprocess.check_output(['git', '-C', str(args.cdn_video), 'show', f'{manifest["cdn_video"]}:{path}'])
        (args.output / name).write_bytes(content)
    subprocess.run([sys.executable, str(HERE / 'vcl-candidate.py'), str(vcl), str(args.output / 'candidate.vcl'),
                    '--snippet', f'jwt-recv={args.output / "jwt_recv.vcl"}'], check=True, stdout=subprocess.DEVNULL)
    for path in args.output.iterdir():
        if not path.is_symlink():
            os.chmod(path, 0o600)
    (args.output / 'revisions.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
