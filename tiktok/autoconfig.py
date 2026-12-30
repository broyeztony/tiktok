"""Fetch immutable delivery bundles and atomically select a validated generation."""
import argparse
import base64
import datetime
import fcntl
import hashlib
import json
import os
import re
import shlex
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import uuid

from tiktok import guardrails
from tiktok.ui.delivery import load_profile, signing_plan

from tiktok.paths import ROOT as PROJECT_ROOT

HERE = PROJECT_ROOT
ROOT = Path(os.environ.get('STREAM_ROUTER', '~/Documents/stream-router')).expanduser()   # the stream-router checkout
LOCAL = HERE / '.local'
CATALOG = HERE / 'delivery-catalog.json'


class AwsAuthenticationRequired(RuntimeError):
    """Credentials must be supplied by the user, never collected by this CLI."""


def read_json(path):
    with open(path) as f:
        return json.load(f)


def write_private(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, 'w') as f:
        json.dump(value, f, indent=2)
        f.write('\n')
    path.chmod(0o600)


def run(command, cwd=None, timeout=180, env=None):
    guardrails.check(command)                     # read-only: refuses any write to Fastly, AWS or Terraform
    env = dict(os.environ, AWS_PAGER='', AWS_CLI_AUTO_PROMPT='off', AWS_MAX_ATTEMPTS='1', **(env or {}))
    try:
        result = subprocess.run(command, cwd=cwd, env=env, text=True,
                                capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'{command[0]} timed out; check authentication in your terminal') from None
    if result.returncode:
        # Captured output can contain keys or signed download URLs. Never echo it.
        is_aws = (Path(command[0]).name == 'aws' or
                  any(Path(arg).name == 'fetch_cloudfront.py' for arg in command[1:]))
        diagnostics = (result.stderr or '') + (result.stdout or '')
        auth_markers = ('unable to locate credentials', 'expiredtoken', 'invalidclienttokenid',
                        'unrecognizedclientexception', 'invalididentitytoken',
                        'security token included in the request is invalid',
                        'authentication failed', 'sso session associated with this profile has expired',
                        'error loading sso token', 'token has expired and refresh failed',
                        'could not be found')
        if is_aws and any(marker in diagnostics.lower() for marker in auth_markers):
            raise AwsAuthenticationRequired('AWS credentials are missing, expired or rejected')
        detail = re.search(r'An error occurred \(([A-Za-z0-9]+)\) when calling the ([A-Za-z0-9]+) operation',
                           result.stderr or '')
        if detail:
            raise RuntimeError(f'AWS {detail[2]} failed ({detail[1]}); '
                               'check this profile’s credentials and read permissions')
        raise RuntimeError(f'{command[0]} failed (exit {result.returncode}); '
                           'check its authentication/permissions in your terminal')
    return result.stdout


def dependencies():
    missing = [name for name in ('aws', 'fastly', 'falco', 'node', 'go', 'tinygo', 'nc')
               if not shutil.which(name)]
    if missing:
        raise ValueError('Install required tools first: ' + ', '.join(missing))


def ensure_runtime():
    wasm = ROOT / 'src/bin/main.wasm'
    # Same fingerprint format as run.sh and the Tracer's freshness check.
    files = sorted(p for p in (ROOT / 'src').rglob('*') if p.is_file() and
                   (p.suffix == '.go' or p.name in ('go.mod', 'go.sum') or
                    (p.name.startswith('fastly') and p.suffix == '.toml')))
    lines = ''.join(f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p}\n' for p in files)
    fingerprint = hashlib.sha256(lines.encode()).hexdigest()
    stamp = Path(str(wasm) + '.sources')
    if not wasm.exists() or not stamp.exists() or stamp.read_text().strip() != fingerprint:
        print('Building local Stream Router (no deployment)…', flush=True)
        run(['fastly', 'compute', 'build'], cwd=ROOT / 'src', timeout=300)
        stamp.write_text(fingerprint + '\n')


def fastly_env_of(entry):
    """The env of the Fastly CLI for entry: a prod profile names the variable holding its account's token."""
    if not entry.get('fastly_token_env'):
        return None                               # the CLI's default profile is staging
    if not os.environ.get(entry['fastly_token_env']):
        raise ValueError(f'{entry["fastly_token_env"]} is not set: export the Fastly token of this account')
    return {'FASTLY_API_TOKEN': os.environ[entry['fastly_token_env']]}


