"""The srtoken of a Combination (Axes srtoken_*): minted valid, then faulted through its real inputs."""
import base64

from tiktok import e2e_test

FAULTS = {'present': (True, False), 'signature': ('valid', 'unknown_key', 'tampered'),
          'exp': ('future', 'past', 'absent'), 'r_hash': ('this_path', 'other_path', 'absent'),
          'geo_ip': ('same_subnet', 'other_subnet', 'absent')}
OTHER_IP = '203.0.113.7'                     # TEST-NET-3: never the viewer's /24
TTL = 28800


def _front_claims(ip):
    """The front JWT the BFF copies its claims from: the harness viewer (e2e_test.mint_srtoken's defaults)."""
    geo = {'asn': '', 'country_code': 'FR', 'is_anonymous': False}
    if ip is not None:
        geo['ip'] = ip
    return {'geo': geo, 'auth_method': 'timestamp', 'deviceid': 'm6group_web|_luid_e2e-harness',
            'accountid': 'e2e-account', 'profileid': 'e2e-profile', 'customer': 'm6web'}


def mint(path, ip, faults, bff_go=None, host='sr-m6web.live.staging.6cloud.fr'):
    """(query parameter, token, minter) for these faults, or None when the srtoken is absent.

    bff_go: a bff-go commit; its TokenBuilder mints every token it can (all but a missing exp or r_hash, which
    it never omits). Without it, the suite's minter (PHP builder, else Python) mints, as before.
    """
    for name, value in faults.items():
        if value not in FAULTS.get(name, ()):
            raise ValueError(f'srtoken fault {name}={value!r}: expected one of {FAULTS.get(name, FAULTS)}')
    f = {name: faults.get(name, values[0]) for name, values in FAULTS.items()}
    if not f['present']:
        return None
    signed_path = path if f['r_hash'] == 'this_path' else path.rsplit('/', 1)[0] + '/other.m3u8'
    token_ip = {'same_subnet': ip, 'other_subnet': OTHER_IP, 'absent': None}[f['geo_ip']]
    unknown = base64.b64encode(b'tiktok-matrix-unknown-key').decode()
    if bff_go and 'absent' not in (f['exp'], f['r_hash']):
        from tiktok.matrix import bffgo
        token = bffgo.mint(bff_go, f'https://{host}{signed_path}', _front_claims(token_ip),
                           unknown if f['signature'] == 'unknown_key' else e2e_test.secret('frontauth'),
                           TTL, -TTL - 3600 if f['exp'] == 'past' else 0)
        used = f'bff-go {bff_go[:9]}'
    else:
        args = {'path': signed_path, 'ip': token_ip or ip}
        if f['exp'] == 'past':
            args['ttl'] = -3600
        key = base64.b64decode(unknown) if f['signature'] == 'unknown_key' else None
        token, _ = e2e_test.mint_srtoken(**args, **({'key': key} if key else {}))
        used = e2e_test.MINTER if key is None else 'python'
        if 'absent' in (f['exp'], f['r_hash'], f['geo_ip']):
            # shortcut: a claim the BFF never omits is removed and re-signed by the Python minter
            _, claims, _ = e2e_test.jwt_parts(token)
            for name in ('exp', 'r_hash'):
                if f[name] == 'absent':
                    del claims[name]
            if f['geo_ip'] == 'absent':
                del claims['geo']['ip']
            token = e2e_test.bff.sign(claims, key or e2e_test.bff.load_key('frontauth'))
            used = 'python'
    if f['signature'] == 'tampered':
        token = e2e_test.tamper(token)
    return 'srtoken', token, used
