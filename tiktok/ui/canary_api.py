"""The Canary screen (static/canary.html) and `tiktok canary`: during a protected-edge canary, the 3 controls (the
Stream Router config, the edges' token_config switch) and the traffic per edge, judged against the plan
(docs/rollout/plan-canary-protected-edges-<tenant>-prod.md); the traffic per minute (series); a smoke test on demand;
a load test of pseudo-players on a staging canary (load). Read-only: Fastly API GETs, `aws` read calls, Athena
SELECTs on the access logs of the protected edges (their result files stay in the account's results bucket), GETs on
the SR and the edges (smoke test and load test only). Never prints a key value.
Each sample is one line of .local/canary/<canary>.jsonl. A sample sends no request to the edges: a probe each minute
adds its own 403 to the protected edge's metrics (60 per hour, more than the 0.5 point stop threshold at 1 %)."""
import collections
import concurrent.futures
import datetime
import http.client
import json
import os
import random
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from tiktok.paths import ROOT as PROJECT_ROOT

# The host and id of each edge come from the tiktok profiles (delivery-catalog.json, `tiktok inventory refresh`);
# the values below are the fallback when a profile is missing. cdn_host and route are SR names: no profile holds them.
def _live(env, host, store, path, ids, cdn_host, aws_profile, tenant, log_key, rollback=None):
    """One live canary. host(name): the hostname of an SR entry or an edge ('sr', 'protected-edge-cf', …).
    ids: CloudFront distribution / Fastly service of each edge, by edge name. cdn_host(name): its SR cdnHost name.
    tenant: the tiktok profiles <tenant>-<env>-live(-protected). log_key: the cdn-expert key of the access logs.
    rollback: the shell command that sets the check off on the 4 protected edges (the screen copies it)."""
    def edge(name, route=None):
        e = {'host': host(name), 'id': ids[name], 'cdn_host': cdn_host(name)}
        return dict(e, route=route) if route else e
    return {
        # the SR entry points: normal devices (pool list hosts), legacy devices and no-HTTPS devices (legacyHosts)
        'entries': {'sr': f"https://{host('sr')}", 'legacy-sr': f"https://{host('legacy-sr')}",
                    'proxylegacy-sr': f"http://{host('proxylegacy-sr')}"},
        'config_store': store,
        'env': env,
        'service_type': 'live',
        'path': path,
        'aws_profile': aws_profile,
        # the Fastly key of the account: the prod key must not be the staging key (see _fastly)
        'fastly_key': 'FASTLY_API_KEY_PROD' if env == 'prod' else 'FASTLY_API_KEY',
        'profiles': {'protected': f'{tenant}-{env}-live-protected', 'normal': f'{tenant}-{env}-live'},
        'stop_points': 0.5,        # plan: stop if a protected edge's 403 rate is 0.5 point above its normal edge
        # the SR srtoken check: stop when more than sr_stop_pct % of the viewers (IPs) of one device app (Origin) get a
        # token refused; below sr_min_ips viewers in the window, the rate is noise
        'sr_hosts': [host('sr'), host('legacy-sr')],
        'sr_stop_pct': 2.0,
        'sr_min_ips': 50,
        'min_requests': 200,       # below this in the window, a rate is noise: no stop on it
        'rollback': rollback,
        'log_key': log_key,        # athena.sh <cf|fastly> <key> <env>
        # one pair per protected edge and the normal edge it is compared with (plan: "Compare each pair")
        'pairs': {
            'cloudfront': {'cdn': 'cloudfront', 'pool': 'hosts', 'window_min': 15,
                           'protected': edge('protected-edge-cf', 'canary-cf'),
                           'normal': edge('edge-cf')},
            'fastly': {'cdn': 'fastly', 'pool': 'hosts', 'window_min': 15,
                       'protected': edge('protected-edge-fastly', 'canary-fastly'),
                       'normal': edge('edge-fastly')},
            # the legacy traffic is small: the plan judges a legacy pair on 1 h of data
            'cloudfront-legacy': {'cdn': 'cloudfront', 'pool': 'legacyHosts', 'window_min': 60,
                                  'protected': edge('protected-legacy-edge-cf', 'canary-cf'),
                                  'normal': edge('legacy-edge-cf')},
            'fastly-legacy': {'cdn': 'fastly', 'pool': 'legacyHosts', 'window_min': 60,
                              'protected': edge('protected-legacy-edge-fastly', 'canary-fastly'),
                              'normal': edge('legacy-edge-fastly')},
        },
    }


CANARIES = {
    'videoland-prod-live': _live(
        'prod', lambda name: f'{name}.live.videoland.bedrock.tech', '3SrYGTFza8ir2vySpXNnL1',
        '/out/v1/videoland/videoland-event4/cmaf_fp00/hls-short-sd.m3u8',
        {'protected-edge-cf': 'EY2OTYIDH470V', 'edge-cf': 'E3SVRF668ZHBI3',
         'protected-edge-fastly': 'hnWkqnneV00uPFACz5OMz4', 'edge-fastly': 'rf1KzTtHSEPNACsziAVPAZ',
         'protected-legacy-edge-cf': 'E70483T8RODWM', 'legacy-edge-cf': 'EZARNNCGYVWL3',
         'protected-legacy-edge-fastly': 'Fbb3tSkijebQm5kT6wFNCa', 'legacy-edge-fastly': 'BBmQHVRfGua0Ci6SmlyTE6'},
        lambda name: f'{name}-live', 'videoland-prod', 'rtlnl', 'videoland',
        rollback='source ~/Documents/tiktok/docs/rollout/canary-videoland-prod.env && edgetoken false'),
    # the rehearsal of cdn-video .knowledge/ROLLOUT/plan-canary-protected-edges-videoland-staging.md (ids of its A.0);
    # the staging SR names the normal cdnHosts by their host name
    'videoland-staging-live': _live(
        'staging', lambda name: f'{name}.live.staging.videoland.bedrock.tech', 'DPGaUHp1ThHo4oXoCLg1b7',
        '/out/v1/videoland/videoland-rtl4/cmaf_q2hyb21h_scte/hls-short-sd.m3u8',
        {'protected-edge-cf': 'E3MQAOTXQ4CIKZ', 'edge-cf': 'E3QQBXZ7M1K4RD',
         'protected-edge-fastly': 'bXfoGjG2SmT4QLuSUC8Rpm', 'edge-fastly': 'ebhxGoq7kJNz04KW00n5p2',
         'protected-legacy-edge-cf': 'E1FGIT2OYZADAF', 'legacy-edge-cf': 'E26M9R1MVX49DH',
         'protected-legacy-edge-fastly': 'hSHO7eSGsmnyGCaxP7pHjQ', 'legacy-edge-fastly': 'kPIzJs8YtiXcAQ6dNrOpNa'},
        lambda name: f'{name}-live' if name.startswith('protected-') else f'{name}.live.staging.videoland.bedrock.tech',
        'videoland-staging', 'rtlnl', 'videoland'),
    # docs/rollout/plan-canary-protected-edges-m6web-prod.md. legacy-edge-fastly gets no SR traffic (legacyHosts has
    # legacy-edge-cf only): the fastly-legacy pair compares with a near-idle edge.
    'm6web-prod-live': _live(
        'prod', lambda name: f'{name}-m6web.live.6cloud.fr', 'zIjkucW3dNRSUahxztSyY1',
        '/out/v1/6play/6play-6ter/cmaf_fp00/hls-short-hd.m3u8',
        {'protected-edge-cf': 'E3TXT5KXSRBAVC', 'edge-cf': 'E1UDF3MXDU2Y4K',
         'protected-edge-fastly': 'evFtQsUe9bjjG28O08cLgG', 'edge-fastly': '1aewl6avHaVcsxZ4wNH5fm',
         'protected-legacy-edge-cf': 'E2L67FYIPQT3S9', 'legacy-edge-cf': 'E2OVVP9QA9G6ZN',
         'protected-legacy-edge-fastly': 'MP08wCi2pJqA3LtiEsI9D5', 'legacy-edge-fastly': 'DyoaiZlUheWDgHSYrGqr71'},
        lambda name: f'{name}-m6web-live', '6cloud-prod', 'm6web', 'm6web',
        rollback='source ~/Documents/tiktok/docs/rollout/canary-m6web-prod.env && edgetoken false'),
}
DEFAULT = 'videoland-prod-live'        # the canary of /canary.html and `tiktok canary` with no name
SIDES = ('protected', 'normal')
CATALOG = str(PROJECT_ROOT / 'delivery-catalog.json')


