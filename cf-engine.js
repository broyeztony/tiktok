// cf-engine.js — one CloudFront distribution, replayed locally from the snapshot fetch_cloudfront.py takes.
//
// A distribution is a distribution: the edge and the middle are the same machine with different
// settings, so both run through this one engine. For each request, in CloudFront's order:
//
//   1. behavior        first PathPattern matching the viewer URI, else the default behavior
//   2. viewer-request  the CloudFront Function or Lambda@Edge, if associated (may answer, may
//                      rewrite the request, may move the origin with cf.updateRequestOrigin)
//   3. cache           the key the cache policy builds from the request as the function left it
//   4. origin request  query strings, headers and cookies the cache + origin request policies
//                      forward, the origin's custom headers, Host
//   5. origin-request  Lambda@Edge, if associated (may answer in place of the origin)
//   6. origin          fetched (proxy mode) from the behavior's origin or origin group (failover)
//   7. origin-response Lambda@Edge, if associated
//   8. viewer-response the CloudFront Function or Lambda@Edge, if associated
//
// Everything comes from the snapshot (distribution config, policies, published function code,
// deployed Lambda@Edge bundles, KVS), optionally patched by an overlay (behaviors, origins,
// policies, function code that is not deployed yet). Nothing is read from a repo checkout unless
// asked for, so the simulation cannot quietly drift from what is deployed.
//
// Trace mode stops before the origin: steps 5-8 are reported as not run, nothing is fetched.
import fs from 'fs';
import http from 'http';
import https from 'https';
import path from 'path';
import zlib from 'zlib';
import { createRequire } from 'module';
import { fileURLToPath, pathToFileURL } from 'url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

export const SECRET_MARK = '⟨secret⟩';
// Custom origin headers that are credentials (the MediaPackage CDN identifier): their value never
// shows in a trace, and never leaves this machine when the origin is redirected to a local stub.
export const SECRET_HEADER_RE = /identifier|secret|auth|token|key|password/i;
// What a redirected origin gets instead: header values must be ASCII, the mark is not.
export const WIRE_SECRET = 'tiktok-secret-placeholder';
const BODY_LIMIT = 256 * 1024;
const LAMBDA_TIMEOUT_MS = 30000;
// Headers CloudFront adds to every origin request, whatever the policies say.
const HOP_HEADERS = new Set(['connection', 'keep-alive', 'transfer-encoding', 'te', 'upgrade', 'proxy-connection']);
const FAILOVER_DEFAULT = [500, 502, 503, 504];

const readJson = (file) => JSON.parse(fs.readFileSync(file, 'utf8'));
const clone = (v) => (v === undefined ? v : JSON.parse(JSON.stringify(v)));
const items = (list) => (list && list.Items) || [];

// ---------------------------------------------------------------- overlay
// An overlay patches the snapshot with what is not deployed yet, e.g. a PR's new behavior:
//   {"behaviors": [{"PathPattern": "/csm/*", ..., "Position": 0}],   replace by PathPattern, else insert
//    "default_behavior": {...},                                       merged into DefaultCacheBehavior
//    "origins": [{"Id": ..., "DomainName": ...}],                     replace by Id, else append
//    "policies": {"<id>": {"CachePolicyConfig"|"OriginRequestPolicyConfig": ...}},
//    "functions": {"<name>": "path/to/function.js"},                  relative to the overlay file
//    "lambdas": {"<arn>": {"dir": "path", "handler": "index.handler", "event_type": ...}},
//    "kvs": {"<function name>": {"key": "value"}}}
// Associations name a function by its ARN or by its bare name.
export function applyOverlay(config, policies, overlay) {
  const out = { config: clone(config), policies: clone(policies || {}) };
  if (!overlay) return out;
  const cfg = out.config;
  if (overlay.default_behavior) cfg.DefaultCacheBehavior = { ...cfg.DefaultCacheBehavior, ...clone(overlay.default_behavior) };
  if (overlay.behaviors) {
    cfg.CacheBehaviors = cfg.CacheBehaviors || { Quantity: 0, Items: [] };
    cfg.CacheBehaviors.Items = cfg.CacheBehaviors.Items || [];
    for (const raw of overlay.behaviors) {
      const { Position, ...behavior } = clone(raw);
      const list = cfg.CacheBehaviors.Items;
      const at = list.findIndex((b) => b.PathPattern === behavior.PathPattern);
      if (at >= 0) list[at] = behavior;
      else list.splice(Position === undefined ? 0 : Position, 0, behavior);
      cfg.CacheBehaviors.Quantity = list.length;
    }
  }
  if (overlay.origins) {
    cfg.Origins = cfg.Origins || { Quantity: 0, Items: [] };
    for (const origin of clone(overlay.origins)) {
      const at = cfg.Origins.Items.findIndex((o) => o.Id === origin.Id);
      if (at >= 0) cfg.Origins.Items[at] = origin;
      else cfg.Origins.Items.push(origin);
    }
    cfg.Origins.Quantity = cfg.Origins.Items.length;
  }
  Object.assign(out.policies, clone(overlay.policies || {}));
  return out;
}

