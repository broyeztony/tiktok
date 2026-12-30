// Unit tests for cf-engine.js on a synthetic snapshot and a local origin: no AWS, no key, no network.
//
//   node --test tests/javascript/*.mjs
import assert from 'assert/strict';
import fs from 'fs';
import http from 'http';
import os from 'os';
import path from 'path';
import { after, before, describe, it } from 'node:test';
import {
  SECRET_MARK, WIRE_SECRET, applyOverlay, cacheKey, forwarded, handle, loadDistribution, pathMatches, selectBehavior,
} from '../../cf-engine.js';

const policy = (query, headers = { HeaderBehavior: 'none' }, ttl = [0, 86400, 31536000]) => ({ CachePolicyConfig: {
  Name: 'p', MinTTL: ttl[0], DefaultTTL: ttl[1], MaxTTL: ttl[2],
  ParametersInCacheKeyAndForwardedToOrigin: { QueryStringsConfig: query, HeadersConfig: headers, CookiesConfig: { CookieBehavior: 'none' } },
} });
const orp = (query, headers) => ({ OriginRequestPolicyConfig: { Name: 'orp', QueryStringsConfig: query, HeadersConfig: headers,
                                                                CookiesConfig: { CookieBehavior: 'none' } } });
const req = (uri, query = [], headers = {}) => ({ method: 'GET', uri, query, headers, cookies: [] });

describe('matching', () => {
  it('follows CloudFront path patterns', () => {
    assert.ok(pathMatches('*/out/v1/*', '/sid/out/v1/a/b.m3u8'));
    assert.ok(pathMatches('out/v1/*.m3u8', '/out/v1/x.m3u8'));
    assert.ok(pathMatches('/a?c', '/abc'));
    assert.ok(!pathMatches('/out/*.M3U8', '/out/x.m3u8'), 'case-sensitive');
    // CloudFront matches without the leading "/" (checked on the rtlde staging VoD edge, 2026-10-21)
    assert.ok(!pathMatches('*/rtlde/*', '/rtlde/x.mpd'), 'a tokenless path has no "/" before rtlde');
    assert.ok(pathMatches('*/rtlde/*', '/sid/rtlde/x.mpd'));
    assert.ok(pathMatches('*rtlde/*', '/rtlde/x.mpd'));
    assert.ok(pathMatches('*rtlde/*', '/sid/rtlde/x.mpd'));
  });

  it('takes the first matching behavior, else the default', () => {
    const config = { CacheBehaviors: { Items: [{ PathPattern: '/a/*' }, { PathPattern: '/*' }] }, DefaultCacheBehavior: { TargetOriginId: 'd' } };
    assert.equal(selectBehavior(config, '/a/x').index, 0);
    assert.equal(selectBehavior(config, '/b').index, 1);
    assert.equal(selectBehavior({ DefaultCacheBehavior: {} }, '/b').isDefault, true);
  });
});

