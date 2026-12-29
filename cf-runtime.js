// cf-runtime.js — the slice of the cloudfront-js-2.0 runtime the published functions import.
//
// A published function starts with `import cf from "cloudfront"`, a specifier that exists only
// inside CloudFront. cf-simulate.js rewrites it to this file. Everything else the function uses
// (crypto, Buffer, console, JSON) is Node's own and behaves the same.
//
// The store is module state because the function calls cf.kvs() once at import time, exactly as
// it does at the edge. cf-simulate.js serialises requests, so a read log belongs to one request.
// Origin changes (cf.updateRequestOrigin, cf.selectRequestOriginById) are recorded the same way and
// applied by cf-engine.js once the function returns, as CloudFront does.
const state = { data: {}, reads: [], origin: [] };

export function loadStore(data) {
  state.data = data || {};
  state.reads = [];
  state.origin = [];
}

export function takeOriginUpdates() {
  const updates = state.origin;
  state.origin = [];
  return updates;
}

export function takeReads() {
  const reads = state.reads;
  state.reads = [];
  return reads;
}

const kvs = {
  async get(key) {
    const found = Object.prototype.hasOwnProperty.call(state.data, key);
    state.reads.push({ key, found });
    // The real store rejects on a missing key and the function's getKVS() catches that, turning
    // it into ''. Resolving null instead would hide any code that stops catching.
    if (!found) throw new Error(`KeyValueStore: key not found: ${key}`);
    return state.data[key];
  },

  async exists(key) {
    const found = Object.prototype.hasOwnProperty.call(state.data, key);
    state.reads.push({ key, found, op: 'exists' });
    return found;
  },

  async meta() {
    return { keyCount: Object.keys(state.data).length };
  },
};

export function updateRequestOrigin(params) {
  if (!params || typeof params !== 'object') throw new Error('updateRequestOrigin: an object is required');
  state.origin.push({ op: 'update', params: JSON.parse(JSON.stringify(params)) });
}

export function selectRequestOriginById(id) {
  if (typeof id !== 'string' || !id) throw new Error('selectRequestOriginById: an origin id is required');
  state.origin.push({ op: 'select', id });
}

export function createRequestOriginGroup() {
  throw new Error('createRequestOriginGroup is not simulated');
}

export default { kvs: () => kvs, updateRequestOrigin, selectRequestOriginById, createRequestOriginGroup };