def stream_router_store(entry, fastly_env=None):
    """{item key: value} of the Stream Router config store (its weights, tokensConfig, routing)."""
    rows = json.loads(run(['fastly', 'config-store-entry', 'list',
                           '--store-id=' + entry['stream_router_store'], '--json'], env=fastly_env))
    return {r.get('ItemKey', r.get('item_key')): r.get('ItemValue', r.get('item_value')) for r in rows}


def active_version(service, fastly_env=None):
    info = json.loads(run(['fastly', 'service', 'describe', '--service-id=' + service, '--json'], env=fastly_env))
    version = info.get('ActiveVersion') or info.get('active_version')
    if isinstance(version, dict):
        version = version.get('Number', version.get('number'))
    if not isinstance(version, int) or version < 1:
        raise ValueError('Fastly service has no active version')
    return version


def edge_keys(directory, vcl, refs, limits):
    """{ref: base64} of the signing keys the edges hold: CloudFront KVS ({"key": base64}), then Fastly's jwt_keys
    table (bare base64); a key that differs between the two is a limit (appended)."""
    found = {}
    for path in (Path(directory) / 'cloudfront-edge' / 'kvs').glob('*.json'):
        for ref, value in read_json(path).items():
            if ref in refs:
                try:
                    value = json.loads(value)['key']
                except (KeyError, ValueError, TypeError):
                    raise ValueError(f'CloudFront KVS value of {ref} is not a {{"key": …}} envelope') from None
                if found.setdefault(ref, value) != value:
                    raise ValueError(f'Ambiguous signing key across KVS stores: {ref}')
    table = re.search(r'table jwt_keys \{(.*?)\}', vcl, re.S)
    for ref, value in re.findall(r'"([^"]+)"\s*:\s*"([^"]*)"', table[1] if table else ''):
        if ref in refs and found.setdefault(ref, value) != value:
            limits.append(f'key {ref} differs between Fastly and CloudFront: the Stream Router signs with '
                          'the CloudFront one')
    return found