describe('policies', () => {
  const cp = { config: policy({ QueryStringBehavior: 'whitelist', QueryStrings: { Items: ['start'] } },
                              { HeaderBehavior: 'whitelist', Headers: { Items: ['Origin'] } }).CachePolicyConfig };

  it('builds the key from the whitelisted parameters and headers', () => {
    const k = cacheKey(cp, req('/m.m3u8', [['token', 's'], ['start', '1']], { origin: 'https://x', host: 'h' }));
    assert.deepEqual(k.key, ['/m.m3u8', 'start=1', 'header:origin=https://x']);
  });

  it('forwards the key only, without an origin request policy', () => {
    const f = forwarded(cp, null, req('/m', [['token', 's'], ['start', '1']], { origin: 'o', 'user-agent': 'ua' }));
    assert.deepEqual(f.query, [['start', '1']]);
    assert.deepEqual(Object.keys(f.headers), ['origin']);
  });

  it('adds what an allExcept origin request policy lets through, never Host', () => {
    const op = { config: orp({ QueryStringBehavior: 'all' },
                             { HeaderBehavior: 'allExcept', Headers: { Items: ['host', 'accept-encoding'] } }).OriginRequestPolicyConfig };
    const f = forwarded(cp, op, req('/m', [['token', 's'], ['start', '1']],
                                    { host: 'edge', 'accept-encoding': 'gzip', 'x-cdn-edge-host': 'e' }));
    assert.deepEqual(f.query, [['token', 's'], ['start', '1']]);
    assert.deepEqual(Object.keys(f.headers).sort(), ['x-cdn-edge-host']);
  });

  it('overlays replace by pattern or insert, origins by id', () => {
    const base = { CacheBehaviors: { Items: [{ PathPattern: '/a/*', TargetOriginId: 'x' }] }, Origins: { Items: [{ Id: 'x' }] } };
    const out = applyOverlay(base, {}, { behaviors: [{ PathPattern: '/csm/*', TargetOriginId: 'y' }, { PathPattern: '/a/*', TargetOriginId: 'z' }],
                                         origins: [{ Id: 'y', DomainName: 'eb' }], policies: { p1: {} } });
    assert.deepEqual(out.config.CacheBehaviors.Items.map((b) => [b.PathPattern, b.TargetOriginId]), [['/csm/*', 'y'], ['/a/*', 'z']]);
    assert.equal(out.config.Origins.Items.length, 2);
    assert.ok(out.policies.p1);
    assert.equal(base.CacheBehaviors.Items.length, 1, 'the snapshot itself is left alone');
  });
});

