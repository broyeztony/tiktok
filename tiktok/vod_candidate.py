#!/usr/bin/env python3
"""vod-candidate.py — the VoD edges a cdn-video checkout would deploy, built on a delivery bundle.

The VoD counterpart of `--vcl-snippet` / `--cf-function`: instead of one snippet at a time, it
replays the whole VoD edge change of cdn-video (the live snippets on the VoD Fastly service, the
edge function and the live policies on the VoD CloudFront catch-all) on the bundle's deployed VCL
and CloudFront snapshot, so the VoD cases run against a cdn-video branch before it is deployed.

Writes into OUT_DIR:
  vod-candidate.vcl          the bundle's VCL with the checkout's VoD main VCL (cache_option.vcl) and
                             the VoD snippets, validation on (token_config set to enabled=true: a
                             deployed bundle declares it "false"), signed with SID_KEY_REF
  vod-candidate-overlay.json the cf-simulate overlay of the edge: the manifest behaviors (no cache)
                             and *<customer>/* with the cdn-video cache and origin request policies,
                             and the local edge function
  vod-candidate-middle-overlay.json
                             the cf-simulate overlay of the middle: the manifest behaviors (no cache,
                             AllViewer) and the checkout's vod-manifest-rewriter in place of the
                             deployed one
A checkout without the manifest behaviors (before cdn-video #318) keeps the deployed ones.

--validation-off keeps validation as deployed (off) and needs no key: what the Tracer replays, a
SID then passes as ?jwt= without being checked, as on a VoD edge today.

Usage: vod-candidate.py [--validation-off] CDN_VIDEO_DIR BUNDLE_DIR OUT_DIR CUSTOMER SID_KEY_REF SECRET_STORE
"""
import json
import os
import re
import subprocess
import sys

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = str(PROJECT_ROOT)

# Name, vcl_ subroutine, priority, file under 60_fastly/vcl: as fastly-vod.tf places them
SNIPPETS = [
    ('ban-recv', 'recv', 4, 'ban_recv.vcl'),
    ('recv-geoblock', 'recv', 5, 'live/recv_geoblock.vcl'),
    ('jwt-recv', 'recv', 6, 'jwt_recv.vcl'),
    ('recv-init', 'recv', 10, 'vod/recv_init.vcl'),
    ('restore-backend-url', 'miss', 100, 'live/restore_backend_url.vcl'),
    ('restore-backend-url-pass', 'pass', 100, 'live/restore_backend_url.vcl'),
    ('error-caching', 'fetch', 100, 'live/error_caching.vcl'),
    ('cors-error', 'error', 80, 'live/cors_error.vcl'),
    ('jwt-error', 'error', 90, 'jwt_error.vcl'),
    ('geo-error', 'error', 110, 'live/geo_error.vcl'),
]

# The cdn-video policies of the VoD edge catch-all (60_cloudfront cache-policies.tf
# video_default_cache_policy, request-policies.tf forward_sid_token)
CACHE_POLICY = {'CachePolicyConfig': {
    'Name': 'video_default-cache-policy', 'MinTTL': 0, 'DefaultTTL': 60, 'MaxTTL': 31536000,
    'ParametersInCacheKeyAndForwardedToOrigin': {
        'CookiesConfig': {'CookieBehavior': 'none'}, 'HeadersConfig': {'HeaderBehavior': 'none'},
        'QueryStringsConfig': {'QueryStringBehavior': 'none'},
        'EnableAcceptEncodingGzip': False, 'EnableAcceptEncodingBrotli': False}}}
ORIGIN_REQUEST_POLICY = {'OriginRequestPolicyConfig': {
    'Name': 'forward-sid-token', 'CookiesConfig': {'CookieBehavior': 'none'},
    'HeadersConfig': {'HeaderBehavior': 'whitelist', 'Headers': {
        'Quantity': 2, 'Items': ['CloudFront-Viewer-Country', 'CloudFront-Viewer-ASN']}},
    'QueryStringsConfig': {'QueryStringBehavior': 'whitelist', 'QueryStrings': {
        'Quantity': 1, 'Items': ['token']}}}}