def fetch_bundle(entry, directory):
    identity = json.loads(run(['aws', 'sts', 'get-caller-identity',
                               '--profile', entry['aws_profile'], '--output', 'json']))
    if identity['Account'] != entry['account']:
        raise ValueError('AWS account does not match the catalog; nothing selected')
    fastly_env = fastly_env_of(entry)
    version = active_version(entry['fastly_service'], fastly_env)
    vcl = json.loads(run(['fastly', 'service', 'vcl', 'describe',
                          '--service-id=' + entry['fastly_service'],
                          '--version=' + str(version), '--json'], env=fastly_env))['Content']
    if 'sub vcl_recv' not in vcl:
        raise ValueError('Fastly returned no usable VCL')
    (directory / 'edge.vcl').write_text(vcl)
    if entry.get('proxylegacy_service'):
        (directory / 'proxy-recv.vcl').write_text(proxy_recv(entry['proxylegacy_service'], fastly_env))
    store = stream_router_store(entry, fastly_env)
    write_private(directory / 'sr.json', store)
    legacy = bool(entry.get('legacy_hosts') and entry.get('legacy_fastly_service') and entry.get('legacy_cloudfront_edge'))
    if legacy:                                    # the edges Stream Router's legacyHosts redirect to
        legacy_version = active_version(entry['legacy_fastly_service'], fastly_env)
        legacy_vcl = json.loads(run(['fastly', 'service', 'vcl', 'describe',
                                     '--service-id=' + entry['legacy_fastly_service'],
                                     '--version=' + str(legacy_version), '--json'], env=fastly_env))['Content']
        if 'sub vcl_recv' not in legacy_vcl:
            raise ValueError('Fastly returned no usable VCL for the legacy edge')
        (directory / 'legacy-edge.vcl').write_text(legacy_vcl)
    for hop in ('edge', 'middle') + (('legacy_edge',) if legacy else ()):
        distribution = entry['legacy_cloudfront_edge'] if hop == 'legacy_edge' else entry['cloudfront_' + hop]
        print(f'Fetching CloudFront {hop.replace("_", " ")} {distribution}…', flush=True)
        run([sys.executable, str(ROOT / 'integration-tests/fixtures/fetch_cloudfront.py'),
             '--profile', entry['aws_profile'], '--distribution-id', distribution,
             '--out', str(directory / ('cloudfront-' + hop.replace('_', '-')))], timeout=300)
    profile = {key: entry[key] for key in ('name', 'account', 'service', 'request_hosts', 'hosts', 'presets')}
    if entry.get('tier'):
        profile['tier'] = entry['tier']
    profile.update(sr_config='sr.json', vcl='edge.vcl', edge_snapshot='cloudfront-edge',
                   middle_snapshot='cloudfront-middle')
    if legacy:
        profile.update(legacy_vcl='legacy-edge.vcl', legacy_edge_snapshot='cloudfront-legacy-edge',
                       legacy_hosts=entry['legacy_hosts'])
    if entry.get('proxylegacy_service'):
        profile['proxy_recv'] = 'proxy-recv.vcl'
    refs, front, limits = signing_plan(json.loads(store.get('cfg:' + entry['service'], '{}')),
                                       json.loads(store.get('cfg:cdnHosts', '{}')))
    found = edge_keys(directory, vcl, refs, limits)
    secrets, generated = dict(found), sorted(refs - set(found))
    for ref in generated:
        # No edge holds it: what the Stream Router signs with it, no edge accepts, as deployed.
        # 64 bytes: HS512 signers refuse shorter keys (lcobucci: 512 bits); no NUL: Fastly's digest.base64_decode
        # stops at the first one (keygen.ts)
        key = os.urandom(64)
        while b'\0' in key:
            key = os.urandom(64)
        secrets[ref] = base64.b64encode(key).decode()
    if front:
        secrets['frontauth'] = secrets[front]
    if entry.get('proxylegacy_service'):
        # Compute's `proxy_token` secret cannot be read back from Fastly: the deployed proxy sends the same value
        token = re.search(r'X-SR-Proxy-Token = "([^"]+)"', (directory / 'proxy-recv.vcl').read_text())
        if token:
            secrets['proxy_token'] = token[1]
    write_private(directory / 'secrets.json', secrets)
    try:
        profile['stream_router_build'], limit = stream_router_build(entry)
    except (RuntimeError, OSError, KeyError, IndexError, ValueError) as error:    # state or Fastly API unreadable
        profile['stream_router_build'] = None
        limit = f'the deployed Stream Router is not identified ({type(error).__name__}): the Tracer runs its own build'
    if limit:
        limits.append(limit)
    profile.update(secret_store='secrets.json', token_mode='bff-kvs' if front else 'none',
                   generated_keys=generated, limits=limits)
    write_private(directory / 'profile.json', profile)
    versions = {'fastly_version': version, 'stream_router_store': entry['stream_router_store'],
                'cloudfront_edge': entry['cloudfront_edge'], 'cloudfront_middle': entry['cloudfront_middle']}
    if legacy:
        versions.update(legacy_fastly_version=legacy_version, cloudfront_legacy_edge=entry['legacy_cloudfront_edge'])
    return versions


SR_STATES = ('6cloud-tfstates', '6cloud-services')   # stream-router Terraform states (teams.tf backend): bucket, AWS profile
SR_STATE_KEY = 'fastly-{tenant}-{env}/github.m6web.fr/Blackburst/stream-router/.cloud/terraform/30_compute.tfstate'


def fastly_api(path, token):
    request = urllib.request.Request('https://api.fastly.com' + path, headers={'Fastly-Key': token})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def stream_router_build(entry):
    """(src_hash of 30_compute, None) for the Stream Router package Fastly runs for entry, else (None, why not).
    Trusted only when the state's package is the one active on Fastly: a deploy outside Terraform breaks the link."""
    env = entry['bff_environment'].rsplit('-', 1)[1]
    state = json.loads(run(['aws', 's3', 'cp', f's3://{SR_STATES[0]}/' +
                            SR_STATE_KEY.format(tenant=entry['tenant'], env=env), '-', '--profile', SR_STATES[1]]))
    resources = {(r['type'], i.get('index_key')): i['attributes'] for r in state['resources'] for i in r['instances']}
    instance = f'{entry["tenant"]}_{entry["service"]}'
    service = resources.get(('fastly_service_compute', instance))
    package = resources.get(('null_resource', None))
    if not service or not package:
        return None, f'Stream Router {instance} is not in the 30_compute state: the Tracer runs its own build'
    token = os.environ.get(entry.get('fastly_token_env') or 'FASTLY_API_KEY')
    if not token:
        return None, 'FASTLY_API_KEY is not set: the deployed Stream Router is not identified, the Tracer runs its own build'
    version = fastly_api(f'/service/{service["id"]}/details', token)['active_version']['number']
    active = fastly_api(f'/service/{service["id"]}/version/{version}/package', token)['metadata']['files_hash']
    if active != service['package'][0]['source_code_hash']:
        return None, (f'Stream Router {service["id"]} v{version} runs a package Terraform did not deploy: '
                      'the Tracer runs its own build')
    return package['triggers']['src_hash'], None