describe('a request through a distribution', () => {
  let dir; let server; let seen; let originUrl; let dist;

  before(async () => {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cf-engine-'));
    seen = [];
    server = http.createServer((r, res) => {
      seen.push({ url: r.url, headers: r.headers });
      if (r.url.startsWith('/fail')) { res.writeHead(503); return res.end('down'); }
      if (r.url.startsWith('/csm/')) {
        res.writeHead(302, { location: 'https://e1.yospace.com/csm/x.mpd', 'cache-control': 'no-store' });
        return res.end();
      }
      res.writeHead(200, { 'content-type': 'application/vnd.apple.mpegurl', 'cache-control': 'max-age=2' });
      res.end('#EXTM3U\n');
    });
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
    originUrl = `http://127.0.0.1:${server.address().port}`;

    const w = (file, content) => {
      fs.mkdirSync(path.dirname(path.join(dir, file)), { recursive: true });
      fs.writeFileSync(path.join(dir, file), typeof content === 'string' ? content : JSON.stringify(content));
    };
    // A router (viewer-request: moves the origin, rewrites the query) and a redirect rewriter (viewer-response).
    w('functions/router.js', `import cf from 'cloudfront';
function handler(event) {
  const r = event.request;
  if (r.querystring.edge) cf.updateRequestOrigin({ domainName: r.querystring.edge.value });
  if (r.uri === '/deny') return { statusCode: 403, statusDescription: 'Forbidden' };
  delete r.querystring.token;
  r.querystring.added = { value: 'yes' };
  return r;
}`);
    w('functions/redirect.js', `function handler(event) {
  const res = event.response;
  if (res.headers.location) res.headers.location = { value: res.headers.location.value.replace('e1.yospace.com', event.request.headers.host.value) };
  return res;
}`);
    w('lambdas/gen-1/index.js', `exports.handler = async (event) => {
  const r = event.Records[0].cf.request;
  return { status: '200', headers: { 'cache-control': [{ key: 'Cache-Control', value: 'max-age=5' }] },
           body: 'generated for ' + r.origin.custom.domainName + ' ' + r.origin.custom.customHeaders['x-secret-key'][0].value };
};`);
    w('snapshot.json', { distribution_id: 'ETEST', aliases: ['middle.example'], stage: 'LIVE', functions: ['router', 'redirect'],
                         stores: {}, lambdas: { 'arn:aws:lambda:us-east-1:1:function:gen:1': { dir: 'lambdas/gen-1', name: 'gen', version: '1',
                                                                                              handler: 'index.handler', event_type: 'origin-request' } } });
    w('policies.json', {
      cp: policy({ QueryStringBehavior: 'whitelist', QueryStrings: { Items: ['start'] } }),
      off: policy({ QueryStringBehavior: 'none' }, undefined, [0, 0, 0]),
      orp: orp({ QueryStringBehavior: 'all' }, { HeaderBehavior: 'allExcept', Headers: { Items: ['host'] } }),
    });
    const fnAssoc = (pairs) => ({ Items: pairs.map(([EventType, name]) => ({ EventType, FunctionARN: `arn:aws:cloudfront::1:function/${name}` })) });
    w('distribution.json', { DomainName: 'dtest.cloudfront.net', DistributionConfig: {
      Origins: { Items: [
        { Id: 'eb', DomainName: 'eb.yospace.com', CustomOriginConfig: { OriginProtocolPolicy: 'https-only', HTTPSPort: 443 },
          CustomHeaders: { Items: [{ HeaderName: 'x-secret-key', HeaderValue: 'real-secret' }, { HeaderName: 'x-cdn-host', HeaderValue: 'middle.example' }] } },
        { Id: 'p', DomainName: 'primary.example', CustomOriginConfig: { OriginProtocolPolicy: 'https-only' } },
        { Id: 'b', DomainName: 'backup.example', CustomOriginConfig: { OriginProtocolPolicy: 'https-only' } },
      ] },
      OriginGroups: { Items: [{ Id: 'g', Members: { Items: [{ OriginId: 'p' }, { OriginId: 'b' }] },
                                FailoverCriteria: { StatusCodes: { Items: [503] } } }] },
      CacheBehaviors: { Items: [
        { PathPattern: '/csm/*', TargetOriginId: 'eb', CachePolicyId: 'off', OriginRequestPolicyId: 'orp',
          FunctionAssociations: fnAssoc([['viewer-request', 'router'], ['viewer-response', 'redirect']]) },
        { PathPattern: '/gen/*', TargetOriginId: 'eb', CachePolicyId: 'cp',
          LambdaFunctionAssociations: { Items: [{ EventType: 'origin-request', LambdaFunctionARN: 'arn:aws:lambda:us-east-1:1:function:gen:1' }] } },
        { PathPattern: '/fail*', TargetOriginId: 'g', CachePolicyId: 'cp' },
      ] },
      DefaultCacheBehavior: { TargetOriginId: 'p', CachePolicyId: 'cp', FunctionAssociations: fnAssoc([['viewer-request', 'router']]) },
    } });
    dist = await loadDistribution({ snapshot: dir, workDir: path.join(dir, 'work') });
  });

  after(() => { server.close(); fs.rmSync(dir, { recursive: true, force: true }); });

  const run = (url, mode = 'proxy', headers = {}) => handle(dist, { method: 'GET', url, headers, ip: '127.0.0.1' },
                                                             { mode, origin: originUrl, host: 'middle.example' });

  it('keeps the legacy trace fields tiktok run reads', async () => {
    const t = await run('/x/m.m3u8?start=1&token=sid', 'trace');
    assert.equal(t.client_response.status_code, 200);
    assert.equal(t.function.returned, 'request');
    assert.deepEqual(t.request.querystring, { start: '1', added: 'yes' });
    assert.equal(t.origin.reached, false);
    assert.equal(seen.length, 0, 'trace mode contacts no origin');
  });

  it('runs the whole cycle: key, forward, fetch, response', async () => {
    seen.length = 0;
    const t = await run('/x/m.m3u8?start=1&token=sid');
    assert.deepEqual(t.cache.key, ['/x/m.m3u8', 'start=1']);
    assert.equal(t.origin_request.url, '/x/m.m3u8?start=1', 'no origin request policy: the key only');
    assert.equal(seen[0].headers.host, 'primary.example', 'Host is the origin, not the viewer');
    assert.equal(t.response.status, 200);
    assert.equal(t.stored_response.headers['cache-control'], 'max-age=2');
  });

  it('a viewer-request answer stops everything', async () => {
    seen.length = 0;
    const t = await run('/deny');
    assert.equal(t.response.status, 403);
    assert.equal(t.response.from, 'viewer-request');
    assert.equal(t.cache, null);
    assert.equal(seen.length, 0);
  });

  it('cf.updateRequestOrigin moves the origin; viewer-response rewrites the answer', async () => {
    seen.length = 0;
    const t = await run('/csm/x.mpd?edge=e1.yospace.com&token=sid', 'proxy', { host: 'ignored', 'accept-encoding': 'gzip' });
    assert.equal(t.origin.domain, 'e1.yospace.com');
    assert.equal(seen[0].headers.host, 'e1.yospace.com', 'allExcept host: CloudFront sets Host to the moved origin');
    assert.equal(seen[0].headers['accept-encoding'], 'gzip');
    assert.equal(seen[0].url, '/csm/x.mpd?edge=e1.yospace.com&added=yes', 'all query strings but the stripped token');
    assert.equal(seen[0].headers['x-secret-key'], WIRE_SECRET, 'a redirected origin never gets the real secret');
    assert.equal(t.origin_request.headers['x-secret-key'], SECRET_MARK);
    assert.equal(t.cache.lookup, false, 'MaxTTL 0');
    assert.equal(t.events.map((e) => e.stage).join(), 'viewer-request,viewer-response');
    assert.equal(t.stored_response.headers.location, 'https://e1.yospace.com/csm/x.mpd');
    assert.equal(t.response.headers.location, 'https://middle.example/csm/x.mpd');
    assert.ok(!JSON.stringify(t).includes('real-secret'));
  });

  it('an origin-request Lambda@Edge answers in place of the origin', async () => {
    seen.length = 0;
    const t = await run('/gen/a.m3u8');
    assert.equal(t.response.from, 'origin-request');
    assert.match(t.response.body, new RegExp(`^generated for 127\\.0\\.0\\.1:\\d+ ${WIRE_SECRET}$`), 'the Lambda sees the redirected origin, no secret');
    assert.equal(t.stored_response.headers['cache-control'], 'max-age=5');
    assert.equal(seen.length, 0);
  });

  it('does not run origin-request code in trace mode', async () => {
    const t = await run('/gen/a.m3u8', 'trace');
    assert.equal(t.events[0].returned, 'skipped');
  });

  it('fails over to the next origin of the group', async () => {
    seen.length = 0;
    const t = await run('/fail/x');
    assert.deepEqual(t.origin_response.tried.map((x) => [x.domain, x.status]), [['primary.example', 503], ['backup.example', 503]]);
    assert.deepEqual(seen.map((s) => s.headers.host), ['primary.example', 'backup.example']);
  });

  it('an origin map redirects that origin only; the others follow --origin', async () => {
    seen.length = 0;
    const opts = { mode: 'proxy', origin: 'http://127.0.0.1:1', originMap: { 'primary.example': originUrl }, host: 'middle.example' };
    const mapped = await handle(dist, { method: 'GET', url: '/x/m.m3u8', headers: {}, ip: '127.0.0.1' }, opts);
    assert.equal(mapped.response.status, 200);
    assert.equal(mapped.origin_request.redirected_to, originUrl);
    assert.deepEqual(seen.map((s) => s.headers.host), ['primary.example']);
    const other = await handle(dist, { method: 'GET', url: '/gen/a.m3u8', headers: {}, ip: '127.0.0.1' }, opts);
    assert.equal(other.origin_request.redirected_to, 'http://127.0.0.1:1', 'eb.yospace.com is not in the map');
  });
});
