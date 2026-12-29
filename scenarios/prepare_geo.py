"""Materialize the pinned PR #310 walkthrough inputs; never fetch or deploy anything."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent.parent
BASE = '87950595b689ccb24cba15194f9e14cf7e9ce2b6'
FIX = '80ed2a14fd082557de2bd6fb6a80e817ba5d8cf4'
HELPER = 'da0bf2448f304ea2e0ad55e22843e216be75e3e3'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cdn-video', type=Path, default=HERE.parent / 'cdn-video')
    parser.add_argument('--vcl', type=Path, default=HERE / '.local/m6web-generated.vcl')
    parser.add_argument('--output', type=Path, default=HERE / '.local/geo-review')
    args = parser.parse_args()
    if not args.vcl.is_file():
        parser.error('M6 deployed VCL missing; prepare the walkthrough fixtures first')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    manifest = {'cdn_video_base': BASE, 'cdn_video_candidate': FIX, 'vcl_helper': HELPER,
                'deployed_vcl_sha256': hashlib.sha256(args.vcl.read_bytes()).hexdigest()}
    exports = [('base.js', args.cdn_video, BASE, 'packages/edge-function/edge-function.js'),
               ('fixed.js', args.cdn_video, FIX, 'packages/edge-function/edge-function.js'),
               ('vcl-candidate.py', Path(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')).expanduser(), HELPER, 'integration-tests/tiktok/vcl-candidate.py')]
    for source in ('live/recv_geoblock.vcl', 'jwt_recv.vcl', 'live/geo_error.vcl'):
        exports.append((Path(source).name, args.cdn_video, FIX, '.cloud/terraform/60_fastly/vcl/' + source))
    for name, repo, ref, path in exports:
        content = subprocess.check_output(['git', '-C', str(repo), 'show', f'{ref}:{path}'])
        (args.output / name).write_bytes(content)
    subprocess.run([sys.executable, str(args.output / 'vcl-candidate.py'), str(args.vcl),
                    str(args.output / 'fixed.vcl'),
                    '--snippet', f'recv-geoblock:recv:5={args.output / "recv_geoblock.vcl"}',
                    '--snippet', f'jwt-recv:recv:6={args.output / "jwt_recv.vcl"}',
                    '--snippet', f'geo-error:error:110={args.output / "geo_error.vcl"}'], check=True)
    (args.output / 'revisions.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(f'Prepared pinned base/candidate in {args.output}')


if __name__ == '__main__':
    main()
