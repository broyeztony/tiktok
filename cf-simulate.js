#!/usr/bin/env node
// cf-simulate.js — what `falco simulate` is for the Fastly edge, for a CloudFront distribution.
//
// Replays a real CloudFront distribution locally from the snapshot fetch_cloudfront.py takes:
// behaviors, cache and origin request policies, origins and origin groups, the *published*
// CloudFront Functions and their key-value stores, the deployed Lambda@Edge bundles, on every
// event (viewer-request, origin-request, origin-response, viewer-response). The edge and the middle
// are the same engine (cf-engine.js) on two snapshots.
//
// Usage:
//   cf-simulate.js [--snapshot DIR] [--port 3125] [--proxy] [--origin URL] [--origin-map DOMAIN=URL]... [--overlay FILE]
//                  [--function [NAME=]FILE] [--lambda NAME=DIR] [--kvs-set k=v] [--host NAME]
//                  [--viewer-country FR] [--viewer-asn 0] [--work-dir DIR]
//
// Without --proxy it answers 200 with a JSON trace and contacts no origin, like falco's trace
// mode: the edge decision is client_response.status_code. With --proxy the request goes all the
// way: the origin is fetched and its answer returned, with the routing facts in x-cf-simulate.
// --origin sends every origin fetch (and every Lambda@Edge origin) to URL instead, e.g. a local
// stub or the next simulated hop; Host stays the real origin's and secret custom headers become
// placeholders. --origin-map DOMAIN=URL does the same for the origin with that domain only, and
// wins over --origin, e.g. the middle simulator for the middle, a stub for every other origin. --overlay patches the snapshot with what is not deployed yet (see cf-engine.js).
// --function / --lambda run a local build in place of the deployed code. Per request:
//   x-cf-simulate-kvs: {"key": "value"|null}   store overrides (null deletes the entry)
//   x-cf-simulate-mode: trace|proxy            this request only
// GET /__cf-simulate/traces returns the full traces of the requests since the last call.
import fs from 'fs';
import http from 'http';
import os from 'os';
import path from 'path';
import { fileURLToPath } from 'url';
import { handle, loadDistribution } from './cf-engine.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const KEEP_TRACES = 50;

function parseArgs(argv) {
  const opts = {
    snapshot: path.join(process.env.STREAM_ROUTER || path.join(os.homedir(), 'Documents', 'stream-router'), 'integration-tests', 'fixtures', 'cloudfront'),
    workDir: path.join(HERE, '.local'),
    port: 3125, proxy: false, host: null, viewerCountry: 'FR', viewerAsn: '0', kvsSet: {},
    functionFiles: {}, lambdaDirs: {}, origin: null, originMap: {}, overlay: null,
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    const next = () => argv[++i];
    if (arg === '--snapshot') opts.snapshot = next();
    else if (arg === '--work-dir') opts.workDir = next();
    else if (arg === '--port') opts.port = parseInt(next(), 10);
    else if (arg === '--proxy') opts.proxy = true;
    else if (arg === '--origin') opts.origin = next();
    else if (arg === '--origin-map') {
      const value = next(); const eq = value.indexOf('=');
      if (eq <= 0) { console.error('--origin-map needs DOMAIN=URL'); process.exit(2); }
      opts.originMap[value.slice(0, eq)] = value.slice(eq + 1);
    }
    else if (arg === '--overlay') opts.overlay = next();
    else if (arg === '--host') opts.host = next();
    else if (arg === '--viewer-country') opts.viewerCountry = next();
    else if (arg === '--viewer-asn') opts.viewerAsn = next();
    else if (arg === '--kvs-set') { const [k, ...v] = next().split('='); opts.kvsSet[k] = v.join('='); }
    else if (arg === '--function') {
      const value = next(); const eq = value.indexOf('=');
      // A path may contain '=', a function name never contains '/': split only on NAME=FILE.
      if (eq > 0 && !value.slice(0, eq).includes('/')) opts.functionFiles[value.slice(0, eq)] = value.slice(eq + 1);
      else opts.functionFiles[''] = value;
    }
    else if (arg === '--lambda') {
      const value = next(); const eq = value.indexOf('=');
      if (eq <= 0) { console.error('--lambda needs NAME=DIR'); process.exit(2); }
      opts.lambdaDirs[value.slice(0, eq)] = value.slice(eq + 1);
    }
    else if (arg === '-h' || arg === '--help') { console.log(fs.readFileSync(fileURLToPath(import.meta.url), 'utf8').split('\n').slice(1, 25).join('\n').replace(/^\/\/ ?/gm, '')); process.exit(0); }
    else { console.error(`unknown option: ${arg}`); process.exit(2); }
  }
  return opts;
}