def proxy_recv(service, fastly_env=None):
    """The recv snippets of the deployed proxylegacy service (active version), by priority, without its backend
    routing (route-sr-legacy-*: the harness routes to the local Stream Router). They may hold the proxy token."""
    version = active_version(service, fastly_env)
    snippets = json.loads(run(['fastly', 'vcl', 'snippet', 'list', '--service-id=' + service,
                               '--version=' + str(version), '--json'], env=fastly_env))
    recv = sorted((s for s in snippets if s.get('Type') == 'recv' and not s['Name'].startswith('route-sr-legacy-')),
                  key=lambda s: (int(s.get('Priority') or 100), s['Name']))
    if not recv or 'return(pass)' not in recv[-1]['Content']:
        raise ValueError(f'proxylegacy service {service} has no recv snippets ending in return(pass)')
    return ''.join(f'# Snippet {s["Name"]} : {s.get("Priority")}\n{s["Content"]}\n# Snippet {s["Name"]} end\n' for s in recv)


def registry(local=LOCAL):
    path = Path(local) / 'delivery-selection.json'
    return read_json(path) if path.exists() else {'profiles': {}, 'selected': None}


def selected_profile(profile_id=None, local=LOCAL):
    state = registry(local)
    profile_id = profile_id or state['selected']
    if profile_id is None:
        return None
    path = state['profiles'].get(profile_id)
    if not path or not Path(path).is_file():
        raise ValueError(f'Profile {profile_id} is not configured; run tiktok autoconfig --profile {profile_id}')
    return path