// ---------------------------------------------------------------- behavior matching
// CloudFront matches the whole request path against the pattern, case-sensitively, with * for any
// run of characters (slashes included) and ? for exactly one, and takes the first behavior that
// matches in distribution order, falling back to the default behavior. It does this BEFORE running
// any function, on the URI as the viewer sent it — which is why a token-in-path pattern has to
// start with a wildcard.
// CloudFront drops the leading "/" of both the pattern and the path before matching: "*/rtlde/*"
// takes "/<SID>/rtlde/x" but not "/rtlde/x", whose path is "rtlde/x"
export function pathMatches(pattern, uri) {
  const escaped = pattern.replace(/^\//, '').replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.');
  return new RegExp(`^${escaped}$`, 's').test(uri.replace(/^\//, ''));
}

export function selectBehavior(config, uri) {
  const list = items(config.CacheBehaviors);
  for (let i = 0; i < list.length; i++) {
    if (pathMatches(list[i].PathPattern, uri)) {
      return { behavior: list[i], pathPattern: list[i].PathPattern, index: i, isDefault: false };
    }
  }
  return { behavior: config.DefaultCacheBehavior || {}, pathPattern: '(default)', index: -1, isDefault: true };
}

const functionName = (arn) => String(arn).split('/').pop();

export function associations(behavior) {
  const out = {};
  for (const a of items(behavior.FunctionAssociations)) out[a.EventType] = { kind: 'function', name: functionName(a.FunctionARN), arn: a.FunctionARN };
  for (const a of items(behavior.LambdaFunctionAssociations)) {
    out[a.EventType] = { kind: 'lambda', arn: a.LambdaFunctionARN, includeBody: !!a.IncludeBody };
  }
  return out;
}

// ---------------------------------------------------------------- origins
function originById(config, id) {
  return items(config.Origins).find((o) => o.Id === id) || null;
}

function describeOrigin(o) {
  if (!o) return null;
  const custom = o.CustomOriginConfig;
  const protocol = custom ? (custom.OriginProtocolPolicy === 'http-only' ? 'http' : 'https') : 'https';
  const port = custom ? (protocol === 'http' ? custom.HTTPPort || 80 : custom.HTTPSPort || 443) : 443;
  const shield = o.OriginShield || {};
  return {
    id: o.Id, domain: o.DomainName, path: o.OriginPath || '', protocol, port, s3: !custom,
    shield: shield.Enabled ? shield.OriginShieldRegion : null,
    customHeaders: Object.fromEntries(items(o.CustomHeaders).map((h) => [h.HeaderName, h.HeaderValue])),
  };
}

// The origin a behavior's target stands for: one origin, or an origin group tried in order.
export function resolveOrigin(config, target) {
  const group = items(config.OriginGroups).find((g) => g.Id === target);
  const members = group ? items(group.Members).map((m) => m.OriginId) : [target];
  const origins = members.map((id) => describeOrigin(originById(config, id))).filter(Boolean);
  return {
    target,
    origins,
    group: group ? {
      id: group.Id, members: origins.map((o) => o.domain),
      failover: items((group.FailoverCriteria || {}).StatusCodes).length
        ? items(group.FailoverCriteria.StatusCodes) : FAILOVER_DEFAULT,
      selection: group.SelectionCriteria || null,
    } : null,
  };
}

// ---------------------------------------------------------------- policies
export function cachePolicyFor(behavior, policies) {
  if (behavior.CachePolicyId) {
    const p = policies[behavior.CachePolicyId];
    return { id: behavior.CachePolicyId, config: p ? p.CachePolicyConfig : null };
  }
  // A legacy behavior (ForwardedValues) is its own policy: what it forwards is also its key.
  const fv = behavior.ForwardedValues;
  if (!fv) return { id: null, config: null };
  const cookies = fv.Cookies || {};
  return { id: '(legacy ForwardedValues)', config: {
    Name: 'legacy cache settings',
    MinTTL: behavior.MinTTL ?? 0, DefaultTTL: behavior.DefaultTTL ?? 86400, MaxTTL: behavior.MaxTTL ?? 31536000,
    ParametersInCacheKeyAndForwardedToOrigin: {
      QueryStringsConfig: !fv.QueryString ? { QueryStringBehavior: 'none' }
        : items(fv.QueryStringCacheKeys).length ? { QueryStringBehavior: 'whitelist', QueryStrings: fv.QueryStringCacheKeys }
          : { QueryStringBehavior: 'all' },
      HeadersConfig: items(fv.Headers).length ? { HeaderBehavior: 'whitelist', Headers: fv.Headers } : { HeaderBehavior: 'none' },
      CookiesConfig: { CookieBehavior: cookies.Forward === 'whitelist' ? 'whitelist' : cookies.Forward || 'none',
                       Cookies: cookies.WhitelistedNames },
    } } };
}

export function originPolicyFor(behavior, policies) {
  if (!behavior.OriginRequestPolicyId) return null;
  const p = policies[behavior.OriginRequestPolicyId];
  return { id: behavior.OriginRequestPolicyId, config: p ? p.OriginRequestPolicyConfig : null };
}

export function ttls(cacheConfig) {
  if (!cacheConfig) return null;
  return { min: cacheConfig.MinTTL ?? 0, default: cacheConfig.DefaultTTL ?? 86400, max: cacheConfig.MaxTTL ?? 31536000 };
}

// The [name, value] pairs a *Config ({QueryStringBehavior|HeaderBehavior|CookieBehavior, items})
// selects, in request order. `names` match case-insensitively for headers and cookies' own case.
function select(pairs, behavior, names, { lower = false } = {}) {
  const set = new Set((names || []).map((n) => (lower ? n.toLowerCase() : n)));
  const key = (k) => (lower ? k.toLowerCase() : k);
  switch (behavior || 'none') {
    case 'all': case 'allViewer': return pairs.slice();
    case 'whitelist': case 'allViewerAndWhitelistCloudFront':
      return behavior === 'whitelist' ? pairs.filter(([k]) => set.has(key(k))) : pairs.slice();
    case 'allExcept': return pairs.filter(([k]) => !set.has(key(k)));
    default: return [];
  }
}

function describeConfig(kind, cfg) {
  if (!cfg) return null;
  const behavior = cfg[`${kind}Behavior`] || 'none';
  const plural = { QueryString: 'QueryStrings', Header: 'Headers', Cookie: 'Cookies' }[kind];
  const names = items(cfg[plural]);
  return names.length ? `${behavior} ${names.join(', ')}` : behavior;
}

export function describePolicy(policy, origin = false) {
  if (!policy || !policy.config) return null;
  const c = origin ? policy.config : (policy.config.ParametersInCacheKeyAndForwardedToOrigin || {});
  return {
    query: describeConfig('QueryString', c.QueryStringsConfig),
    headers: describeConfig('Header', c.HeadersConfig),
    cookies: describeConfig('Cookie', c.CookiesConfig),
  };
}

// The cache key CloudFront builds from the request as the viewer-request function left it.
// Parts: the URI, then k=v per query parameter, header:name=value, cookie:name=value.
export function cacheKey(cachePolicy, req) {
  const cfg = cachePolicy && cachePolicy.config;
  if (!cfg) return null;
  const p = cfg.ParametersInCacheKeyAndForwardedToOrigin || {};
  const qs = p.QueryStringsConfig || {};
  const hs = p.HeadersConfig || {};
  const cs = p.CookiesConfig || {};
  const query = select(req.query, qs.QueryStringBehavior, items(qs.QueryStrings));
  const headers = select(Object.entries(req.headers), hs.HeaderBehavior, items(hs.Headers), { lower: true });
  const cookies = select(req.cookies, cs.CookieBehavior, items(cs.Cookies));
  return {
    key: [req.uri, ...query.map(([k, v]) => `${k}=${v}`), ...headers.map(([k, v]) => `header:${k}=${v}`),
          ...cookies.map(([k, v]) => `cookie:${k}=${v}`)],
    query, headers: headers.map(([k]) => k), cookies: cookies.map(([k]) => k),
  };
}

// What reaches the origin: everything in the cache key, plus what the origin request policy adds.
// Without an origin request policy only the cache key parameters are forwarded.
export function forwarded(cachePolicy, originPolicy, req) {
  const key = cacheKey(cachePolicy, req);
  if (!key) return null;
  const o = (originPolicy && originPolicy.config) || {};
  const qs = o.QueryStringsConfig || {};
  const hs = o.HeadersConfig || {};
  const cs = o.CookiesConfig || {};
  const qNames = new Set([...key.query.map(([k]) => k),
                          ...select(req.query, qs.QueryStringBehavior, items(qs.QueryStrings)).map(([k]) => k)]);
  const hNames = new Set([...key.headers,
                          ...select(Object.entries(req.headers), hs.HeaderBehavior, items(hs.Headers), { lower: true }).map(([k]) => k)]);
  const cNames = new Set([...key.cookies,
                          ...select(req.cookies, cs.CookieBehavior, items(cs.Cookies)).map(([k]) => k)]);
  return {
    query: req.query.filter(([k]) => qNames.has(k)),
    headers: Object.fromEntries(Object.entries(req.headers).filter(([k]) => hNames.has(k))),
    cookies: req.cookies.filter(([k]) => cNames.has(k)),
    originPolicyMissing: !!(originPolicy && !originPolicy.config),
  };
}

// ---------------------------------------------------------------- request shapes
export function parseQuery(raw) {
  return [...new URLSearchParams(raw || '').entries()];
}

export function encodeQuery(pairs) {
  return pairs.map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join('&');
}

function parseCookies(header) {
  if (!header) return [];
  return header.split(';').map((c) => c.trim()).filter(Boolean).map((c) => {
    const eq = c.indexOf('=');
    return eq < 0 ? [c, ''] : [c.slice(0, eq), c.slice(eq + 1)];
  });
}

// CloudFront Functions shape: {name: {value, multiValue?}}.
function toFnMap(pairs) {
  const out = {};
  for (const [k, v] of pairs) {
    if (out[k]) {
      out[k].multiValue = out[k].multiValue || [{ value: out[k].value }];
      out[k].multiValue.push({ value: v });
    } else out[k] = { value: v };
  }
  return out;
}

function fromFnMap(map) {
  const out = [];
  for (const [k, v] of Object.entries(map || {})) {
    if (v && v.multiValue) for (const m of v.multiValue) out.push([k, String(m.value)]);
    else if (v && v.value !== undefined) out.push([k, String(v.value)]);
  }
  return out;
}

function fnRequest(req) {
  return {
    method: req.method, uri: req.uri,
    querystring: toFnMap(req.query),
    headers: toFnMap(Object.entries(req.headers).filter(([k]) => k !== 'cookie')),
    cookies: toFnMap(req.cookies),
  };
}

function fromFnRequest(r, base) {
  const headers = Object.fromEntries(fromFnMap(r.headers).map(([k, v]) => [k.toLowerCase(), v]));
  return { ...base, method: r.method || base.method, uri: r.uri, query: fromFnMap(r.querystring),
           headers, cookies: fromFnMap(r.cookies) };
}

// Lambda@Edge shape: {name: [{key, value}]}, querystring as a string.
function toLambdaHeaders(headers) {
  return Object.fromEntries(Object.entries(headers).map(([k, v]) => [k, [{ key: k, value: v }]]));
}

export function fromLambdaHeaders(headers) {
  return Object.fromEntries(Object.entries(headers || {}).map(
    ([k, v]) => [k.toLowerCase(), Array.isArray(v) ? v.map((x) => x.value).join(', ') : String(v && v.value !== undefined ? v.value : v)]));
}

const fnHeaders = (headers) => toFnMap(Object.entries(headers));
const fromFnHeaders = (map) => Object.fromEntries(fromFnMap(map).map(([k, v]) => [k.toLowerCase(), v]));

export const requestUrl = (req) => req.uri + (req.query.length ? `?${encodeQuery(req.query)}` : '');

// ---------------------------------------------------------------- loading
export async function loadDistribution(opts) {
  const dir = opts.snapshot;
  const missing = ['snapshot.json', 'distribution.json'].filter((f) => !fs.existsSync(path.join(dir, f)));
  if (missing.length) {
    throw new Error(`${dir} has no CloudFront snapshot (${missing.join(', ')} missing). Take one with: fixtures/fetch_cloudfront.py`);
  }
  const snapshot = readJson(path.join(dir, 'snapshot.json'));
  const dist = readJson(path.join(dir, 'distribution.json'));
  const policiesFile = path.join(dir, 'policies.json');
  let overlay = opts.overlay || null;
  let overlayDir = HERE;
  if (typeof overlay === 'string') {
    overlayDir = path.dirname(path.resolve(overlay));
    overlay = readJson(overlay);
  }
  const { config, policies } = applyOverlay(dist.DistributionConfig, fs.existsSync(policiesFile) ? readJson(policiesFile) : null, overlay);

  fs.mkdirSync(opts.workDir, { recursive: true });
  const runtimeUrl = pathToFileURL(path.join(HERE, 'cf-runtime.js')).href;
  const runtime = await import(runtimeUrl);

  // Every function a behavior uses, plus those the snapshot lists.
  const used = new Set(snapshot.functions || []);
  for (const b of [config.DefaultCacheBehavior || {}, ...items(config.CacheBehaviors)]) {
    for (const a of items(b.FunctionAssociations)) used.add(functionName(a.FunctionARN));
  }
  const local = opts.functionFiles || {};
  if (local[''] && used.size !== 1) {
    throw new Error(`--function needs NAME=FILE: the distribution uses ${[...used].join(', ') || 'no function'}`);
  }
  for (const name of Object.keys(local)) {
    if (name && !used.has(name)) throw new Error(`--function: no function ${name} in the distribution`);
  }
  const overlayFns = (overlay && overlay.functions) || {};
  const functions = {};
  for (const name of used) {
    const source = local[name] || local[''] || (overlayFns[name] && path.resolve(overlayDir, overlayFns[name]))
      || path.join(dir, 'functions', `${name}.js`);
    if (!fs.existsSync(source)) throw new Error(`function ${name}: no code at ${source} (refresh the snapshot, or give it with --function / the overlay)`);
    const published = source === path.join(dir, 'functions', `${name}.js`);
    if (!published && opts.log) opts.log(`${name} runs ${source}, not the published code`);
    let code = fs.readFileSync(source, 'utf8');
    // Two edits, both mechanical: point the runtime import at the shim, and export the handler
    // (a published function is invoked by name, so it exports nothing).
    code = code.replace(/from\s*["']cloudfront["']/g, `from ${JSON.stringify(runtimeUrl)}`);
    if (!/\bexport\s*[{d]/.test(code)) code += '\nexport { handler };\n';
    const file = path.join(opts.workDir, `cf-fn-${name}.mjs`);
    fs.writeFileSync(file, code, { mode: 0o600 });
    const mod = await import(pathToFileURL(file).href + `?v=${Date.now()}`);
    const arn = Object.keys(snapshot.stores || {}).find((a) => snapshot.stores[a] === name);
    const store = arn && fs.existsSync(path.join(dir, 'kvs', `${arn.split('/').pop()}.json`))
      ? readJson(path.join(dir, 'kvs', `${arn.split('/').pop()}.json`)) : {};
    functions[name] = { handler: mod.handler, store: { ...store, ...((overlay && overlay.kvs) || {})[name], ...(opts.kvsSet || {}) },
                        arn, source, published };
  }

  const lambdas = {};
  const lambdaDirs = opts.lambdaDirs || {};
  const declared = { ...(snapshot.lambdas || {}) };
  for (const [arn, meta] of Object.entries((overlay && overlay.lambdas) || {})) {
    declared[arn] = { ...meta, dir: meta.dir && path.resolve(overlayDir, meta.dir), published: false };
  }
  for (const [arn, meta] of Object.entries(declared)) {
    const name = meta.name || arn.split(':function:').pop().split(':')[0];
    const codeDir = lambdaDirs[name] || (meta.dir && path.resolve(dir, meta.dir));
    lambdas[arn] = { ...meta, name, version: meta.version || arn.split(':').pop(), dir: codeDir,
                     published: meta.published !== false && !lambdaDirs[name], handler: meta.handler || 'index.handler', fn: null };
  }
  return { snapshot, config, policies, functions, lambdas, runtime,
           domain: dist.DomainName || '', id: snapshot.distribution_id };
}

function lambdaHandler(meta) {
  if (!meta.fn) {
    const [file, exported] = meta.handler.split('.');
    const code = path.join(meta.dir || '', `${file}.js`);
    if (!meta.dir || !fs.existsSync(code)) throw new Error(`Lambda@Edge ${meta.name}:${meta.version} has no code at ${code}: refresh the snapshot`);
    const mod = require(code);
    if (typeof mod[exported] !== 'function') throw new Error(`${code} exports no ${exported}()`);
    meta.fn = mod[exported];
  }
  return meta.fn;
}

// ---------------------------------------------------------------- running code
function capture() {
  const logs = [];
  const saved = { log: console.log, info: console.info, warn: console.warn, error: console.error };
  for (const k of Object.keys(saved)) console[k] = (...args) => logs.push(args.map((a) => (typeof a === 'string' ? a : JSON.stringify(a))).join(' '));
  const restore = () => Object.assign(console, saved);
  return { logs, restore };
}

async function runFunction(dist, name, event, kvsOverrides) {
  const fn = dist.functions[name];
  if (!fn) throw new Error(`no code for function ${name}`);
  dist.runtime.loadStore(withOverrides(fn.store, kvsOverrides));
  const c = capture();
  const started = Date.now();
  try {
    const result = await fn.handler(event);
    return { result, logs: c.logs, ms: Date.now() - started, kvs: dist.runtime.takeReads(), origin: dist.runtime.takeOriginUpdates() };
  } catch (err) {
    return { error: String((err && err.stack) || err).split('\n').slice(0, 3).join(' '), logs: c.logs, ms: Date.now() - started,
             kvs: dist.runtime.takeReads(), origin: dist.runtime.takeOriginUpdates() };
  } finally {
    c.restore();
  }
}

async function runLambda(meta, event) {
  const c = capture();
  const started = Date.now();
  try {
    const handler = lambdaHandler(meta);
    const result = await Promise.race([
      new Promise((resolve, reject) => {
        const maybe = handler(event, { functionName: meta.name, functionVersion: meta.version },
                              (err, res) => (err ? reject(err) : resolve(res)));
        if (maybe && typeof maybe.then === 'function') maybe.then(resolve, reject);
      }),
      new Promise((_, reject) => setTimeout(() => reject(new Error(`timed out after ${LAMBDA_TIMEOUT_MS} ms`)), LAMBDA_TIMEOUT_MS).unref()),
    ]);
    return { result, logs: c.logs, ms: Date.now() - started };
  } catch (err) {
    return { error: String((err && err.stack) || err).split('\n').slice(0, 3).join(' '), logs: c.logs, ms: Date.now() - started };
  } finally {
    c.restore();
  }
}

// Per-request store overrides; null deletes an entry.
export const withOverrides = (store, overrides) => Object.fromEntries(
  Object.entries({ ...store, ...(overrides || {}) }).filter(([, v]) => v !== null));

function decodeBody(body, encoding) {
  if (body === undefined || body === null) return '';
  if (encoding !== 'base64') return String(body);
  const raw = Buffer.from(body, 'base64');
  try {
    return (raw[0] === 0x1f && raw[1] === 0x8b ? zlib.gunzipSync(raw) : raw).toString('utf8');
  } catch {
    return raw.toString('utf8');
  }
}

function textBody(buf, headers) {
  if (!buf || !buf.length) return '';
  const type = (headers['content-type'] || '').toLowerCase();
  const texty = /text|json|xml|mpegurl|dash|javascript/.test(type) || !type;
  if (!texty) return `(${buf.length} bytes of ${type})`;
  const s = buf.toString('utf8');
  return s.length > BODY_LIMIT ? `${s.slice(0, BODY_LIMIT)}\n… (${s.length - BODY_LIMIT} more bytes)` : s;
}

export const redactHeaders = (headers, mark = SECRET_MARK) => Object.fromEntries(
  Object.entries(headers || {}).map(([k, v]) => [k, SECRET_HEADER_RE.test(k) || v === WIRE_SECRET ? mark : v]));

// ---------------------------------------------------------------- origin fetch
function fetchUrl(target, method, headers, timeout = 30000) {
  const lib = target.startsWith('https:') ? https : http;
  return new Promise((resolve, reject) => {
    const req = lib.request(target, { method, headers, timeout }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        let body = Buffer.concat(chunks);
        const h = { ...res.headers };
        const enc = (h['content-encoding'] || '').toLowerCase();
        try {        // keep bodies readable: a function or the next hop sees the decoded manifest
          if (enc === 'gzip') body = zlib.gunzipSync(body);
          else if (enc === 'br') body = zlib.brotliDecompressSync(body);
          else if (enc === 'deflate') body = zlib.inflateSync(body);
          if (enc) delete h['content-encoding'];
        } catch { /* leave it as received */ }
        delete h['content-length'];
        delete h['transfer-encoding'];
        delete h['x-cf-simulate'];
        resolve({ status: res.statusCode, headers: h, body });
      });
    });
    req.on('timeout', () => req.destroy(new Error(`${target} timed out`)));
    req.on('error', reject);
    req.end();
  });
}

// ---------------------------------------------------------------- the request cycle
// viewer: {method, url: '/path?query', headers: {lowercase: value}, ip}
// opts: {mode: 'proxy'|'trace', origin: 'http://host:port' sends every origin fetch there (Host
//        stays the real origin's, secret custom headers become placeholders), host, kvs (per-request
//        store overrides), viewerCountry, viewerAsn}
export async function handle(dist, viewer, opts = {}) {
  const proxy = opts.mode === 'proxy';
  const u = new URL(viewer.url, 'http://localhost');
  let uri;
  try { uri = decodeURIComponent(u.pathname); } catch { uri = u.pathname; }
  const headers = {};
  for (const [k, v] of Object.entries(viewer.headers || {})) {
    const name = k.toLowerCase();
    if (HOP_HEADERS.has(name) || name === 'host' || name.startsWith('x-cf-simulate')) continue;
    headers[name] = Array.isArray(v) ? v.join(', ') : String(v);
  }
  headers.host = opts.host || (dist.snapshot.aliases && dist.snapshot.aliases[0]) || dist.domain || 'localhost';
  // The viewer facts a function reads. CloudFront derives them from the connection and its geo
  // database; here they come from options, overridable per request with the same headers.
  if (!headers['cloudfront-viewer-country']) headers['cloudfront-viewer-country'] = opts.viewerCountry || 'FR';
  if (!headers['cloudfront-viewer-asn']) headers['cloudfront-viewer-asn'] = String(opts.viewerAsn ?? '0');
  const ip = (headers['cloudfront-viewer-address'] && headers['cloudfront-viewer-address'].split(':')[0]) || viewer.ip || '127.0.0.1';

  let req = { method: viewer.method || 'GET', uri, query: parseQuery(u.search.slice(1)), headers,
              cookies: parseCookies(headers.cookie) };
  const selected = selectBehavior(dist.config, uri);
  const behavior = selected.behavior;
  const assoc = associations(behavior);
  const cachePolicy = cachePolicyFor(behavior, dist.policies);
  const originPolicy = originPolicyFor(behavior, dist.policies);
  const resolved = resolveOrigin(dist.config, behavior.TargetOriginId);
  let origin = resolved.origins[0] ? { ...resolved.origins[0] } : null;
  const requestId = `sim-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const context = (eventType) => ({ distributionDomainName: dist.domain || headers.host, distributionId: dist.id,
                                    eventType, requestId });

  const trace = {
    engine: 'cf-simulate', mode: proxy ? 'proxy' : 'trace',
    distribution: { id: dist.id, domain: dist.domain, host: headers.host },
    received: { method: req.method, url: viewer.url, headers: { ...headers } },
    behavior: {
      path_pattern: selected.pathPattern, index: selected.index, is_default: selected.isDefault,
      target: behavior.TargetOriginId,
      cache_policy: cachePolicy.id ? { id: cachePolicy.id, name: cachePolicy.config && cachePolicy.config.Name,
                                       known: !!cachePolicy.config, ttl: ttls(cachePolicy.config),
                                       ...describePolicy(cachePolicy) } : null,
      origin_request_policy: originPolicy ? { id: originPolicy.id, name: originPolicy.config && originPolicy.config.Name,
                                              known: !!originPolicy.config, ...describePolicy(originPolicy, true) } : null,
      associations: Object.fromEntries(Object.entries(assoc).map(([ev, a]) => [ev, a.kind === 'function'
        ? { kind: 'function', name: a.name, published: (dist.functions[a.name] || {}).published !== false }
        : { kind: 'lambda', name: (dist.lambdas[a.arn] || {}).name || a.arn, version: (dist.lambdas[a.arn] || {}).version,
            published: (dist.lambdas[a.arn] || {}).published !== false }])),
    },
    origin: originView(origin, resolved),
    events: [],
    // legacy fields (tiktok run's e2e tests read them)
    client_response: { status_code: 200, headers: {} },
    function: { name: assoc['viewer-request'] && assoc['viewer-request'].kind === 'function' ? assoc['viewer-request'].name : null,
                event_type: 'viewer-request', returned: null },
    request: null, kvs: [], logs: [],
    cache: null, origin_request: null, origin_response: null, stored_response: null, response: null,
  };
  const finish = (response, from) => {
    trace.response = response ? { ...response, from } : null;
    if (response) trace.client_response = { status_code: response.status, headers: response.headers };
    trace.request = trace.request || { uri: req.uri, querystring: Object.fromEntries(req.query) };
    return trace;
  };

  // 2. viewer-request
  const vr = assoc['viewer-request'];
  if (vr) {
    const ev = await runEvent(dist, 'viewer-request', vr, { req, origin, ip, context, kvs: opts.kvs, run: true });
    trace.events.push(ev.record);
    if (vr.kind === 'function') {
      trace.function.returned = ev.record.returned;
      trace.kvs = ev.record.kvs || [];
      trace.logs = ev.record.logs || [];
    }
    if (ev.record.returned === 'error') {
      trace.error = ev.record.error;
      return finish({ status: 503, headers: {}, body: `${vr.kind === 'function' ? 'CloudFront Function' : 'Lambda@Edge'} error\n` }, 'error');
    }
    if (ev.response) return finish(ev.response, 'viewer-request');
    req = ev.req;
    if (ev.origin) {
      trace.origin = { ...originView(ev.origin, resolved, ev.record.origin_update), configured: origin.domain };
      origin = ev.origin;
    }
  } else {
    trace.function.returned = 'none';
  }
  trace.request = { uri: req.uri, querystring: Object.fromEntries(req.query) };

  // 3. cache key
  const key = cacheKey(cachePolicy, req);
  const t = ttls(cachePolicy.config);
  trace.cache = {
    key: key ? key.key : null,
    lookup: !!(t && t.max > 0),
    why: !cachePolicy.config ? 'cache policy not in the snapshot' : t.max > 0 ? '' : 'MaxTTL 0: CloudFront caches nothing on this behavior',
  };

  // 4. origin request
  const fwd = forwarded(cachePolicy, originPolicy, req);
  if (!fwd || !origin) {
    trace.error = !origin ? `behavior targets unknown origin ${behavior.TargetOriginId}` : null;
    return finish(proxy ? { status: 502, headers: {}, body: trace.error || 'cache policy not in the snapshot\n' } : null, 'error');
  }
  let oreq = originRequest(req, fwd, origin, ip, opts);
  trace.origin_request = originRequestView(oreq, origin, opts);

  // 5. origin-request Lambda@Edge
  const or = assoc['origin-request'];
  let generated = null;
  if (or) {
    const ev = await runEvent(dist, 'origin-request', or, { req: oreq, origin, ip, context, run: proxy, opts });
    trace.events.push(ev.record);
    if (ev.record.returned === 'error') {
      trace.error = ev.record.error;
      return finish({ status: 503, headers: {}, body: 'Lambda@Edge error\n' }, 'error');
    }
    if (ev.response) generated = ev.response;
    else if (ev.req) {
      oreq = ev.req;
      if (ev.origin) origin = ev.origin;
      trace.origin_request = originRequestView(oreq, origin, opts);
    }
  }
  if (!proxy) return finish(null, 'trace');

  // 6. origin (with failover through the group)
  let response = generated;
  if (!response) {
    const tried = [];
    const candidates = trace.origin.updated ? [origin] : [origin, ...resolved.origins.slice(1).map((o) => ({ ...o }))];
    for (let i = 0; i < candidates.length; i++) {
      const target = candidates[i];
      const r = await fetchOrigin(target, oreq, opts).catch((err) => ({ status: 502, headers: {}, body: Buffer.from(String(err.message)), error: err.message }));
      tried.push({ origin: target.id, domain: target.domain, status: r.status, error: r.error });
      response = { status: r.status, headers: r.headers, body: textBody(r.body, r.headers), raw: r.body };
      const failover = resolved.group && i < candidates.length - 1 && resolved.group.failover.includes(r.status);
      if (!failover) break;
    }
    trace.origin.reached = true;
    trace.origin_response = { status: response.status, headers: response.headers, body: response.body, tried };

    // 7. origin-response Lambda@Edge
    const ors = assoc['origin-response'];
    if (ors) {
      const ev = await runEvent(dist, 'origin-response', ors, { req: oreq, origin, ip, context, run: true, response });
      trace.events.push(ev.record);
      if (ev.record.returned === 'error') {
        trace.error = ev.record.error;
        return finish({ status: 502, headers: {}, body: 'Lambda@Edge error\n' }, 'error');
      }
      if (ev.response) response = { ...response, ...ev.response };
    }
  }
  trace.stored_response = { status: response.status, headers: response.headers };

  // 8. viewer-response
  const vs = assoc['viewer-response'];
  if (vs) {
    const ev = await runEvent(dist, 'viewer-response', vs, { req, origin, ip, context, run: true, response, kvs: opts.kvs });
    trace.events.push(ev.record);
    if (ev.record.returned === 'error') {
      trace.error = ev.record.error;
      return finish({ status: 503, headers: {}, body: 'CloudFront Function error\n' }, 'error');
    }
    if (ev.response) response = { ...response, ...ev.response };
  }
  const { raw, ...out } = response;
  trace._body = raw;
  return finish(out, generated ? 'origin-request' : 'origin');
}

function originView(origin, resolved, update) {
  if (!origin) return { id: null, domain: null, reached: false, target: resolved.target };
  return {
    id: origin.id, domain: origin.domain, path: origin.path, reached: false, target: resolved.target,
    shield: origin.shield, group: resolved.group,
    custom_headers: redactHeaders(origin.customHeaders),
    updated: update || null,
  };
}

function originRequest(req, fwd, origin, ip, opts) {
  const headers = { ...fwd.headers };
  if (!('host' in fwd.headers)) headers.host = origin.domain;
  if (fwd.cookies.length) headers.cookie = fwd.cookies.map(([k, v]) => `${k}=${v}`).join('; ');
  else delete headers.cookie;
  // What every origin request carries, whatever the policies say.
  if (!('user-agent' in fwd.headers)) headers['user-agent'] = 'Amazon CloudFront';
  headers['x-forwarded-for'] = ip;
  headers.via = '1.1 simulated.cloudfront.net (CloudFront)';
  headers['x-amz-cf-id'] = 'simulated';
  delete headers['cloudfront-viewer-address'];
  return { method: req.method, uri: req.uri, query: fwd.query, headers, cookies: fwd.cookies, hostForwarded: 'host' in fwd.headers };
}

// Where an origin fetch really goes: opts.originMap[domain] for that origin, else opts.origin
// for every origin, else the origin itself (null).
function redirectFor(origin, opts) {
  if (!opts) return null;
  return (opts.originMap && origin && opts.originMap[origin.domain]) || opts.origin || null;
}

function originRequestView(oreq, origin, opts) {
  return {
    url: requestUrl(oreq), host: oreq.headers.host,
    headers: redactHeaders({ ...oreq.headers, ...lowerKeys(origin.customHeaders) }),
    origin: origin.id, domain: origin.domain, redirected_to: redirectFor(origin, opts),
  };
}

const lowerKeys = (h) => Object.fromEntries(Object.entries(h || {}).map(([k, v]) => [k.toLowerCase(), v]));

function originBase(origin, opts) {
  const to = redirectFor(origin, opts);
  if (to) return to.replace(/\/$/, '');
  const port = (origin.protocol === 'https' && origin.port !== 443) || (origin.protocol === 'http' && origin.port !== 80) ? `:${origin.port}` : '';
  return `${origin.protocol}://${origin.domain}${port}`;
}

async function fetchOrigin(origin, oreq, opts) {
  const custom = lowerKeys(origin.customHeaders);
  const headers = { ...oreq.headers, ...(redirectFor(origin, opts) ? redactHeaders(custom, WIRE_SECRET) : custom) };
  if (!oreq.hostForwarded) headers.host = origin.domain;      // a failover member is asked as itself
  return fetchUrl(`${originBase(origin, opts)}${origin.path || ''}${requestUrl(oreq)}`, oreq.method, headers);
}

// The origin a Lambda@Edge event names; a redirected origin is the local stub, over plain HTTP.
function lambdaOrigin(origin, opts) {
  const to = redirectFor(origin, opts);
  const custom = Object.fromEntries(Object.entries(lowerKeys(origin.customHeaders)).map(
    ([k, v]) => [k, [{ key: k, value: to && SECRET_HEADER_RE.test(k) ? WIRE_SECRET : v }]]));
  if (origin.s3 && !to) return { s3: { domainName: origin.domain, path: origin.path, authMethod: 'none', customHeaders: custom } };
  let domainName = origin.domain;
  let protocol = origin.protocol;
  let port = origin.port;
  if (to) {
    const o = new URL(to);
    domainName = o.host;
    protocol = o.protocol.replace(':', '');
    port = Number(o.port) || (protocol === 'https' ? 443 : 80);
  }
  return { custom: { domainName, port, protocol, path: origin.path || '', sslProtocols: ['TLSv1.2'], readTimeout: 30,
                     keepaliveTimeout: 5, customHeaders: custom } };
}

function lambdaRequest(req, origin, ip, opts, withOrigin) {
  const r = { clientIp: ip, method: req.method, uri: req.uri, querystring: encodeQuery(req.query),
              headers: toLambdaHeaders(req.headers) };
  if (withOrigin && origin) r.origin = lambdaOrigin(origin, opts);
  return r;
}

function lambdaResponse(r) {
  return { status: String(r.status), statusDescription: '', headers: toLambdaHeaders(r.headers || {}) };
}

// Run one event's code. Returns {record, req?, response?, origin?}.
async function runEvent(dist, stage, a, ctx) {
  const { req, origin, ip, context } = ctx;
  const meta = a.kind === 'lambda' ? dist.lambdas[a.arn] : null;
  const record = { stage, kind: a.kind, name: a.kind === 'function' ? a.name : (meta && meta.name) || a.arn,
                   version: meta ? meta.version : undefined,
                   published: a.kind === 'function' ? (dist.functions[a.name] || {}).published !== false : !meta || meta.published,
                   source: a.kind === 'function' ? (dist.functions[a.name] || {}).source
                     : meta && meta.dir ? path.join(meta.dir, `${meta.handler.split('.')[0]}.js`) : undefined };
  if (!ctx.run) {
    return { record: { ...record, returned: 'skipped', why: 'trace mode: the origin is not contacted' }, req };
  }
  if (a.kind === 'lambda' && !meta) {
    return { record: { ...record, returned: 'error', error: `Lambda@Edge ${a.arn} is not in the snapshot: refresh it` } };
  }
  const response = ctx.response;
  let ran;
  if (a.kind === 'function') {
    const event = { version: '1.0', context: context(stage), viewer: { ip }, request: fnRequest(req) };
    if (response) {
      event.response = { statusCode: response.status, statusDescription: '', headers: fnHeaders(response.headers || {}), cookies: {} };
    }
    ran = await runFunction(dist, a.name, event, ctx.kvs);
    Object.assign(record, { ms: ran.ms, logs: ran.logs, kvs: ran.kvs });
    if (ran.origin && ran.origin.length) record.origin_update = ran.origin;
    if (ran.error) return { record: { ...record, returned: 'error', error: ran.error } };
    const result = ran.result;
    if (response) {
      const out = result || event.response;
      const r = { status: Number(out.statusCode || response.status), headers: fromFnHeaders(out.headers) };
      return { record: { ...record, returned: 'response', response: { status: r.status, headers: r.headers } }, response: r };
    }
    if (result && result.statusCode !== undefined) {
      const r = { status: Number(result.statusCode), headers: fromFnHeaders(result.headers),
                  body: result.body && typeof result.body === 'object' ? decodeBody(result.body.data, result.body.encoding) : result.body || '' };
      return { record: { ...record, returned: 'response', response: r }, response: r };
    }
    const next = fromFnRequest(result || event.request, req);
    const moved = applyOriginUpdates(dist, origin, ran.origin);
    return { record: { ...record, returned: 'request', request: { url: requestUrl(next), headers: next.headers } }, req: next, origin: moved };
  }

  // Lambda@Edge
  const cf = { config: { distributionDomainName: context(stage).distributionDomainName, distributionId: dist.id,
                         eventType: stage, requestId: context(stage).requestId },
               request: lambdaRequest(req, origin, ip, ctx.opts, stage === 'origin-request') };
  if (response) cf.response = lambdaResponse(response);
  ran = await runLambda(meta, { Records: [{ cf }] });
  Object.assign(record, { ms: ran.ms, logs: ran.logs });
  if (ran.error) return { record: { ...record, returned: 'error', error: ran.error } };
  const result = ran.result || {};
  if (response) {
    const r = { status: Number(result.status || response.status), headers: result.headers ? fromLambdaHeaders(result.headers) : response.headers };
    if (result.body !== undefined) r.body = decodeBody(result.body, result.bodyEncoding);
    return { record: { ...record, returned: 'response', response: { status: r.status, headers: r.headers } }, response: r };
  }
  if (result.status !== undefined) {
    const r = { status: Number(result.status), headers: fromLambdaHeaders(result.headers), body: decodeBody(result.body, result.bodyEncoding) };
    return { record: { ...record, returned: 'response', response: r }, response: r };
  }
  const next = { ...req, uri: result.uri || req.uri, query: parseQuery(result.querystring || ''),
                 headers: result.headers ? fromLambdaHeaders(result.headers) : req.headers };
  let moved = null;
  const o = result.origin && (result.origin.custom || result.origin.s3);
  if (o && !(redirectFor(origin, ctx.opts) && o.domainName === lambdaOrigin(origin, ctx.opts).custom?.domainName)) {
    moved = { ...origin, domain: o.domainName, path: o.path || '', protocol: o.protocol || origin.protocol, port: o.port || origin.port };
  }
  return { record: { ...record, returned: 'request', request: { url: requestUrl(next), headers: redactHeaders(next.headers) },
                     origin_update: moved ? [{ op: 'origin', domainName: moved.domain }] : undefined },
           req: next, origin: moved };
}

// cf.updateRequestOrigin / cf.selectRequestOriginById, applied in call order: an update patches
// the origin the behavior chose (what it does not name stays), a select switches to another one.
function applyOriginUpdates(dist, origin, updates) {
  if (!updates || !updates.length) return null;
  let o = { ...origin };
  for (const u of updates) {
    if (u.op === 'select') {
      const found = describeOrigin(originById(dist.config, u.id));
      if (!found) throw new Error(`selectRequestOriginById: no origin ${u.id}`);
      o = found;
    } else if (u.op === 'update') {
      const p = u.params || {};
      if (p.domainName) o.domain = p.domainName;
      if (p.originPath !== undefined) o.path = p.originPath;
      if (p.customHeaders) o.customHeaders = { ...o.customHeaders, ...p.customHeaders };
      if (p.originProtocolPolicy) o.protocol = p.originProtocolPolicy === 'http-only' ? 'http' : 'https';
      if (p.port) o.port = p.port;
      o.s3 = false;
    }
  }
  return o;
}
