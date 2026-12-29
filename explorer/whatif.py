"""The What-If of a setup turned into what a Tracer engine runs: its artifacts (engine restart) and the per-request
overrides, plus the srtoken recipe and the full config of a base for the editor.

What comes from a git worktree is built here: the Stream Router WASM (fastly compute build, cached by commit and diff),
the CloudFront edge function of a cdn-video worktree. A rollback (fastly_version) fetches that version's VCL (read only).
"""
import csv
import glob
import hashlib
import json
import os
import shutil
import subprocess
import urllib.parse

# The srtoken of the request: the URL as given, or one tiktok mints now (fresh, or with one fault of the matrix Axes).
TOKEN_RECIPES = {
    'asis': 'asis',
    'fresh': {},
    'unknown_key': {'signature': 'unknown_key'},
    'tampered': {'signature': 'tampered'},
    'expired': {'exp': 'past'},
    'no_exp': {'exp': 'absent'},
    'other_ip': {'geo_ip': 'other_subnet'},
    'no_geo_ip': {'geo_ip': 'absent'},
    'other_path': {'r_hash': 'other_path'},
    'no_r_hash': {'r_hash': 'absent'},
    'absent': {'present': False},
}
TOKEN_PARAMS = ('srtoken', 'token')
# The inventory's name of a tenant where it differs from the catalogue's (cdn-video/sid-key-rtlmutu-6play-<env>).
INVENTORY_TENANT = {'m6web': ('6play',), 'rtlnl': ('videoland',)}


def token_input(recipe, query):
    """(the Tracer's srtoken input, the query left, a note or None). A minted token replaces the URL's own."""
    recipe = recipe or 'asis'
    if isinstance(recipe, dict):
        value = recipe
    elif recipe in TOKEN_RECIPES:
        value = TOKEN_RECIPES[recipe]
    else:
        raise ValueError(f'token must be one of {", ".join(TOKEN_RECIPES)}')
    pairs = urllib.parse.parse_qsl(query or '', keep_blank_values=True)
    given = [k for k, _ in pairs if k in TOKEN_PARAMS]
    if value == 'asis':
        note = None if given else 'the URL has no srtoken: the Stream Router gets none'
        return 'asis', query or '', note
    kept = urllib.parse.urlencode([(k, v) for k, v in pairs if k not in TOKEN_PARAMS], safe='/:,=')
    note = f'the srtoken of the URL is replaced by one tiktok mints ({recipe})' if given else None
    return value, kept, note


def unchecked_token_note(srtoken, trace):
    """A note when the run forged a srtoken (a fault recipe) and the Stream Router did not check it."""
    sr = trace.get('stream_router') or {}
    if not isinstance(srtoken, dict) or not srtoken or not sr or sr.get('token_result'):
        return None
    return (f'the Stream Router did not check the srtoken (tokensConfig mode disabled, or no source reads it): '
            f'the forged srtoken ({", ".join(f"{k}={v}" for k, v in srtoken.items())}) changes nothing. '
            f'A checked, invalid srtoken gives 498 at the Stream Router; a 403 comes from the edge (SID What-If)')