# The manifests the middle's lambda writes the viewer's SID into: never cached (cdn-video
# 60_cloudfront video-distribution and edge-distribution 4a). AWS managed CachingDisabled and AllViewer
MANIFEST_PATTERNS = ('*.mpd', '*/static/*.m3u8')
CACHING_DISABLED = {'CachePolicyConfig': {
    'Name': 'Managed-CachingDisabled', 'MinTTL': 0, 'DefaultTTL': 0, 'MaxTTL': 0,
    'ParametersInCacheKeyAndForwardedToOrigin': {
        'CookiesConfig': {'CookieBehavior': 'none'}, 'HeadersConfig': {'HeaderBehavior': 'none'},
        'QueryStringsConfig': {'QueryStringBehavior': 'none'},
        'EnableAcceptEncodingGzip': False, 'EnableAcceptEncodingBrotli': False}}}
ALL_VIEWER = {'OriginRequestPolicyConfig': {
    'Name': 'Managed-AllViewer', 'CookiesConfig': {'CookieBehavior': 'all'},
    'HeadersConfig': {'HeaderBehavior': 'allViewer'}, 'QueryStringsConfig': {'QueryStringBehavior': 'all'}}}
FUNCTION = 'vod-candidate-edge-function'
LAMBDA_DIST = 'packages/lambda-vod-manifest-rewriter/dist'


def manifest_behaviors(cdn):
    """Whether the checkout has the uncached manifest behaviors (cdn-video #318): a checkout before
    it (the PR base, to compare) keeps the deployed ones."""
    with open(os.path.join(cdn, '.cloud/terraform/modules/edge-distribution/main.tf')) as f:
        return '*/static/*.m3u8' in f.read()


def main_vcl(main, deployed):
    """The checkout's custom main VCL in place of the deployed one: each `#FASTLY <sub>` macro
    takes the deployed `#--FASTLY <SUB> BEGIN … END` block (Fastly's code and the snippets), the
    rest of each subroutine is the checkout's. Everything before the first subroutine (tables,
    backends) stays the deployed one."""
    blocks = {m.group(1).lower(): m.group(0) for m in
              re.finditer(r'#--FASTLY (\w+) BEGIN\n.*?#--FASTLY \1 END\n', deployed, re.S)}
    def expand(m):
        if m.group(1) not in blocks:
            sys.exit(f'the deployed VCL has no #--FASTLY {m.group(1).upper()} block')
        return blocks[m.group(1)]
    prelude = deployed[:re.search(r'^sub vcl_', deployed, re.M).start()]
    return prelude + re.sub(r'^#FASTLY (\w+)\n', expand, main, flags=re.M)


def vcl(cdn, bundle, out, customer, key_ref, key_b64):
    base = os.path.join(cdn, '.cloud/terraform/60_fastly/vcl')
    with open(os.path.join(bundle, 'edge.vcl')) as f, open(os.path.join(base, 'vod/cache_option.vcl')) as m:
        merged = main_vcl(m.read(), f.read())
    with open(out + '.base', 'w') as f:
        f.write(merged)
    args = [sys.executable, os.path.join(HERE, 'vcl-candidate.py'), out + '.base', out]
    for name, kind, prio, rel in SNIPPETS:
        args += ['--snippet', f'{name}:{kind}:{prio}={os.path.join(base, rel)}']
    # Validation off (key_b64 None): the tables jwt-recv reads must still exist, with no usable key
    args += ['--var', f'jwt_key_names={key_ref}', '--var', f'protected_path=/{customer}/',
             '--table', f'jwt_keys.{key_ref}={key_b64 or ""}',
             '--table', f'token_config.enabled={"true" if key_b64 else "false"}']
    done = subprocess.run(args, capture_output=True, text=True)
    os.remove(out + '.base')
    if done.returncode != 0:
        sys.exit(f'vcl-candidate.py: {(done.stderr or done.stdout).strip()}')
    os.chmod(out, 0o600)   # holds the SID key


