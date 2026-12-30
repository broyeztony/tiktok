"""The SID of a Combination (Axes sid_*): the one Stream Router issued, altered before it reaches the edges."""
import base64
import binascii
import hashlib
import hmac
import os
import time
import urllib.parse

from tiktok import e2e_test

FAULTS = {'placement': ('as_issued', 'path', 'query_jwt', 'absent'), 'signature': ('as_issued', 'unknown_key', 'tampered'),
          'exp': ('valid', 'expired'), 'scope': ('as_issued', 'sibling', 'dot_segment')}


def signer(sid, secrets):
    """The key (bytes) among the Stream Router secrets (base64 values) that signed this HS256 SID."""
    head, sig = sid.rsplit('.', 1)
    for value in secrets:
        try:
            key = base64.b64decode(value, validate=True)
        except (binascii.Error, TypeError, ValueError):
            continue
        if e2e_test.b64url(hmac.new(key, head.encode(), hashlib.sha256).digest()) == sig:
            return key
    raise ValueError('no Stream Router secret verifies the SID it issued: cannot re-sign it')


def substitute(edge_path, faults, secrets=()):
    """The edge request (path?query) with the SID faulted; unchanged when Stream Router issued none. `secrets`: the
    values of the secret store Stream Router runs on, to re-sign with the key it signed with."""
    for name, value in faults.items():
        if value not in FAULTS.get(name, ()):
            raise ValueError(f'SID fault {name}={value!r}: expected one of {FAULTS.get(name, FAULTS)}')
    f = {name: faults.get(name, values[0]) for name, values in FAULTS.items()}
    url = urllib.parse.urlsplit(edge_path)
    query = urllib.parse.parse_qsl(url.query, keep_blank_values=True)
    first, _, rest = url.path[1:].partition('/')
    if first.startswith('eyJ') and first.count('.') == 2:
        sid, path, issued = first, '/' + rest, 'path'
    else:
        sid, path, issued = dict(query).get('jwt'), url.path, 'query_jwt'
        query = [(k, v) for k, v in query if k != 'jwt']
    if not sid:
        return edge_path
    directory, file = path.rsplit('/', 1)
    if f['scope'] == 'sibling':
        path = f"{directory.rsplit('/', 1)[0]}/cmaf_other/{file}"
    elif f['scope'] == 'dot_segment':
        path = f'{directory}/%2e%2e/cmaf_other/{file}'      # starts in the scope directory, climbs out
    if f['exp'] == 'expired' or f['signature'] == 'unknown_key':
        _, claims, _ = e2e_test.jwt_parts(sid)
        if f['exp'] == 'expired':
            claims['exp'] = int(time.time()) - 60
        sid = e2e_test.sign_hs256(claims, os.urandom(32) if f['signature'] == 'unknown_key' else signer(sid, secrets))
    if f['signature'] == 'tampered':
        sid = e2e_test.tamper(sid)
    placement = issued if f['placement'] == 'as_issued' else f['placement']
    if placement == 'path':
        path = f'/{sid}{path}'
    elif placement == 'query_jwt':
        query.append(('jwt', sid))
    return path + (f'?{urllib.parse.urlencode(query)}' if query else '')