def merge_patches(a, b):
    """Two JSON merge patches as one: b applied after a (a null of b stays a null)."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return b
    out = dict(a)
    for k, v in b.items():
        out[k] = merge_patches(out.get(k), v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def merge_overrides(a, b):
    """Tracer overrides: b (the free What-If) over a (the aspects)."""
    out = json.loads(json.dumps(a or {}))
    for side, items in (b or {}).items():
        if side == 'stream_router':
            for key, patch in items.items():
                out.setdefault(side, {})[key] = merge_patches(out.get(side, {}).get(key), patch)
        elif side == 'fastly':
            for table, entries in items.items():
                out.setdefault(side, {}).setdefault(table, {}).update(entries)
        elif side == 'stream_router_wasm':
            out[side] = items
        else:
            out.setdefault(side, {}).update(items)
    return out


def diff_patch(before, after):
    """The RFC 7386 merge patch that turns before into after (null removes a key); None when equal."""
    if before == after:
        return None
    if not (isinstance(before, dict) and isinstance(after, dict)):
        return after
    out = {}
    for k in before.keys() | after.keys():
        if k not in after:
            out[k] = None
        elif before.get(k) != after[k]:
            both = isinstance(before.get(k), dict) and isinstance(after[k], dict)
            out[k] = diff_patch(before[k], after[k]) if both else after[k]
    return out


def diff_entries(before, after):
    """{key: new value | None (removed)} between two flat string maps."""
    out = {k: v for k, v in after.items() if before.get(k) != v}
    out.update({k: None for k in before if k not in after})
    return out


def _git(path, *args):
    return subprocess.run(['git', '-C', path, *args], capture_output=True, text=True, check=True).stdout


def worktree(path, marker):
    """An absolute git worktree path holding marker, else ValueError."""
    path = os.path.abspath(os.path.expanduser(path or ''))
    if not os.path.exists(os.path.join(path, marker)):
        raise ValueError(f'{path} is not a checkout with {marker}')
    return path


def build_wasm(path, work):
    """The Stream Router of a worktree, built once per (commit, diff): its main.wasm under work/builds/."""
    path = worktree(path, 'src/fastly.toml')
    key = hashlib.sha256((_git(path, 'rev-parse', 'HEAD') + _git(path, 'diff', 'HEAD')).encode()).hexdigest()[:16]
    target = os.path.join(work, 'builds', f'sr-{key}', 'main.wasm')
    if os.path.exists(target):
        return target
    build = subprocess.run(['fastly', 'compute', 'build'], cwd=os.path.join(path, 'src'), capture_output=True,
                           text=True, timeout=600)
    built = os.path.join(path, 'src', 'bin', 'main.wasm')
    if build.returncode or not os.path.exists(built):
        raise ValueError(f'stream-router build failed in {path}:\n{(build.stdout + build.stderr)[-800:]}')
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    shutil.copy(built, target)
    return target


def cdn_function(path):
    """The CloudFront edge function of a cdn-video worktree."""
    return os.path.join(worktree(path, 'packages/edge-function/edge-function.js'), 'packages', 'edge-function',
                        'edge-function.js')


def write_text(work, kind, text):
    """A whole file of the What-If (VCL, function) written once by content."""
    ext = '.vcl' if kind == 'vcl' else '.js'
    path = os.path.join(work, 'files', hashlib.sha256(text.encode()).hexdigest()[:16] + ext)
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)
        os.chmod(path, 0o600)
    return path


def fastly_version_vcl(entry, version, work):
    """The VCL of an older version of the base's nominal Fastly edge (Fastly read only), cached."""
    import autoconfig
    path = os.path.join(work, 'versions', f'{entry["fastly_service"]}-{version}.vcl')
    if os.path.exists(path):
        return path
    content = json.loads(autoconfig.run(['fastly', 'service', 'vcl', 'describe', '--service-id=' + entry['fastly_service'],
                                         '--version=' + str(version), '--json'], env=autoconfig.fastly_env_of(entry)))['Content']
    if 'sub vcl_recv' not in content:
        raise ValueError(f'Fastly version {version} has no usable VCL')
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, 'w') as f:
        f.write(content)
    os.chmod(path, 0o600)
    return path


def variant_of(setup, entry, work):
    """(engine artifacts {vcl, cf_function}, request overrides {stream_router_wasm}, notes) of a setup."""
    artifacts, overrides, notes = {}, {}, []
    files, git = setup.get('files') or {}, setup.get('git') or {}
    if files.get('vcl'):
        artifacts['vcl'] = write_text(work, 'vcl', files['vcl'])
        notes.append('the Fastly edge runs the VCL edited in the What-If')
    elif setup.get('fastly_version'):
        artifacts['vcl'] = fastly_version_vcl(entry, setup['fastly_version'], work)
        notes.append(f'the Fastly edge runs version {setup["fastly_version"]} of {entry["fastly_service"]} (rollback)')
    if files.get('cf_function'):
        artifacts['cf_function'] = write_text(work, 'cf_function', files['cf_function'])
        notes.append('the CloudFront edge runs the function edited in the What-If')
    elif git.get('cdn_video'):
        artifacts['cf_function'] = cdn_function(git['cdn_video'])
        notes.append(f'the CloudFront edge runs the edge function of {git["cdn_video"]}')
    if git.get('stream_router'):
        overrides['stream_router_wasm'] = build_wasm(git['stream_router'], work)
        notes.append(f'the Stream Router runs the build of {git["stream_router"]}')
    return artifacts, overrides, notes