def overlay(cdn, bundle, customer):
    function = os.path.join(cdn, 'packages/edge-function/dist/edge-function.min.js')
    if not os.path.isfile(function):
        sys.exit(f'no {function}: build it first (cd {cdn} && pnpm build:edge-function)')
    with open(os.path.join(bundle, 'cloudfront-edge/distribution.json')) as f:
        config = json.load(f)
    config = config.get('DistributionConfig', config)
    items = (config.get('CacheBehaviors') or {}).get('Items') or []
    patterns = (f'/{customer}/*', f'*/{customer}/*', f'*{customer}/*')
    current = next((b for b in items if b['PathPattern'] in patterns), None)
    if current is None:
        sys.exit(f'the bundle has no /{customer}/* behavior: is it a VoD edge?')
    association = {'Quantity': 1, 'Items': [{'EventType': 'viewer-request', 'FunctionARN': FUNCTION}]}
    behavior = {k: v for k, v in current.items()
                if k not in ('ForwardedValues', 'MinTTL', 'DefaultTTL', 'MaxTTL')}
    # As cdn-video's edge-distribution: CloudFront matches without the leading "/", so *rtlde/*
    # takes both /rtlde/... and /<SID>/rtlde/...
    behavior.update(PathPattern=f'*{customer}/*', Position=0, CachePolicyId='vod-candidate-cache',
                    OriginRequestPolicyId='vod-candidate-forward-sid-token',
                    FunctionAssociations=association)
    # Ahead of the catch-all: the manifests, same origin and function, no cache
    manifests = [dict(behavior, PathPattern=f'*{customer}/{pattern}', Position=i,
                      CachePolicyId='vod-candidate-caching-disabled')
                 for i, pattern in enumerate(MANIFEST_PATTERNS)] if manifest_behaviors(cdn) else []
    # The default behavior (the nothing bucket) keeps no function, as deployed
    return {'behaviors': [behavior] + manifests,
            'policies': {'vod-candidate-cache': CACHE_POLICY,
                         'vod-candidate-caching-disabled': CACHING_DISABLED,
                         'vod-candidate-forward-sid-token': ORIGIN_REQUEST_POLICY},
            'functions': {FUNCTION: function}, 'kvs': {FUNCTION: {}}}


def middle_overlay(cdn, bundle):
    dist = os.path.join(cdn, LAMBDA_DIST)
    if not os.path.isfile(os.path.join(dist, 'index.js')):
        sys.exit(f'no {dist}/index.js: build it first (cd {cdn} && pnpm --filter lambda-vod-manifest-rewriter build)')
    with open(os.path.join(bundle, 'cloudfront-middle/distribution.json')) as f:
        config = json.load(f)
    config = config.get('DistributionConfig', config)
    items = (config.get('CacheBehaviors') or {}).get('Items') or []
    current = next((b for b in items if b['PathPattern'] == '*.mpd'), None)
    lambdas = ((current or {}).get('LambdaFunctionAssociations') or {}).get('Items') or []
    if not lambdas:
        sys.exit('the bundle middle has no *.mpd behavior with a Lambda@Edge: is it a VoD middle?')
    arn = lambdas[0]['LambdaFunctionARN']
    behaviors = [dict(current, PathPattern=pattern, Position=i, CachePolicyId='vod-candidate-caching-disabled',
                      OriginRequestPolicyId='vod-candidate-all-viewer')
                 for i, pattern in enumerate(MANIFEST_PATTERNS)] if manifest_behaviors(cdn) else []
    # The deployed ARN, the checkout's code: the associations stay as they are
    return {'behaviors': behaviors,
            'policies': {'vod-candidate-caching-disabled': CACHING_DISABLED,
                         'vod-candidate-all-viewer': ALL_VIEWER},
            'lambdas': {arn: {'dir': dist, 'handler': 'index.handler', 'event_type': 'origin-request',
                              'version': 'checkout'}}}


def main(argv):
    validation_off = '--validation-off' in argv
    argv = [a for a in argv if a != '--validation-off']
    if len(argv) != 6:
        print(__doc__.strip()); return 2
    cdn, bundle, out, customer, key_ref, store = argv
    if not os.path.isfile(os.path.join(cdn, '.cloud/terraform/60_fastly/vcl/vod/recv_init.vcl')):
        sys.exit(f'{cdn}: no 60_fastly/vcl/vod/recv_init.vcl, not a cdn-video checkout with the VoD edge changes')
    key_b64 = None
    if not validation_off:
        with open(store) as f:
            key_b64 = json.load(f)[key_ref]
    os.makedirs(out, exist_ok=True)
    vcl(cdn, bundle, os.path.join(out, 'vod-candidate.vcl'), customer, key_ref, key_b64)
    with open(os.path.join(out, 'vod-candidate-overlay.json'), 'w') as f:
        json.dump(overlay(cdn, bundle, customer), f, indent=2)
    with open(os.path.join(out, 'vod-candidate-middle-overlay.json'), 'w') as f:
        json.dump(middle_overlay(cdn, bundle), f, indent=2)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