def _from_profiles(canaries, path=CATALOG):
    """Each edge's host and id from its tiktok profile; the hard-coded value stays when the profile is missing."""
    try:
        with open(path) as f:
            profiles = json.load(f)['profiles']
    except (OSError, ValueError, KeyError):
        return
    for c in canaries.values():
        for side, pid in c.get('profiles', {}).items():
            e = profiles.get(pid) or {}
            for pair in c['pairs'].values():
                pre, cdn = ('legacy_' if pair['pool'] == 'legacyHosts' else ''), pair['cdn']
                key = pre + {'cloudfront': 'cloudfront_edge', 'fastly': 'fastly_service'}[cdn]
                host = (e.get(pre + 'hosts') or {}).get(cdn)
                if e.get(key) and host:
                    pair[side].update(host=host, id=e[key], source=f'profile {pid}')


_from_profiles(CANARIES)
WINDOW_MIN = 15                    # the default traffic window: the plan's "for 15 min"
FASTLY_LAG_MIN = 3                 # Fastly historical stats arrive a few minutes late
LOCK = threading.Lock()
# The access logs of a protected edge tell a viewer request from a scanner's (/.env, /mcp, /swagger…: 2026-11-30,
# about 150 per 2 h on each new hostname, 63 % "4xx" on 260 requests at 1 %): the metrics have no path.
CDN_EXPERT = os.path.join(os.environ.get('CDN_VIDEO', os.path.expanduser('~/Documents/cdn-video')), 'scripts', 'cdn-expert')
VIEWER_PATH = '^/(eyJ[^/]+/)?(out/v1|csm)/'     # a viewer request: a live path or a Yospace one, with or without a SID
LOG_LAG_MIN = 15                   # Fastly writes its S3 logs each 10 min (period 600), CloudFront within minutes
LOG_TTL = 300                      # s: one Athena query per edge and span each 5 min, whatever the count of pages
_log_cache, _log_locks = {}, collections.defaultdict(threading.Lock)


# ---------------------------------------------------------------- collectors (network, read-only)
def _fastly(path, key_env='FASTLY_API_KEY_PROD'):
    key = os.environ.get(key_env, '')
    if not key:
        raise RuntimeError(f'{key_env} is not set')
    if key_env == 'FASTLY_API_KEY_PROD' and key == os.environ.get('FASTLY_API_KEY'):
        raise RuntimeError('FASTLY_API_KEY_PROD equals the staging key')
    req = urllib.request.Request('https://api.fastly.com' + path, headers={'Fastly-Key': key, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _aws(profile, *args):
    r = subprocess.run(['aws', '--profile', profile, '--region', 'us-east-1', *args, '--output', 'json'],
                       capture_output=True, text=True, timeout=60, env=dict(os.environ, AWS_PAGER=''))
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200])
    return json.loads(r.stdout) if r.stdout.strip() else None


def _athena_ctx(provider, key, env, host, hours):
    """The account, region, database and workgroup of an edge's access logs, and the partition predicate of the last
    hours + 1 hours (the cdn-expert dry run: no AWS call)."""
    r = subprocess.run(['bash', 'athena.sh', provider, key, env, '--project', host, '--last', f'{hours + 1}h',
                        '--where', 'true', '--dry-run'], cwd=CDN_EXPERT, capture_output=True, text=True, check=True,
                       timeout=30)
    context, sql = r.stdout.strip().splitlines()[-2:]
    ctx = dict(kv.split('=', 1) for kv in context.lstrip('# ').split())
    return ctx, sql.split(' WHERE ', 1)[1].rsplit(' ORDER BY ', 1)[0]


def _athena_rows(ctx, query):
    """The rows of one Athena SELECT (values as strings), without the header."""
    def run(*args):
        r = subprocess.run(['aws', '--profile', ctx['profile'], '--region', ctx['region'], 'athena', *args, '--output',
                            'json'], capture_output=True, text=True, timeout=60, env=dict(os.environ, AWS_PAGER=''))
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:200])
        return json.loads(r.stdout)
    qid = run('start-query-execution', '--query-string', query, '--work-group', ctx['wg'],
              '--query-execution-context', f"Database={ctx['db']}")['QueryExecutionId']
    for _ in range(45):
        state = run('get-query-execution', '--query-execution-id', qid)['QueryExecution']['Status']
        if state['State'] in ('SUCCEEDED', 'FAILED', 'CANCELLED'):
            break
        time.sleep(2)
    if state['State'] != 'SUCCEEDED':
        raise RuntimeError(f"Athena {state['State']}: {state.get('StateChangeReason', '')[:150]}")
    rows, token = [], []
    while True:
        page = run('get-query-results', '--query-execution-id', qid, *token)
        rows += [[d.get('VarCharValue') for d in row['Data']] for row in page['ResultSet']['Rows']]
        if not page.get('NextToken'):
            return rows[1:]
        token = ['--next-token', page['NextToken']]


def log_minutes(c, host, cdn, hours):
    """Per minute (epoch s, UTC) of an edge's access logs over the last hours + 1 hours: the viewer requests (req) and
    their 4xx (e4), 403 (e403), 5xx (e5) and others (2xx, 3xx: ok), and the requests that are not a viewer path
    (others: scanners). Cached LOG_TTL s per (host, hours)."""
    with _log_locks[(host, hours)]:
        hit = _log_cache.get((host, hours))
        if hit and time.time() - hit[0] < LOG_TTL:
            return hit[1]
        provider = 'cf' if cdn == 'cloudfront' else 'fastly'
        ctx, where = _athena_ctx(provider, c['log_key'], c['env'], host, hours)
        path, minute = (('uri', """concat(CAST("date" AS varchar), ' ', substr(CAST("time" AS varchar), 1, 5))""")
                        if provider == 'cf' else ('url', 'substr(CAST(request_received AS varchar), 1, 16)'))
        v, st = f"regexp_like({path}, '{VIEWER_PATH}')", 'CAST(status AS integer)'
        query = (f'SELECT {minute}, count(*), count_if({v}), count_if({v} AND {st} BETWEEN 400 AND 499), '
                 f'count_if({v} AND {st} = 403), count_if({v} AND {st} >= 500) FROM combined_view WHERE {where} '
                 f'GROUP BY 1')
        rows = []
        for m, total, req, e4, e403, e5 in _athena_rows(ctx, query):
            if not m:
                continue
            t = datetime.datetime.strptime(m, '%Y-%m-%d %H:%M').replace(tzinfo=datetime.timezone.utc).timestamp()
            req, e4, e5 = int(req), int(e4), int(e5)
            rows.append((t, {'req': req, 'e4': e4, 'e5': e5, 'ok': req - e4 - e5, 'e403': int(e403),
                             'others': int(total) - req}))
        _log_cache[(host, hours)] = (time.time(), rows)
        return rows