# ---------------------------------------------------------------- the full config of a base, for the editor
def _read(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def config_view(profile_path, entry, inventory):
    """Everything the What-If can change on a bundle, with its deployed values (secrets included: the page masks them).

    sr: {store key: object}; fastly: {table: {k: v}}; cloudfront: {k: v}; secrets: [{name, value, source}];
    vcl, cf_function: the deployed text."""
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.join(root, 'ui') not in sys.path:
        sys.path.insert(0, os.path.join(root, 'ui'))
    import instrument
    from ui import delivery
    profile = delivery.load_profile(profile_path)
    store = _read(profile['sr_config'], {})
    sr = {}
    for k, v in store.items():
        try:
            sr[k] = json.loads(v) if isinstance(v, str) else v
        except ValueError:
            sr[k] = v
    with open(profile['vcl']) as f:
        vcl = f.read()
    kvs = {}
    snapshot = _read(os.path.join(profile['edge_snapshot'], 'snapshot.json'), {})
    for arn in snapshot.get('stores') or {}:
        kvs.update(_read(os.path.join(profile['edge_snapshot'], 'kvs', arn.rsplit('/', 1)[-1] + '.json'), {}))
    function = None
    for name in snapshot.get('functions') or []:      # names; the code is functions/<name>.js
        code = os.path.join(profile['edge_snapshot'], 'functions', f'{name}.js')
        if os.path.exists(code):
            with open(code) as f:
                function = f.read()
            break
    generated = set(profile.get('generated_keys') or ())
    secrets = [{'name': k, 'value': v, 'source': 'generated locally (no edge holds it)' if k in generated
                else 'Stream Router secret store (read from the edges)'}
               for k, v in sorted((_read(profile.get('secret_store'), {}) or {}).items())]
    secrets += secret_manager(inventory, entry)
    return {'sr': sr, 'fastly': instrument.tables(vcl), 'cloudfront': kvs, 'secrets': secrets,
            'vcl': vcl, 'cf_function': function}


def secret_manager(inventory, entry):
    """The AWS Secrets Manager rows of the inventory for this tenant, env and type (tiktok inventory refresh)."""
    out = []
    path = os.path.join(inventory, entry.get('env', 'staging'), 'secrets.tsv')
    try:
        with open(path, newline='') as f:
            rows = list(csv.DictReader(f, delimiter='\t'))
    except OSError:
        return out
    names = {entry.get('tenant'), *INVENTORY_TENANT.get(entry.get('tenant'), ())}
    for r in rows:
        # one SID secret per tenant and env, shared by live and VoD (service "?")
        if r.get('tenant', '').split('/')[-1] in names and r.get('service') in (entry.get('service'), '?', '', None):
            out.append({'name': r.get('distribution') or '?', 'value': r.get('SECRET value'),
                        'source': f'AWS Secrets Manager ({r.get("region / rotation") or "?"}, changed {r.get("last_changed") or "?"})'})
    return out


def stale_halves(registry, base, twin):
    """A note when the base and its protected twin bundles hold different Stream Router configs (fetched apart)."""
    if not (twin and base in registry and twin in registry):
        return None
    texts = []
    for pid in (base, twin):
        profile = _read(registry[pid], {})
        path = os.path.join(os.path.dirname(registry[pid]), profile.get('sr_config') or 'sr.json')
        try:
            with open(path, 'rb') as f:
                texts.append(hashlib.sha256(f.read()).hexdigest())
        except OSError:
            return None
    if texts[0] == texts[1]:
        return None
    return (f'{base} and {twin} hold different Stream Router configs (fetched at different times): '
            f'refresh both with tiktok reconfig --profile {base}')