// Per-request store overrides, so one test can flip a flag (token_config, geo_filter_enabled)
// without restarting the simulator or affecting the requests around it. null deletes an entry.
function requestKvs(req) {
  const raw = req.headers['x-cf-simulate-kvs'];
  if (!raw) return {};
  const parsed = JSON.parse(raw);
  return Object.fromEntries(Object.entries(parsed).map(
    ([k, v]) => [k, v === null || typeof v === 'string' ? v : JSON.stringify(v)]));
}

// In proxy mode the body is the origin's, so the routing facts a trace would carry ride along in
// a header instead: which behavior matched, which origin it targets, what the function did.
function summaryHeader(trace) {
  const { behavior, origin, function: fn, request } = trace;
  return { 'x-cf-simulate': JSON.stringify({ behavior: { path_pattern: behavior.path_pattern, index: behavior.index,
                                                         is_default: behavior.is_default },
                                             origin: { id: origin.id, domain: origin.domain, reached: origin.reached },
                                             function: fn, request }) };
}

function send(res, status, headers, body) {
  const safe = { ...headers };
  delete safe['content-encoding'];      // bodies are already decoded by the time we relay them
  delete safe['transfer-encoding'];
  delete safe['content-length'];
  delete safe.connection;
  res.writeHead(status, safe);
  res.end(body);
}

async function serve(req, res, dist, opts, traces) {
  const mode = req.headers['x-cf-simulate-mode'] || (opts.proxy ? 'proxy' : 'trace');
  const trace = await handle(dist, {
    method: req.method, url: req.url, headers: req.headers,
    ip: (req.socket.remoteAddress || '').replace(/^::ffff:/, ''),
  }, { mode, origin: opts.origin, originMap: opts.originMap, host: opts.host, kvs: requestKvs(req),
       viewerCountry: opts.viewerCountry, viewerAsn: opts.viewerAsn });
  const body = trace._body;
  delete trace._body;
  traces.push(trace);
  if (traces.length > KEEP_TRACES) traces.shift();
  if (mode !== 'proxy') return send(res, 200, { 'content-type': 'application/json' }, JSON.stringify(trace, null, 2));
  const r = trace.response || { status: 502, headers: {}, body: trace.error || 'no response' };
  return send(res, r.status, { ...r.headers, ...summaryHeader(trace) }, body !== undefined ? body : (r.body || ''));
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const dist = await loadDistribution({ ...opts, log: (m) => console.error(`cf-simulate: ${m}`) });
  const stores = Object.values(dist.functions).filter((f) => f.arn).length;
  const behaviors = ((dist.config.CacheBehaviors && dist.config.CacheBehaviors.Items) || []).length + 1;
  const traces = [];

  // One request at a time: the function reads its store through module state, as at the edge.
  let queue = Promise.resolve();
  const server = http.createServer((req, res) => {
    if (req.url === '/__cf-simulate/traces') {
      return send(res, 200, { 'content-type': 'application/json' }, JSON.stringify(traces.splice(0)));
    }
    queue = queue.then(() => serve(req, res, dist, opts, traces)).catch((err) => {
      console.error(err);
      if (!res.headersSent) send(res, 500, { 'content-type': 'text/plain' }, String(err));
    });
  });
  server.listen(opts.port, '127.0.0.1', () => {
    console.error(`cf-simulate: ${dist.id} (${dist.snapshot.stage}) on http://127.0.0.1:${opts.port} — `
                  + `${behaviors} behaviors, ${Object.keys(dist.functions).length} function(s), `
                  + `${Object.keys(dist.lambdas).length} Lambda@Edge, ${stores} store(s), `
                  + `${opts.proxy ? `proxying to ${opts.origin || 'the real origins'}` : 'trace mode, no origin contacted'}`
                  + `${opts.overlay ? `, overlay ${opts.overlay}` : ''}`);
  });
}

main().catch((err) => { console.error(`cf-simulate: ${err.message}`); process.exit(1); });