def viewer_window(rows, now, window, label):
    """The viewer requests of the window that ends LOG_LAG_MIN ago (the logs hold it in full): count, rate of the
    pair's rate label (4xx on CloudFront, 403 on Fastly), and the requests that are not a viewer path."""
    to = int(now - LOG_LAG_MIN * 60) // 60 * 60
    start = to - window * 60
    got = [v for t, v in rows if start <= t < to]
    req = sum(v['req'] for v in got)
    bad = sum(v['e403' if label == '403' else 'e4'] for v in got)
    return {'requests': req, 'rate_403': _pct(bad, req), 'others': sum(v['others'] for v in got),
            'from': start, 'to': to}


def protected_logs(c, pair, now):
    label = '4xx' if pair['cdn'] == 'cloudfront' else '403'
    return viewer_window(log_minutes(c, pair['protected']['host'], pair['cdn'], 1), now, pair['window_min'], label)


def _safe(fn, *args):
    try:
        return fn(*args)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError, urllib.error.URLError) as err:
        return {'error': str(err)[:200]}


def sr_config(c):
    """The SR keys the canary moves: default weights, which cdnHosts sign with which sidConfig, the routes."""
    item = lambda k: json.loads(
        _fastly(f"/resources/stores/config/{c['config_store']}/item/{k}", c['fastly_key'])['item_value'])
    svc = c['service_type']
    cfg, hosts, routing = item(f'cfg:{svc}'), item('cfg:cdnHosts'), item(f'routing:{svc}')
    pools, pairs = cfg.get('cdnPools') or {}, list(c['pairs'].values())
    use = {k: (v.get('use') or v).get('cdnPool') for k, v in (routing.get('routings') or {}).items()}
    tests = {use.get(p['protected']['route']) for p in pairs}
    # the pools of the viewer routes (not the test pools): a canary can run on one of them only (e.g. mobile)
    viewer = sorted({p for p in use.values() if p in pools and p not in tests} or {'default'})
    weights = lambda pool, lst: {h['cdnHost']: h.get('weight', 0) for h in (pools.get(pool) or {}).get(lst) or []}
    shares = {p: _share(weights(p, 'hosts'), [q for q in pairs if q['pool'] == 'hosts']) for p in viewer}
    pool = max(viewer, key=lambda p: (shares[p], p == 'default'))
    return {'pool': pool, 'pool_shares': shares,
            'weights': weights(pool, 'hosts'), 'legacy_weights': weights(pool, 'legacyHosts'),
            'sid_hosts': {k: v['sid'] for k, v in hosts.items() if v.get('sid')},
            'sid_configs': sorted(cfg.get('sidConfigs') or {}),
            'query_param_sets': sorted(cfg.get('queryParamSets') or {}),
            'routes': {k: (v.get('use') or v).get('queryParamSet') for k, v in (routing.get('routings') or {}).items()},
            'match_order': routing.get('matchOrder') or [],
            'tokens_mode': (cfg.get('tokensConfig') or {}).get('mode'),
            'tokens_sources': sum(1 for src in (cfg.get('tokensConfig') or {}).get('sources') or [] if src.get('enabled', True))}


def fastly_switch(sid, key_env='FASTLY_API_KEY_PROD'):
    """token_config.enabled of a Fastly edge: the item of the active version's dictionary (absent = no check)."""
    v = _fastly(f'/service/{sid}/details', key_env)['active_version']['number']
    try:
        did = _fastly(f'/service/{sid}/version/{v}/dictionary/token_config', key_env)['id']
        return {'enabled': _fastly(f'/service/{sid}/dictionary/{did}/item/enabled', key_env)['item_value'] == 'true',
                'version': v}
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return {'enabled': False, 'version': v, 'absent': True}
        raise


def cloudfront_switch(profile, dist_id):
    """token_config.enabled in the KVS of the protected distribution's viewer function (default behavior)."""
    fns = _aws(profile, 'cloudfront', 'get-distribution-config', '--id', dist_id, '--query',
               'DistributionConfig.DefaultCacheBehavior.FunctionAssociations.Items[].FunctionARN') or []
    arns = sorted({a for f in fns for a in _aws(profile, 'cloudfront', 'describe-function', '--name', f.rsplit('/', 1)[1],
                                                '--stage', 'LIVE', '--query',
                                                'FunctionSummary.FunctionConfig.KeyValueStoreAssociations.Items[].KeyValueStoreARN') or []})
    if len(arns) != 1:
        raise RuntimeError(f'{dist_id}: expected 1 KVS on its viewer functions, found {len(arns)}')
    value = _aws(profile, 'cloudfront-keyvaluestore', 'get-key', '--kvs-arn', arns[0], '--key', 'token_config',
                 '--query', 'Value')
    return {'enabled': json.loads(value).get('enabled') is True, 'kvs': arns[0].rsplit('/', 1)[1]}


def _get(url):
    """One GET, redirects not followed: (status, Location)."""
    u = urllib.parse.urlsplit(url)
    conn = (http.client.HTTPConnection if u.scheme == 'http' else http.client.HTTPSConnection)(u.hostname, timeout=10)
    try:
        conn.request('GET', u.path + ('?' + u.query if u.query else ''), headers={'User-Agent': 'tiktok-canary'})
        r = conn.getresponse()
        r.read(256)
        return r.status, r.getheader('location')
    finally:
        conn.close()


def sid_of(location):
    """The SID path segment of a redirect (`/<SID>/out/v1/…`), or None."""
    if not location:
        return None
    first = urllib.parse.urlsplit(location).path.split('/')[1:2]
    return first[0] if first and first[0].count('.') == 2 else None


def probe_key(entry, what):
    """'default' and the route names on sr (as before the legacy entries), '<entry>:<what>' on the others."""
    return what if entry == 'sr' else f'{entry}:{what}'


def sr_url(c, base, what, srtoken=None):
    """The SR URL of a probe: the default route or ?platform=<route>, with &srtoken= when one is given."""
    query = {} if what == 'default' else {'platform': what}
    if srtoken:
        query['srtoken'] = srtoken
    return base + c['path'] + ('?' + urllib.parse.urlencode(query) if query else '')


def probe(c, srtoken=None):
    """On each SR entry point, the 302 of the default route and of each test route, then the edge's answer to the
    Location (with its SID); each protected edge without a SID: 403 = it checks, 200 = it serves."""
    out, routes = {}, sorted({p['protected']['route'] for p in c['pairs'].values()})
    for entry, base in c['entries'].items():
        for what in ['default'] + routes:
            url = sr_url(c, base, what, srtoken)
            status, loc = _get(url)
            row = {'status': status, 'host': urllib.parse.urlsplit(loc or '').hostname, 'sid': bool(sid_of(loc)),
                   'url': url, 'location': loc}
            if loc and status == 302:
                row['edge_status'] = _get(loc)[0]
            out[probe_key(entry, what)] = row
    for name, pair in c['pairs'].items():
        out[f'no-sid:{name}'] = {'status': _get(f"https://{pair['protected']['host']}{c['path']}")[0]}
    return out


