"""Custom profiles: a base profile + its What-If, saved under a name (.local/explorer/custom/<slug>.json).

A setup is {base, aspects, overrides, files, git, origin_fault, fastly_version}:
  base           one of the 20 base profiles (matrix.engine.BASES)
  aspects        matrix aspect values: sr_revision, pools, sr_mode, edge_switch, geo, rotation
  overrides      free store values: stream_router {key: JSON merge patch}, fastly {table: {k: v|null}},
                 cloudfront {k: v|null}, stream_router_secrets {k: v|null}, stream_router_wasm (a .wasm under .local/)
  files          whole files that replace the deployed ones: vcl, cf_function (text)
  git            worktree paths: stream_router (its WASM is built), cdn_video (its edge function is used)
  origin_fault   the origin state: {status, delay_ms, cache_control}
  fastly_version an older version of the nominal Fastly edge service (a rollback)
"""
import json
import os
import re
import time

KEYS = ('base', 'aspects', 'overrides', 'files', 'git', 'origin_fault', 'fastly_version')
OVERRIDE_SIDES = ('stream_router', 'fastly', 'cloudfront', 'stream_router_secrets', 'stream_router_wasm')


def slug(name):
    s = re.sub(r'[^a-z0-9]+', '-', (name or '').lower()).strip('-')
    if not s:
        raise ValueError('give the custom profile a name')
    return s[:64]


def clean(setup):
    """The setup with only known keys, its types checked; base is required."""
    if not isinstance(setup, dict) or not setup.get('base'):
        raise ValueError('a setup needs a base profile')
    unknown = set(setup) - set(KEYS) - {'name'}
    if unknown:
        raise ValueError(f'unknown setup keys: {", ".join(sorted(unknown))}')
    out = {'base': str(setup['base'])}
    for key in ('aspects', 'overrides', 'files', 'git', 'origin_fault'):
        value = setup.get(key) or {}
        if not isinstance(value, dict):
            raise ValueError(f'{key} must be an object')
        if value:
            out[key] = value
    if set(out.get('overrides', {})) - set(OVERRIDE_SIDES):
        raise ValueError(f'overrides sides are {", ".join(OVERRIDE_SIDES)}')
    if set(out.get('files', {})) - {'vcl', 'cf_function'}:
        raise ValueError('files are vcl and cf_function')
    if set(out.get('git', {})) - {'stream_router', 'cdn_video'}:
        raise ValueError('git worktrees are stream_router and cdn_video')
    if setup.get('fastly_version') not in (None, ''):
        version = setup['fastly_version']
        if not (isinstance(version, int) and version > 0):
            raise ValueError('fastly_version must be a positive version number')
        out['fastly_version'] = version
    return out


class Store:
    def __init__(self, directory):
        self.directory = directory

    def _path(self, name):
        return os.path.join(self.directory, slug(name) + '.json')

    def list(self):
        out = []
        try:
            names = sorted(os.listdir(self.directory))
        except OSError:
            return out
        for name in names:
            if name.endswith('.json'):
                try:
                    with open(os.path.join(self.directory, name)) as f:
                        item = json.load(f)
                    out.append({'name': item['name'], 'base': item['setup']['base'], 'saved': item.get('saved')})
                except (OSError, ValueError, KeyError):
                    continue
        return out

    def get(self, name):
        try:
            with open(self._path(name)) as f:
                return json.load(f)
        except OSError:
            raise ValueError(f'no custom profile {name!r}') from None

    def save(self, name, setup):
        item = {'name': name.strip(), 'setup': clean(setup), 'saved': time.strftime('%Y-%m-%dT%H:%M:%S')}
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        path = self._path(name)
        with open(path + '.tmp', 'w') as f:
            json.dump(item, f, indent=1)
        os.chmod(path + '.tmp', 0o600)      # secret overrides may sit in it
        os.replace(path + '.tmp', path)
        return item

    def delete(self, name):
        try:
            os.unlink(self._path(name))
        except OSError:
            raise ValueError(f'no custom profile {name!r}') from None
        return {'deleted': name}