def configure(profile_id, entry, refresh=False, local=LOCAL, select=True):
    local = Path(local)
    local.mkdir(parents=True, exist_ok=True, mode=0o700)
    local.chmod(0o700)
    # the material is the matrix's, not the bundle's: adding some does not refetch
    digest = hashlib.sha256(json.dumps({k: v for k, v in entry.items() if k not in ('material', 'material_follow_up')},
                                       sort_keys=True).encode()).hexdigest()
    with open(local / 'delivery-setup.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another delivery setup is running') from None
        state = registry(local)
        previous = state['profiles'].get(profile_id)
        reuse = False
        if previous and not refresh:
            try:
                load_profile(previous)
                base = Path(previous).parent
                manifest = read_json(base / 'manifest.json')
                reuse = (manifest.get('catalog_digest') == digest and bool(manifest.get('sha256'))
                         and all(hashlib.sha256((base / name).read_bytes()).hexdigest() == checksum
                                 for name, checksum in manifest['sha256'].items()))
            except (OSError, ValueError, KeyError):
                reuse = False
        if reuse:
            destination = Path(previous)
            print(f'Using validated cached bundle: {profile_id}', flush=True)
        else:
            generations = local / 'delivery-bundles'
            generations.mkdir(exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(prefix='.pending-', dir=generations) as pending:
                directory = Path(pending)
                print(f'Fetching {profile_id} (AWS/Fastly reads only)…', flush=True)
                versions = fetch_bundle(entry, directory)
                load_profile(directory / 'profile.json')
                checksums = {str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
                             for p in directory.rglob('*') if p.is_file()}
                write_private(directory / 'manifest.json', {
                    'profile_id': profile_id, 'catalog_digest': digest,
                    'fetched_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    'versions': versions, 'sha256': checksums})
                for p in directory.rglob('*'):
                    p.chmod(0o700 if p.is_dir() else 0o600)
                final = generations / uuid.uuid4().hex
                os.replace(directory, final)
                destination = final / 'profile.json'
        # Single atomic registry update. Old generations remain usable by running tracers.
        state['profiles'][profile_id] = str(destination)
        if select or not state.get('selected'):
            state['selected'] = profile_id
        save_registry(state, local)
    return str(destination)


def save_registry(state, local=LOCAL):
    fd, temporary = tempfile.mkstemp(prefix='.selection-', dir=local)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(state, f)
        os.replace(temporary, Path(local) / 'delivery-selection.json')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def register(profile_id, path, local=LOCAL):
    """Adds a derived bundle (matrix transplant) to the registry, without selecting it."""
    state = registry(local)
    state['profiles'][profile_id] = str(path)
    save_registry(state, local)


def configure_with_auth(profile_id, entry, refresh=False, select=True):
    """Retry once after an explicit human login, outside the setup lock."""
    for attempt in range(2):
        try:
            return configure(profile_id, entry, refresh, select=select)
        except AwsAuthenticationRequired as err:
            profile = entry['aws_profile']
            hint = (f'Authenticate AWS profile {profile} (account {entry["account"]}) '
                    'in another terminal using your usual login tool, then retry.\n'
                    f'Check: aws sts get-caller-identity --profile {shlex.quote(profile)}\n'
                    'For AWS SSO profiles: aws sso login --profile ' + shlex.quote(profile))
            if attempt or not sys.stdin.isatty():
                raise AwsAuthenticationRequired(f'{err}. {hint}') from None
            print(f'{profile_id}: {err}.\n{hint}', file=sys.stderr, flush=True)
            try:
                answer = input('Press Enter after login to retry, or type s to skip this profile: ')
            except EOFError:
                answer = 's'
            if answer.strip():
                raise AwsAuthenticationRequired(f'Authentication skipped. {hint}') from None


def protected_twin(profiles, profile_id):
    """The catalogue id of the protected-edge-* pair of a nominal profile (same tenant, type and env), or None."""
    e = profiles.get(profile_id) or {}
    if e.get('tier'):
        return None
    return next((k for k, o in profiles.items() if o.get('tier') == 'protected' and
                 (o['tenant'], o['service'], o.get('env')) == (e.get('tenant'), e.get('service'), e.get('env'))), None)


def command(args, refresh=False):
    parser = argparse.ArgumentParser(prog='tiktok reconfig' if refresh else 'tiktok autoconfig')
    parser.add_argument('--profile', help='prepare only this profile (default: all catalog profiles)')
    parser.add_argument('--list', action='store_true', help='list catalog profiles without fetching')
    opts = parser.parse_args(args)
    catalog = read_json(CATALOG)
    profiles = catalog['profiles']
    if opts.list:
        for key, entry in profiles.items():
            print(f'{key}: {entry["name"]}')
        return 0
    try:
        if opts.profile and opts.profile not in profiles:
            raise ValueError(f'Unknown catalog profile: {opts.profile}')
        dependencies()
        ensure_runtime()
    except (OSError, ValueError, RuntimeError, KeyError) as err:
        print(f'Setup failed: {err}. Previous bundle selection is unchanged.', file=sys.stderr)
        return 1
    failed = []
    requested = [opts.profile] if opts.profile else list(profiles)
    # a base is one deployment: its protected-edge-* pair is fetched with it, so both bundles hold the same SR config
    requested += [t for p in list(requested) for t in [protected_twin(profiles, p)] if t and t not in requested]
    for profile_id in requested:
        try:
            path = configure_with_auth(profile_id, profiles[profile_id], refresh, select=profile_id == opts.profile)
            print(f'Ready: {profile_id}\n{path}', flush=True)
        except (OSError, ValueError, RuntimeError, KeyError) as err:
            failed.append(profile_id)
            print(f'{profile_id}: {err}. Its previous bundle is unchanged.', file=sys.stderr)
    print(f'{len(requested) - len(failed)}/{len(requested)} profiles ready.')
    from tiktok.explorer import cli as explore
    url = explore.server_url()
    if url:
        try:                                      # its engines start again on the next request, from the new bundles
            explore.ask(url, '/api/engines/stop', {})
            print(f'Explorer {url}: engines restarted, the next run uses the refreshed bundles.')
        except (OSError, ValueError) as err:
            print(f'Explorer {url}: engines not restarted ({err}): tiktok explore --start', file=sys.stderr)
    else:
        print('Explorer: tiktok explore --start')
    return 1 if failed else 0