def fastly_traffic(sid, now, window=WINDOW_MIN, key_env='FASTLY_API_KEY_PROD'):
    to = int(now) - FASTLY_LAG_MIN * 60
    data = _fastly(f'/stats/service/{sid}?from={to - window * 60}&to={to}&by=minute', key_env)['data']
    total = lambda f: sum(d.get(f) or 0 for d in data)
    return {'requests': total('requests'), 'rate_403': _pct(total('status_403'), total('requests')),
            'rate_5xx': _pct(total('status_5xx'), total('requests'))}


def cloudfront_traffic(profile, ids, now, window=WINDOW_MIN):
    """Requests, 4xx and 5xx rate (%) of each distribution. CloudFront has no 403 metric by default: 4xx stands in."""
    end = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    ids_of = {'Requests': 'req', '4xxErrorRate': 'e4x', '5xxErrorRate': 'e5x'}   # a query Id starts with a lowercase letter
    queries = [{'Id': f'{ids_of[m]}{i}', 'ReturnData': True, 'MetricStat': {
        'Metric': {'Namespace': 'AWS/CloudFront', 'MetricName': m,
                   'Dimensions': [{'Name': 'DistributionId', 'Value': d}, {'Name': 'Region', 'Value': 'Global'}]},
        'Period': window * 60, 'Stat': 'Sum' if m == 'Requests' else 'Average'}}
        for i, d in enumerate(ids) for m in ('Requests', '4xxErrorRate', '5xxErrorRate')]
    res = _aws(profile, 'cloudwatch', 'get-metric-data', '--metric-data-queries', json.dumps(queries),
               '--start-time', (end - datetime.timedelta(minutes=window)).isoformat(), '--end-time', end.isoformat())
    val = {r['Id']: (r['Values'] or [0])[0] for r in res['MetricDataResults']}
    return [{'requests': int(val.get(f'req{i}', 0)), 'rate_403': round(val.get(f'e4x{i}', 0), 3),
             'rate_5xx': round(val.get(f'e5x{i}', 0), 3)} for i in range(len(ids))]


NEWRELIC_ACCOUNT = 2673062                 # EU account of the Stream Router logs
NEWRELIC_URL = 'https://api.eu.newrelic.com/graphql'
SR_MISSING = "(token_result LIKE '%:token:frontauth:missing' OR error = 'no token source matched the request')"
SR_REFUSED = ("((token_result LIKE 'rejected:%' OR token_result LIKE 'report:%') "
              "AND token_result NOT LIKE '%:token:frontauth:missing')")


def _newrelic_key():
    """NEWRELIC_API_KEY from the environment, else from the .env of cdn-video (as scripts/cdn-expert/lib.sh)."""
    if os.environ.get('NEWRELIC_API_KEY'):
        return os.environ['NEWRELIC_API_KEY']
    env = os.path.join(os.environ.get('CDN_VIDEO', os.path.expanduser('~/Documents/cdn-video')), '.env')
    if os.path.exists(env):
        for line in open(env):
            if line.startswith('NEWRELIC_API_KEY=') and line.strip()[17:]:
                return line.strip()[17:]
    raise RuntimeError('NEWRELIC_API_KEY not set (export it, or put it in cdn-video/.env)')


def nrql(query):
    """The result rows of one NRQL query (NerdGraph). The key goes in a header, never on argv."""
    body = json.dumps({'query': '{ actor { account(id: %d) { nrql(query: %s, timeout: 60) { results } } } }'
                                % (NEWRELIC_ACCOUNT, json.dumps(query))}).encode()
    req = urllib.request.Request(NEWRELIC_URL, data=body, headers={
        'Content-Type': 'application/json', 'API-Key': _newrelic_key()})
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.load(r)
    if data.get('errors'):
        raise RuntimeError(data['errors'][0].get('message', 'NerdGraph error')[:150])
    return data['data']['actor']['account']['nrql']['results']


def sr_tokens(c, now, window=WINDOW_MIN):
    """Per device app (Origin header; '' = none, the native apps) the viewers (IPs) the SR answered 302 or 498 in the
    window, those with a refused srtoken (token_result rejected:… or report:…, the srtoken was there) and those with
    none, and the refusal reasons. It works in every tokensConfig mode: report logs what strict would refuse."""
    end = int(now - 60) * 1000                 # New Relic indexes the logs within a minute
    start = end - window * 60_000
    where = (f"project = 'stream-router' AND host IN ({', '.join(repr(h) for h in c['sr_hosts'])}) "
             f"AND status_code IN (302, 498)")
    span = f'SINCE {start} UNTIL {end}'
    rows = nrql(f"SELECT uniqueCount(client_ip) AS ips, filter(uniqueCount(client_ip), WHERE {SR_REFUSED}) AS refused, "
                f"filter(uniqueCount(client_ip), WHERE {SR_MISSING}) AS missing, "
                f"filter(count(*), WHERE status_code = 498) AS r498, count(*) AS requests "
                f"FROM Log WHERE {where} FACET header_origin LIMIT 25 {span}")
    reasons = nrql(f"SELECT uniqueCount(client_ip) AS ips FROM Log WHERE {where} AND {SR_REFUSED} "
                   f"FACET header_origin, token_result LIMIT 60 {span}")
    by_origin = collections.defaultdict(dict)
    for r in reasons:
        origin, result = r['facet']
        reason = result.split(':', 1)[1] if ':' in result else result
        if reason.isdigit():               # an SR build before the report mode logs rejected:<status>, not the reason
            reason = 'reason not logged (old SR build)'
        by_origin[origin or ''][reason] = r['ips']
    origins = [{'origin': r['facet'] or '', 'ips': r['ips'], 'refused': r['refused'], 'missing': r['missing'],
                'r498': r['r498'], 'requests': r['requests'], 'reasons': by_origin.get(r['facet'] or '', {})}
               for r in rows]
    return {'window_min': window, 'from': start // 1000, 'to': end // 1000, 'origins': origins}


def _pct(n, d):
    return round(100 * n / d, 3) if d else 0.0


def collect(name, now=None):
    """One sample: every collector in parallel; a failed one leaves {'error': …} and the others still report."""
    c, now = CANARIES[name], now or time.time()
    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        jobs = {'sr': pool.submit(_safe, sr_config, c), 'sr_tokens': pool.submit(_safe, sr_tokens, c, now)}
        for n, pair in c['pairs'].items():
            ids, window = [pair[s]['id'] for s in SIDES], pair['window_min']
            if pair['cdn'] == 'cloudfront':
                jobs[f'switch:{n}'] = pool.submit(_safe, cloudfront_switch, c['aws_profile'], ids[0])
                jobs[f'traffic:{n}'] = pool.submit(_safe, cloudfront_traffic, c['aws_profile'], ids, now, window)
            else:
                jobs[f'switch:{n}'] = pool.submit(_safe, fastly_switch, ids[0], c['fastly_key'])
                for side, i in zip(SIDES, ids):
                    jobs[f'traffic:{n}:{side}'] = pool.submit(_safe, fastly_traffic, i, now, window, c['fastly_key'])
            jobs[f'logs:{n}'] = pool.submit(_safe, protected_logs, c, pair, now)
        r = {k: f.result() for k, f in jobs.items()}
    traffic = {}
    for n, pair in c['pairs'].items():
        if pair['cdn'] == 'cloudfront':
            t = r[f'traffic:{n}']
            traffic[n] = {'error': t['error']} if isinstance(t, dict) else dict(zip(SIDES, t))
        else:
            traffic[n] = {side: r[f'traffic:{n}:{side}'] for side in SIDES}
        traffic[n].update(rate_label='4xx' if pair['cdn'] == 'cloudfront' else '403', window_min=pair['window_min'],
                          viewer=r[f'logs:{n}'])
    return {'at': datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(timespec='seconds'),
            'canary': name, 'sr': r['sr'], 'sr_tokens': r['sr_tokens'], 'switch': {n: r[f'switch:{n}'] for n in c['pairs']},
            'traffic': traffic}


# ---------------------------------------------------------------- judgement (pure)
def _share(weights, pairs):
    """% of a pool list's weight on its protected edges, or None if the list is not read."""
    if weights is None:
        return None
    total = sum(weights.values())
    return round(100 * sum(weights.get(p['protected']['cdn_host'], 0) for p in pairs) / total, 3) if total else 0.0


def judge(sample, c):
    """The phase the controls show, the observed share and 403 delta per pair, and the alerts (stop / warn)."""
    alerts, add = [], lambda level, text: alerts.append({'level': level, 'text': text})
    sr, sw, pr = sample.get('sr') or {}, sample.get('switch') or {}, sample.get('probes') or {}
    pairs = c['pairs']
    protected = {n: p['protected'] for n, p in pairs.items()}
    for part, value in [('SR config', sr), ('probes', pr)] + [(f'{n} switch', v) for n, v in sw.items()]:
        if 'error' in value:
            add('warn', f"{part}: cannot read ({value['error']})")
    out = {'phase': 'unknown', 'share_configured': None, 'share_configured_legacy': None, 'signs': None,
           'checks': {}, 'cdn': {}, 'alerts': alerts}

    for n, p in protected.items():
        state = sw.get(n) or {}
        seen = (pr.get(f'no-sid:{n}') or {}).get('status')
        out['checks'][n] = state.get('enabled') if 'error' not in state else None
        if seen in (200, 403) and out['checks'][n] is not None and (seen == 403) != out['checks'][n]:
            add('stop' if seen == 200 else 'warn',
                f"{p['host']}: the switch reads {'on' if out['checks'][n] else 'off'} but the edge answers {seen} "
                f"without a SID")
        if state.get('absent'):
            add('warn', f"{p['host']}: no token_config.enabled item: the edge validates nothing (fail open)")
    kvs = {sw[n]['kvs'] for n, p in pairs.items() if p['cdn'] == 'cloudfront' and (sw.get(n) or {}).get('kvs')}
    if len(kvs) > 1:
        add('warn', 'the CloudFront protected edges read different KVS: one cftoken write no longer changes both')

    if 'error' not in sr and sr:
        configs, sid_hosts = set(sr['sid_configs']), sr['sid_hosts']
        signs = {n: sid_hosts.get(p['cdn_host']) in configs for n, p in protected.items()}
        out['signs'] = all(signs.values())
        for n, p in protected.items():
            if sid_hosts.get(p['cdn_host']) and not signs[n]:
                add('stop', f"{p['cdn_host']} has sid {sid_hosts[p['cdn_host']]!r}, not in sidConfigs: the SR sends "
                            f"no SID, with no error")
        for pair in pairs.values():
            if sid_hosts.get(pair['normal']['cdn_host']):
                add('warn', f"{pair['normal']['cdn_host']} (normal edge) has a sid: the plan keeps it without")
        missing = sorted({q for q in sr['routes'].values() if q} - set(sr['query_param_sets']))
        if missing:
            add('stop', f"route names queryParamSet {', '.join(missing)}, not in queryParamSets: the SR answers "
                        f"invalid_query_param_set")
        of = lambda pool: [p for p in pairs.values() if p['pool'] == pool]
        share = out['share_configured'] = _share(sr['weights'], of('hosts'))
        legacy = out['share_configured_legacy'] = _share(sr.get('legacy_weights'), of('legacyHosts'))
        pool = sr.get('pool', 'default')
        if legacy is not None and legacy != share:
            add('warn', f"{pool}.hosts sends {share:g} % to protected edges, {pool}.legacyHosts {legacy:g} %: "
                        f"the plan gives both lists the same numbers")
        if len(set((sr.get('pool_shares') or {}).values())) > 1:
            add('warn', 'the viewer pools differ (' + ', '.join(f'{p} {v:g} %' for p, v in sr['pool_shares'].items())
                        + f'): the share shown is the one of {pool}, its route only gets that share')
        checks = set(out['checks'].values())
        on, off = checks == {True}, None not in checks and True not in checks
        if max(share, legacy or 0) and not out['signs']:
            add('stop', f'{max(share, legacy or 0):g} % of the viewers go to a protected edge that gets no SID'
                        + (': every one of them gets a 403' if True in checks else ''))
        if None in checks:
            out['phase'] = 'unknown: a switch cannot be read'
        elif len(checks) > 1:
            out['phase'] = 'mixed: the edges disagree (' + ', '.join(
                f"{n} {'on' if v else 'off'}" for n, v in out['checks'].items()) + ')'
        elif not share:
            out['phase'] = ({True: '3b · test routes, check on', False: '2-3a · test routes, check off'}[on]
                            if out['signs'] else {True: '0 · prerequisites', False: '1 · check off'}[on])
        elif out['signs'] and on and share >= 100 and sr.get('tokens_mode') in ('report', 'optional', 'strict'):
            out['phase'] = {'report': '7a · srtoken report (measure only), check on',
                            'optional': '7b · srtoken optional, check on', 'strict': '7c · srtoken strict, check on'}[
                sr['tokens_mode']]
        elif out['signs']:
            out['phase'] = '4 · canary, check off' if off else ('5 · canary, check on' if share <= 1 else
                                                               f'6 · ramp-up {share:g} %, check on')
        else:
            out['phase'] = f'no phase: {share:g} % on protected edges without a SID'
        if sr.get('tokens_mode') in ('report', 'optional', 'strict') and sr.get('tokens_sources') == 0:
            add('stop', f"tokensConfig is {sr['tokens_mode']} with no enabled source: the SR validates no srtoken")
        for route in sorted({p['route'] for p in protected.values() if p['route'] in sr['match_order']}):
            for entry in c['entries']:
                pool = 'hosts' if entry == 'sr' else 'legacyHosts'
                want = next(p['protected']['host'] for p in of(pool) if p['protected']['route'] == route)
                row, url = pr.get(probe_key(entry, route)) or {}, f'{entry} ?platform={route}'
                if not row:
                    continue
                if not row.get('sid'):
                    add('stop', f"{url}: the 302 has no SID")
                elif row.get('host') != want:
                    add('stop', f"{url}: the 302 goes to {row.get('host')}, not {want}")
                elif row.get('edge_status') not in (None, 200):
                    add('stop', f"{url}: the edge answers {row['edge_status']} to the SID the SR issued")

    for entry in c['entries']:
        default = pr.get(probe_key(entry, 'default')) or {}
        if default.get('status') and default['status'] != 302:
            add('stop', f"{entry} default route answers {default['status']}, not 302")
    for key in [k for k in pr if k.startswith('legacy-sr:')]:       # the plan: proxylegacy-sr must answer as legacy-sr
        a, b = pr[key], pr.get('proxy' + key)
        if b and 'status' in b and (a.get('status'), a.get('host'), a.get('sid')) != (b.get('status'), b.get('host'), b.get('sid')):
            add('stop', f"proxylegacy-sr {key.split(':', 1)[1]} answers {b.get('status')} to {b.get('host')}, legacy-sr "
                        f"{a.get('status')} to {a.get('host')}: the proxy changes the request (proxy_token?)")

    out['sr_tokens'] = _judge_sr_tokens(sample.get('sr_tokens'), sr.get('tokens_mode'), c, add)

    for n, t in (sample.get('traffic') or {}).items():
        if n not in pairs:
            continue
        if 'error' in t or 'error' in (t.get('protected') or {}) or 'error' in (t.get('normal') or {}):
            add('warn', f'{n} traffic: cannot read')
            continue
        p, q = t['protected'], t['normal']
        both = p['requests'] + q['requests']
        row = {'share_observed': _pct(p['requests'], both), 'delta_403': round(p['rate_403'] - q['rate_403'], 3),
               'delta_5xx': round(p['rate_5xx'] - q['rate_5xx'], 3), 'requests': p['requests'],
               'label': t.get('rate_label'), 'window_min': pairs[n]['window_min']}
        out['cdn'][n] = row
        host = pairs[n]['protected']['host']
        v = t.get('viewer')
        logs = v if v and 'error' not in v else None
        hot = p['requests'] >= c['min_requests'] and row['delta_403'] > c['stop_points']
        if logs:        # the logs tell the viewers from the scanners: they decide, the metric only warns
            at = lambda e: datetime.datetime.fromtimestamp(e, datetime.timezone.utc).strftime('%H:%M')
            span = f"{at(logs['from'])}-{at(logs['to'])} UTC"
            row['viewer'] = dict(logs, delta_403=round(logs['rate_403'] - q['rate_403'], 3))
            if logs['requests'] >= c['min_requests'] and row['viewer']['delta_403'] > c['stop_points']:
                add('stop', f"{host}: {t.get('rate_label')} rate of the viewer requests {logs['rate_403']} % is "
                            f"{row['viewer']['delta_403']} points above its normal edge ({span}, access logs): "
                            f"set the check off (plan A.2)")
            elif hot:
                add('warn', f"{host}: {t.get('rate_label')} rate {p['rate_403']} % (metric, last "
                            f"{pairs[n]['window_min']} min) counts the requests that are not a viewer path "
                            f"({logs['others']} in {span}: scanners). Viewer requests: {logs['requests']}, "
                            f"{logs['rate_403']} % ({span}, access logs). If the metric stays high, the logs show it "
                            f"in {LOG_LAG_MIN} min")
        else:
            if hot:
                add('stop', f"{host}: {t.get('rate_label')} rate {p['rate_403']} % is {row['delta_403']} points above "
                            f"its normal edge over {pairs[n]['window_min']} min: set the check off (plan A.2)")
            if v:
                add('warn', f"{host}: access logs cannot be read ({v['error'][:80]}): the rate counts the scanner "
                            f"requests too")
        if p['requests'] >= c['min_requests'] and row['delta_5xx'] > c['stop_points']:
            add('warn', f"{host}: 5xx rate is {row['delta_5xx']} points above its normal edge")
        configured = out['share_configured_legacy' if pairs[n]['pool'] == 'legacyHosts' else 'share_configured']
        if configured and both >= 10 * c['min_requests'] and not configured / 3 <= row['share_observed'] <= configured * 3:
            add('warn', f"{n}: {row['share_observed']} % of the requests on the protected edge, {configured} % configured")
    out['edges'] = _edges(sample, c, out)
    return out


def _judge_sr_tokens(st, mode, c, add):
    """The SR srtoken refusals per device app, with their share of the viewers; a stop (strict, optional) or a warn
    (report: what strict would do) when one app with enough viewers is above sr_stop_pct."""
    checked = mode in ('report', 'optional', 'strict')
    if not st:
        return None
    if 'error' in st:
        if checked:
            add('warn', f"SR srtoken logs: cannot read ({st['error'][:100]})")
        return st
    rows = []
    for o in sorted(st['origins'], key=lambda o: -o['ips']):
        name = o['origin'] or 'no Origin (native apps)'
        row = dict(o, name=name, refused_pct=_pct(o['refused'], o['ips']), missing_pct=_pct(o['missing'], o['ips']))
        rows.append(row)
        if not checked or o['ips'] < c['sr_min_ips'] or row['refused_pct'] <= c['sr_stop_pct']:
            continue
        top = max(o['reasons'].items(), key=lambda kv: kv[1])[0] if o['reasons'] else 'reason not logged'
        if mode == 'report':
            add('warn', f"SR report mode: strict would refuse the srtoken of {row['refused_pct']} % of the {o['ips']} "
                        f"viewers of {name} (mostly {top}): fix it before strict")
        else:
            add('stop', f"SR {mode}: {row['refused_pct']} % of the {o['ips']} viewers of {name} get 498 with an srtoken "
                        f"(mostly {top}): set tokensConfig.mode to report or disabled")
    return dict(st, origins=rows)


def _edges(sample, c, out):
    """One row per edge (the CLI table, the charts); None = cannot read. share = % of that pair's requests."""
    sr = sample.get('sr') or None
    sr = None if sr and 'error' in sr else sr
    traffic = sample.get('traffic') or {}
    rows = {}
    for n, pair in c['pairs'].items():
        t = traffic.get(n) or {}
        both = None if 'error' in t else sum((t.get(s) or {}).get('requests', 0) for s in SIDES)
        weights = (sr or {}).get('legacy_weights' if pair['pool'] == 'legacyHosts' else 'weights')
        rows[n] = {}
        for side in SIDES:
            e, got = pair[side], t.get(side) or {}
            ok = got and 'error' not in got
            rows[n][side] = {
                'host': e['host'], 'label': t.get('rate_label'),
                'sid': sr['sid_hosts'].get(e['cdn_host']) in set(sr['sid_configs']) if sr else None,
                'weight': weights.get(e['cdn_host'], 0) if weights is not None else None,
                'switch': out['checks'].get(n) if side == 'protected' else None,
                'requests': got['requests'] if ok else None, 'rate_403': got['rate_403'] if ok else None,
                'rate_5xx': got['rate_5xx'] if ok else None,
                'share': _pct(got['requests'], both) if ok and both else None}
    return rows


# ---------------------------------------------------------------- history
def path_of(directory, name):
    return os.path.join(directory, f'{name}.jsonl')


def history(directory, name, limit=1440):
    try:
        with open(path_of(directory, name)) as f:
            lines = f.readlines()[-limit:]
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in lines if line.strip()]


def sample(directory, name, max_age=55, force=False):
    """The newest sample, judged; a new one is collected and appended when the newest is older than max_age s."""
    if name not in CANARIES:
        raise KeyError(f'unknown canary {name!r} (known: {", ".join(CANARIES)})')
    with LOCK:
        last = (history(directory, name, 1) or [None])[0]
        fresh = last and time.time() - datetime.datetime.fromisoformat(last['at']).timestamp() < max_age
        if force or not fresh:
            last = collect(name)
            last['judgement'] = judge(last, CANARIES[name])
            os.makedirs(directory, exist_ok=True)
            with open(path_of(directory, name), 'a') as f:
                f.write(json.dumps(last, separators=(',', ':')) + '\n')
    return last


def screen(directory, name, force=False):
    """The Canary screen's payload: the newest sample and the compact series of the history."""
    c = CANARIES[name]
    latest = dict(sample(directory, name, force=force))
    latest['judgement'] = judge(latest, c)      # judged again, as the history: a line an older version wrote
    judged = [(s, judge(s, c)) for s in history(directory, name)]    # judged again: old lines get the new fields too
    points = [{'at': s['at'], 'phase': j['phase'], 'share_configured': j['share_configured'],
               'share_configured_legacy': j['share_configured_legacy']} for s, j in judged]
    return {'canaries': sorted(CANARIES), 'canary': name, 'config': CANARIES[name], 'window_min': WINDOW_MIN,
            'latest': latest, 'points': points}


# ---------------------------------------------------------------- series and smoke test (the screen asks for them)
SERIES_HOURS = {1: 1, 6: 5, 24: 15}        # chart span (h): bin size (min)
SERIES_TTL = 60                            # s: one fetch per minute, whatever the count of open pages
SERIES_LOCK = threading.Lock()
_series_cache = {}


def _bins(start, step, count, points):
    """Sums per bin of [(epoch s, {field: value})]; a point outside the count bins of step s from start is dropped."""
    out = {k: [0] * count for k in ('req', 'e4', 'e5', 'ok')}
    for t, values in points:
        i = int((t - start) // step)
        if 0 <= i < count:
            for k, v in values.items():
                if k in out:
                    out[k][i] += v or 0
    return out


def fastly_minutes(sid, start, end, key_env):
    data = _fastly(f'/stats/service/{sid}?from={start}&to={end}&by=minute', key_env)['data']
    return [(d['start_time'], {'req': d.get('requests'), 'e4': d.get('status_4xx'), 'e5': d.get('status_5xx'),
                               'ok': d.get('status_2xx')}) for d in data]


def cloudfront_minutes(profile, ids, start, end):
    """Per distribution, per minute: requests, 4xx and 5xx counts (CloudFront gives rates: count = requests × rate),
    and ok = the other requests (2xx and 3xx: CloudFront has no 2xx metric)."""
    ids_of = {'Requests': 'req', '4xxErrorRate': 'e4x', '5xxErrorRate': 'e5x'}
    queries = [{'Id': f'{ids_of[m]}{i}', 'ReturnData': True, 'MetricStat': {
        'Metric': {'Namespace': 'AWS/CloudFront', 'MetricName': m,
                   'Dimensions': [{'Name': 'DistributionId', 'Value': d}, {'Name': 'Region', 'Value': 'Global'}]},
        'Period': 60, 'Stat': 'Sum' if m == 'Requests' else 'Average'}}
        for i, d in enumerate(ids) for m in ids_of]
    iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()
    res = _aws(profile, 'cloudwatch', 'get-metric-data', '--metric-data-queries', json.dumps(queries),
               '--start-time', iso(start), '--end-time', iso(end))
    epoch = lambda ts: datetime.datetime.fromisoformat(ts.replace('Z', '+00:00')).timestamp()
    by = {r['Id']: {epoch(t): v for t, v in zip(r['Timestamps'], r['Values'])} for r in res['MetricDataResults']}
    out = []
    for i in range(len(ids)):
        rows = []
        for t, req in (by.get(f'req{i}') or {}).items():
            e4 = round(req * (by.get(f'e4x{i}') or {}).get(t, 0) / 100)
            e5 = round(req * (by.get(f'e5x{i}') or {}).get(t, 0) / 100)
            rows.append((t, {'req': int(req), 'e4': e4, 'e5': e5, 'ok': max(int(req) - e4 - e5, 0)}))
        out.append(rows)
    return out


def series(name, hours=1, now=None):
    """The traffic of each edge over the last hours, in bins: requests, 4xx, 5xx, ok (2xx; CloudFront: not 4xx/5xx).
    Straight from the Fastly stats and CloudWatch: complete even when no page was open. The last bin ends
    FASTLY_LAG_MIN ago (Fastly is late); a bin is complete."""
    if name not in CANARIES:
        raise KeyError(f'unknown canary {name!r} (known: {", ".join(CANARIES)})')
    if hours not in SERIES_HOURS:
        raise ValueError(f'hours: one of {", ".join(map(str, SERIES_HOURS))}')
    with SERIES_LOCK:
        hit = _series_cache.get((name, hours))
        if hit and time.time() - hit[0] < SERIES_TTL and now is None:
            return hit[1]
        c, at = CANARIES[name], now or time.time()
        step = SERIES_HOURS[hours] * 60
        end = int(at - FASTLY_LAG_MIN * 60) // step * step
        count = hours * 3600 // step
        start = end - count * step
        cf = [(n, side) for n, p in c['pairs'].items() if p['cdn'] == 'cloudfront' for side in SIDES]
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            cf_job = pool.submit(_safe, cloudfront_minutes, c['aws_profile'],
                                 [c['pairs'][n][side]['id'] for n, side in cf], start, end)
            fastly = {(n, side): pool.submit(_safe, fastly_minutes, p[side]['id'], start, end, c['fastly_key'])
                      for n, p in c['pairs'].items() if p['cdn'] == 'fastly' for side in SIDES}
            logs = {n: pool.submit(_safe, log_minutes, c, p['protected']['host'], p['cdn'], hours)
                    for n, p in c['pairs'].items()}
            got = {k: f.result() for k, f in fastly.items()}
            cf_rows = cf_job.result()
            logs = {n: f.result() for n, f in logs.items()}
        got.update({k: cf_rows if isinstance(cf_rows, dict) else cf_rows[i] for i, k in enumerate(cf)})
        edges = {n: {side: got[(n, side)] if isinstance(got[(n, side)], dict) else _bins(start, step, count, got[(n, side)])
                     for side in SIDES} for n in c['pairs']}
        # a protected edge: its viewer requests from the logs, in the bins the logs hold in full; then the metric
        cut = max(0, min(count, (int(at - LOG_LAG_MIN * 60) - start) // step))
        notes = {}
        for n, rows in logs.items():
            e = edges[n]['protected']
            if isinstance(rows, dict) or 'error' in e:
                notes[n] = {'error': (rows if isinstance(rows, dict) else e).get('error', '')[:120]}
                continue
            b = _bins(start, step, count, rows)
            for k in e:
                e[k][:cut] = b[k][:cut]
            notes[n] = {'until': start + cut * step,
                        'others': sum(v['others'] for t, v in rows if start <= t < start + cut * step)}
        out = {'canary': name, 'hours': hours, 'start': start, 'step_min': step // 60, 'count': count, 'edges': edges,
               'logs': notes}
        if now is None:
            _series_cache[(name, hours)] = (time.time(), out)
        return out


def _curl(url, follow=False):
    """The curl that sends this probe again: the HTTP code (and the last URL when it follows the redirects)."""
    return (f"curl -sS{' -L' if follow else ''} -o /dev/null -w "
            + shlex.quote('%{http_code}' + (' %{url_effective}' if follow else '') + '\\n') + ' ' + shlex.quote(url))


def smoke(directory, name, srtoken=None):
    """The smoke test of the screen, on demand: probe() once. One row per request: what the plan expects, what came
    back, and the curls to send it again (the SR URL, then the edge URL with the SID the SR gave). Plus the stop
    alerts these probes add to the newest sample."""
    c = CANARIES[name]
    latest = sample(directory, name)
    probes = probe(c, srtoken)
    sr = latest.get('sr') or {}
    routed = set(sr.get('match_order') or [])
    routes = sorted({p['protected']['route'] for p in c['pairs'].values()})
    rows = []
    for entry, base in c['entries'].items():
        pool = 'hosts' if entry == 'sr' else 'legacyHosts'
        for what in ['default'] + routes:
            r = probes[probe_key(entry, what)]
            want = next((p['protected']['host'] for p in c['pairs'].values()
                         if p['pool'] == pool and p['protected']['route'] == what), None) if what in routed else None
            ok = r['status'] == 302 and r.get('edge_status') == 200 and (not want or (r['sid'] and r['host'] == want))
            rows.append({
                'request': f"{urllib.parse.urlsplit(base).hostname} {'default' if what == 'default' else '?platform=' + what}",
                'expect': f'302 to {want} with a SID, then 200' if want else '302, then 200',
                'got': f"{r['status']}" + (f" to {r['host']}{' with a SID' if r['sid'] else ''}, then {r.get('edge_status')}"
                                           if r['host'] else '') + (' (no srtoken)' if r['status'] == 498 and not srtoken else ''),
                'ok': ok, 'curl': _curl(r['url'], follow=True), 'curl_edge': _curl(r['location']) if r['location'] else None})
    for n, pair in c['pairs'].items():
        on = ((latest.get('switch') or {}).get(n) or {}).get('enabled')
        url, status = f"https://{pair['protected']['host']}{c['path']}", probes[f'no-sid:{n}']['status']
        rows.append({'request': f"{pair['protected']['host']} no SID",
                     'expect': {True: '403 (check on)', False: '200 (check off)', None: '403 if the check is on'}[on],
                     'got': str(status), 'ok': None if on is None else status == (403 if on else 200),
                     'curl': _curl(url), 'curl_edge': None})
    before = {a['text'] for a in judge(latest, c)['alerts']}
    alerts = [a for a in judge(dict(latest, probes=probes), c)['alerts'] if a['text'] not in before]
    return {'at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'), 'rows': rows,
            'alerts': alerts}


# ---------------------------------------------------------------- load test (staging only: prod is read-only)
UA_LOAD = 'tiktok-canary-load'             # the load test's requests in the CDN logs


def _master(text, url):
    """The playlists a player plays from a master: the lowest-bandwidth variant and the default audio.
    A media playlist plays itself."""
    if '#EXT-X-STREAM-INF' not in text:
        return [url]
    lines, variants, audio = text.splitlines(), [], []
    for i, line in enumerate(lines):
        if line.startswith('#EXT-X-STREAM-INF') and i + 1 < len(lines):
            bw = re.search(r'[:,]BANDWIDTH=(\d+)', line)
            variants.append((int(bw.group(1)) if bw else 0, urllib.parse.urljoin(url, lines[i + 1].strip())))
        elif line.startswith('#EXT-X-MEDIA') and 'TYPE=AUDIO' in line and 'DEFAULT=YES' in line:
            uri = re.search(r'URI="([^"]+)"', line)
            audio += [urllib.parse.urljoin(url, uri.group(1))] if uri else []
    return ([min(variants)[1]] if variants else []) + audio[:1]


def _media(text, url):
    """(the init segment or None, the segments, the last segment duration in s) of a media playlist."""
    init = re.search(r'#EXT-X-MAP:.*URI="([^"]+)"', text)
    segments = [urllib.parse.urljoin(url, line.strip()) for line in text.splitlines()
                if line.strip() and not line.startswith('#')]
    durations = re.findall(r'#EXTINF:([\d.]+)', text)
    return (urllib.parse.urljoin(url, init.group(1)) if init else None), segments, float(durations[-1]) if durations else 4.0


def _fetch(url, tally):
    """One GET on an edge, the body read in full as a player does: (status, body). 'error' = no HTTP answer."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': UA_LOAD}), timeout=10) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as err:
        status, body = err.code, b''
    except (OSError, ValueError):
        status, body = 'error', b''
    tally(url, status)
    return status, body.decode(errors='replace')


def _without_sid(url):
    """The URL without its SID path segment (`/<SID>/out/v1/…` → `/out/v1/…`); a URL without a SID is unchanged."""
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(u._replace(path='/' + u.path.split('/', 2)[2])) if sid_of(url) else url


def _viewer(c, entry, until, tally, zap_s, no_sid=0.0):
    """One player: the SR default route, the master on the edge it gives, then each playlist polled each segment
    duration and each new segment fetched once (it joins on the last 3). It asks the SR again each zap_s s (a new
    session), and after any answer but 200 (a player retries). no_sid: % of its requests on a protected edge that
    are sent once more without the SID (a player that loses it): a 403 when the check is on."""
    # the SR seeds its pick with the client IP + path: from one machine, every player gets the same edge without it
    url = sr_url(c, c['entries'][entry], 'default') + '?random_seed=true'
    protected = {p['protected']['host'] for p in c['pairs'].values()}

    def get(u):
        got = _fetch(u, tally)
        if no_sid and urllib.parse.urlsplit(u).hostname in protected and random.random() * 100 < no_sid:
            _fetch(_without_sid(u), tally)
        return got
    while time.time() < until:
        try:
            status, loc = _get(url)
        except OSError:
            status, loc = 'error', None
        tally(url, status)
        master = get(loc) if status == 302 and loc else (None, '')
        if master[0] != 200:
            time.sleep(5)
            continue
        seen = {p: set() for p in _master(master[1], loc)}
        zap, ok = min(until, time.time() + zap_s), True
        while ok and time.time() < zap:
            wait = 6.0
            for playlist, done in seen.items():
                status, text = get(playlist)
                if status != 200:
                    ok = False
                    break
                init, segments, wait_p = _media(text, playlist)
                for s in ([init] if init else []) + segments[-3:]:
                    if s not in done:
                        done.add(s)
                        ok = get(s)[0] == 200 and ok
                wait = min(wait, wait_p)
            time.sleep(wait if ok else 5)


def load(name, viewers, minutes, report=None, every=30, zap_s=300, no_sid=0.0):
    """Pseudo-real traffic on a staging canary: viewers players for minutes, one in 3 on each SR entry point (sr:
    pool list hosts; legacy-sr, proxylegacy-sr: legacyHosts), so the SR weights spread them on the edges.
    no_sid: % of the requests on the protected edges copied without the SID (the 403 rate a STOP must see).
    report(counts) each every s; returns the counts {(host, status): requests}."""
    if name not in CANARIES:
        raise KeyError(f'unknown canary {name!r} (known: {", ".join(CANARIES)})')
    c = CANARIES[name]
    if c['env'] != 'staging':
        raise ValueError(f'{name} is not a staging canary: prod is read-only, no load test there')
    if not 0 <= no_sid <= 100:
        raise ValueError(f'no-sid: a % from 0 to 100, not {no_sid:g}')
    counts, lock = collections.Counter(), threading.Lock()

    def tally(url, status):
        with lock:
            counts[(urllib.parse.urlsplit(url).hostname, status)] += 1
    until, entries = time.time() + minutes * 60, list(c['entries'])
    threads = [threading.Thread(target=_viewer, args=(c, entries[i % len(entries)], until, tally, zap_s, no_sid), daemon=True)
               for i in range(viewers)]
    for t in threads:          # the players join over a few seconds, not all in the same second
        t.start()
        time.sleep(0.2)
    last = time.time()
    while any(t.is_alive() for t in threads):
        time.sleep(1)
        if report and time.time() - last >= every:
            last = time.time()
            with lock:
                report(dict(counts))
    return dict(counts)
