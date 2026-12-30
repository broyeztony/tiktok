// tiktok explorer — one request on one setup (a base profile + its What-If): its verdict, its path on the topology,
// every step in an inspector, and the playback behind it. Compare runs the same request on two setups, A and B.
// Vanilla JS, no build. The server (explorer/server.py) runs private Tracer engines and returns verdicts.
'use strict';

const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const NS = 'http://www.w3.org/2000/svg';
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const mask = (s) => String(s ?? '').replace(/eyJ[\w-]+\.[\w-]+\.[\w-]+/g, '⟨SID⟩');
const tone = (code) => (!code ? 'none' : code < 300 ? 'ok' : code < 400 ? 'warn' : 'bad');
const clone = (o) => JSON.parse(JSON.stringify(o ?? {}));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const str = (v) => (v === undefined || v === null ? '' : typeof v === 'string' ? v : JSON.stringify(v));
const VECTOR = /^\d+(\.\d+)+$/;
const ORDER = { nominal: 0, protected: 1, legacy: 2, 'protected-legacy': 3 };
const SIM = { yes: 'simulated by the local engines', stub: 'answered by the stub origin (real with origin: real)',
  twin: 'simulated in another bundle of the base', no: 'not simulated: shown from the snapshots' };
const SECRET = /key|secret|auth|rng|jwt_input|token$/i;          // values the page masks until the eye is pressed
const TOKENS = { asis: 'as in URL', fresh: 'fresh (minted now)', unknown_key: 'forged: unknown key', tampered: 'forged: tampered',
  expired: 'expired', no_exp: 'no exp claim', other_ip: 'other IP', no_geo_ip: 'no geo.ip claim', other_path: 'other path',
  no_r_hash: 'no r_hash claim', absent: 'none' };
const ENTRIES = { sr: 'sr', 'legacy-sr': 'legacy-sr', 'proxylegacy-sr': 'proxylegacy-sr', dns_failover: 'SR down (DNS failover)' };
const BAN_KINDS = ['ip', 'tok', 'dev', 'acct'];

const state = {
  profiles: null, topo: null, shown: null, pos: {}, cols: [], height: 0, k: 1, tx: 0, ty: 0,
  setup: { base: null }, custom: null, customSetup: null,     // the setup of the next run; the custom profile it came from
  req: { origin: 'stub', faults: {}, segments: [] },          // request options that are not part of a profile
  root: null, view: null, rootA: null, viewA: null, diff: null, compare: false,
  lane: null, step: null, sel: null, replay: {}, configs: {}, reveal: new Set(),
};

async function api(path, body) {
  const res = await fetch(path, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body) } : {});
  const data = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function svg(tag, attrs = {}, ...kids) {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== undefined && v !== null) n.setAttribute(k, v);
  for (const kid of kids) n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  return n;
}

// ---------------------------------------------------------------- JSON merge patches (RFC 7386)
function applyPatch(target, patch) {
  if (patch === null || typeof patch !== 'object' || Array.isArray(patch)) return patch;
  const out = target && typeof target === 'object' && !Array.isArray(target) ? { ...target } : {};
  for (const [k, v] of Object.entries(patch)) {
    if (v === null) delete out[k]; else out[k] = applyPatch(out[k], v);
  }
  return out;
}
function mergePatch(before, after) {           // the patch that turns before into after; undefined when equal
  if (same(before, after)) return undefined;
  const obj = (x) => x && typeof x === 'object' && !Array.isArray(x);
  if (!obj(before) || !obj(after)) return after;
  const out = {};
  for (const k of new Set([...Object.keys(before), ...Object.keys(after)])) {
    if (!(k in after)) out[k] = null;
    else if (!same(before[k], after[k])) out[k] = obj(before[k]) && obj(after[k]) ? mergePatch(before[k], after[k]) : after[k];
  }
  return out;
}

// ---------------------------------------------------------------- setups
function cleanSetup(s) {
  const out = { base: s.base };
  for (const k of ['aspects', 'overrides', 'files', 'git', 'origin_fault']) {
    const v = s[k];
    if (!v) continue;
    const kept = Object.fromEntries(Object.entries(v).filter(([, x]) => x !== undefined && x !== '' &&
      !(x && typeof x === 'object' && !Object.keys(x).length)));
    if (Object.keys(kept).length) out[k] = kept;
  }
  const fastly = out.overrides?.fastly;
  if (fastly) {
    for (const t of Object.keys(fastly)) if (!Object.keys(fastly[t]).length) delete fastly[t];
    if (!Object.keys(fastly).length) delete out.overrides.fastly;
    if (!Object.keys(out.overrides).length) delete out.overrides;
  }
  if (s.fastly_version) out.fastly_version = +s.fastly_version;
  return out;
}
function countChanges(s) {
  const o = s.overrides || {};
  let n = Object.keys(s.aspects || {}).length + Object.keys(s.files || {}).length + Object.keys(s.git || {}).length;
  n += Object.keys(o.stream_router || {}).length + Object.keys(o.cloudfront || {}).length + Object.keys(o.stream_router_secrets || {}).length;
  n += Object.values(o.fastly || {}).reduce((t, e) => t + Object.keys(e).length, 0) + (o.stream_router_wasm ? 1 : 0);
  return n + (s.origin_fault && Object.keys(s.origin_fault).length ? 1 : 0) + (s.fastly_version ? 1 : 0);
}
const dirty = () => !state.custom || !same(cleanSetup(state.setup), cleanSetup(state.customSetup || {}));
function setupLabel(spec) {
  if (spec.custom) return `custom ${spec.custom}`;
  const n = countChanges(spec);
  return spec.base + (n ? ` + What-If (${n})` : '');
}
function refreshSetup() {
  const n = countChanges(state.setup);
  $('#badge').hidden = !n;
  $('#badge').textContent = n;
  const c = $('#custom-name');
  c.hidden = !state.custom;
  c.textContent = state.custom ? `${state.custom}${dirty() ? ' *' : ''}` : '';
  c.title = state.custom ? 'custom profile' + (dirty() ? ', changed since it was loaded' : '') : '';
  if (state.compare) fillCompare();
}

// ---------------------------------------------------------------- profiles and topology
async function loadProfiles() {
  state.profiles = await api('/api/profiles');
  const p = state.profiles;
  $('#token').innerHTML = p.tokens.map((t) => `<option value="${t}">${esc(TOKENS[t] || t)}</option>`).join('');
  $('#entry').innerHTML = '<option value="">from the URL</option>' +
    p.entries.map((e) => `<option value="${e}">${esc(ENTRIES[e] || e)}</option>`).join('');
  const groups = {};
  for (const b of p.bases) (groups[b.tenant] ||= []).push(b);
  $('#base').innerHTML = Object.entries(groups).map(([tenant, list]) => `<optgroup label="${esc(tenant)}">${list.map((b) =>
    `<option value="${esc(b.id)}" ${b.runnable ? '' : 'disabled'} title="${esc(b.reason || b.stale || (b.traits || []).join(', '))}">${
      esc(`${b.env} ${b.service}`)}${b.stale ? ' ⚠' : ''}${b.runnable ? '' : ' — n/a'}</option>`).join('')}</optgroup>`).join('');
}

function baseInfo(id) { return state.profiles?.bases.find((b) => b.id === id) || {}; }

async function setBase(id, keepAspects = true) {
  if (!id) return;
  let aspects = keepAspects ? state.setup.aspects : undefined;
  if (aspects?.pools && !baseInfo(id).protected_configured) { const { pools, ...rest } = aspects; aspects = Object.keys(rest).length ? rest : undefined; }   // no twin: the pools stay as deployed
  state.setup = { base: id, ...(aspects ? { aspects } : {}) };
  state.custom = null; state.customSetup = null;
  $('#base').value = id;
  localStorage.setItem('explorer.base', id);
  refreshSetup();
  api('/api/warm', { setup: state.setup }).catch(() => {});   // its engines start now, not on the first run
  if (!state.root) await show(id);
}

async function show(pid) {
  if (state.shown === pid && state.topo) return;
  state.topo = await api(`/api/topology?profile=${encodeURIComponent(pid)}`);
  state.shown = pid;
  layout(); draw();
  if (!state.root) renderEmpty();
  fit();
}

function layout() {
  const cols = state.topo.columns.filter((c) => state.topo.nodes.some((n) => n.col === c));
  const gap = 140, rowGap = 70;
  const byCol = Object.fromEntries(cols.map((c) => [c, []]));
  for (const n of state.topo.nodes) byCol[n.col]?.push(n);
  byCol.edge?.sort((a, b) => (ORDER[a.tier] ?? 9) - (ORDER[b.tier] ?? 9) || (a.vendor || '').localeCompare(b.vendor || ''));
  const tallest = Math.max(...Object.values(byCol).map((l) => l.length));
  state.pos = {};
  cols.forEach((c, i) => {
    const list = byCol[c];
    const top = ((tallest - list.length) * rowGap) / 2;
    list.forEach((n, j) => { state.pos[n.id] = { x: i * gap, y: 40 + top + j * rowGap }; });
  });
  state.cols = cols.map((c, i) => ({ name: c, x: i * gap }));
  state.height = 40 + tallest * rowGap;
}

function curve(a, b, kind) {
  const p = state.pos[a], q = state.pos[b];
  if (!p || !q) return null;
  if (kind === 'selfcall' || q.x < p.x) {
    const lift = 60 + Math.abs(p.x - q.x) * 0.15;
    return `M${p.x},${p.y - 8} C${p.x},${p.y - lift} ${q.x},${q.y - lift} ${q.x},${q.y - 8}`;
  }
  if (q.x === p.x) return `M${p.x},${p.y + 8} L${q.x},${q.y - 8}`;
  const mx = (p.x + q.x) / 2;
  return `M${p.x + 8},${p.y} C${mx},${p.y} ${mx},${q.y} ${q.x - 8},${q.y}`;
}

function draw() {
  const g = $('#graph');
  g.innerHTML = '';
  const world = svg('g', { id: 'world' });
  g.append(world);
  for (const c of state.cols) world.append(svg('text', { class: 'coltitle', x: c.x, y: 0 }, c.name));
  const links = svg('g', {});
  world.append(links);
  const drawn = new Set();
  for (const l of state.topo.links) {
    const d = curve(l.from, l.to, l.kind);
    if (!d) continue;
    drawn.add(`${l.from}>${l.to}`);
    links.append(svg('path', { class: `link ${l.kind}`, d, 'data-from': l.from, 'data-to': l.to }));
    if (l.from === 'sr' && l.label && l.kind === 'route') {
      const a = state.pos[l.from], b = state.pos[l.to];
      links.append(svg('text', { class: 'wlabel', x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 - 4 }, l.label));
    }
  }
  state.drawn = drawn;
  const nodes = svg('g', {});
  world.append(nodes);
  for (const n of state.topo.nodes) {
    const p = state.pos[n.id];
    if (!p) continue;
    const el = svg('g', { class: `node ${n.simulated || ''} ${n.kind === 'player' ? 'player' : ''}`, transform: `translate(${p.x},${p.y})`, 'data-id': n.id },
      svg('circle', { class: 'halo', r: 9 }), svg('circle', { class: 'ring', r: 12 }), svg('circle', { class: 'core', r: 5.5 }),
      svg('text', { class: 'l', y: 22 }, n.label), svg('text', { class: 's', y: 34 }, n.sub || ''));
    el.addEventListener('mouseenter', (e) => tip(n, e));
    el.addEventListener('mousemove', (e) => moveTip(e));
    el.addEventListener('mouseleave', () => { $('#tip').hidden = true; });
    el.addEventListener('click', (e) => { e.stopPropagation(); select(n.id); });
    nodes.append(el);
  }
  world.append(svg('circle', { class: 'packet', r: 3.2, opacity: 0, id: 'packet' }));
  apply();
  paint();
}

// ---------------------------------------------------------------- pan and zoom
function apply() {
  $('#world')?.setAttribute('transform', `translate(${state.tx},${state.ty}) scale(${state.k})`);
  const level = $('#zoom-level');
  if (level) level.textContent = `${Math.round(state.k * 100)}%`;
}

function zoomBy(factor) {                       // around the centre of the stage, as the wheel does around the cursor
  const box = $('#stage').getBoundingClientRect();
  const mx = box.width / 2, my = box.height / 2;
  const k = Math.min(3, Math.max(0.25, state.k * factor));
  state.tx = mx - ((mx - state.tx) * k) / state.k;
  state.ty = my - ((my - state.ty) * k) / state.k;
  state.k = k;
  apply();
}

function fold(side, hide) {                     // hide or show a side panel; the graph refits to the space it gets
  const cls = side === 'left' ? 'no-left' : 'no-right';
  const on = hide ?? !document.body.classList.contains(cls);
  document.body.classList.toggle(cls, on);
  localStorage.setItem(`explorer.${cls}`, on ? '1' : '');
  $(`#fold-${side}`).textContent = side === 'left' ? (on ? '›' : '‹') : (on ? '‹' : '›');
  $(`#fold-${side}`).title = `${on ? 'Show' : 'Hide'} the ${side === 'left' ? 'verdict panel (L)' : 'inspector (R)'}`;
  if (state.topo) fit();
}

function fit() {
  const box = $('#stage').getBoundingClientRect();
  const w = Math.max(1, (state.cols.at(-1)?.x || 0) + 160), h = state.height + 40;
  state.k = Math.min(1.6, Math.max(0.35, Math.min((box.width - 140) / w, (box.height - 190) / h)));
  state.tx = (box.width - (w - 160) * state.k) / 2;
  state.ty = (box.height - 60 - (h - 40) * state.k) / 2 + 10;
  apply();
}

function setupPanZoom() {
  const stage = $('#stage');
  let drag = null;
  stage.addEventListener('mousedown', (e) => {
    if (e.target.closest('#strip, #lanes')) return;
    drag = { x: e.clientX, y: e.clientY, tx: state.tx, ty: state.ty }; stage.classList.add('dragging');
  });
  window.addEventListener('mousemove', (e) => {
    if (!drag) return;
    state.tx = drag.tx + e.clientX - drag.x;
    state.ty = drag.ty + e.clientY - drag.y;
    apply();
  });
  window.addEventListener('mouseup', () => { drag = null; stage.classList.remove('dragging'); });
  $('#graph').addEventListener('wheel', (e) => {
    e.preventDefault();
    const box = stage.getBoundingClientRect();
    const mx = e.clientX - box.left, my = e.clientY - box.top;
    const k = Math.min(3, Math.max(0.25, state.k * Math.exp(-e.deltaY * 0.0015)));
    state.tx = mx - ((mx - state.tx) * k) / state.k;
    state.ty = my - ((my - state.ty) * k) / state.k;
    state.k = k;
    apply();
  }, { passive: false });
  $('#graph').addEventListener('dblclick', fit);
  $('#zoom-in').addEventListener('click', () => zoomBy(1.25));
  $('#zoom-out').addEventListener('click', () => zoomBy(0.8));
  $('#zoom-fit').addEventListener('click', fit);
  $('#fold-left').addEventListener('click', () => fold('left'));
  $('#fold-right').addEventListener('click', () => fold('right'));
  for (const side of ['left', 'right']) if (localStorage.getItem(`explorer.no-${side}`)) fold(side, true);
  for (const id of ['#zoom', '#fold-left', '#fold-right']) $(id).addEventListener('mousedown', (e) => e.stopPropagation());
  $('#graph').addEventListener('click', () => { if (state.sel) select(null); });
  window.addEventListener('resize', fit);
}

// ---------------------------------------------------------------- tooltip
function tip(n, e) {
  const steps = laneSteps().filter((s) => s.node === n.id);
  const facts = (n.facts || []).slice(0, 6).map(([k, val]) => `<dt>${esc(k)}</dt><dd>${esc(mask(val))}</dd>`).join('');
  const flagged = (state.view?.verdict?.fidelity || []).filter((f) => f.node === n.id).map((f) => `<p class="flag ${f.level}">${esc(f.text)}</p>`).join('');
  $('#tip').innerHTML = `<b>${esc(n.label)}</b> <span class="sub">${esc(n.sub || '')}</span>
    <div class="sub">${esc(SIM[n.simulated] || '')}${n.twin ? ' · ' + esc(n.twin) + (n.twin_configured ? '' : ' (not configured)') : ''}</div>
    ${steps.length ? `<div>${steps.length} step(s) on the ${esc(state.lane)} lane${steps.some((s) => s.status === 'blocked') ? ' · <span style="color:var(--bad)">blocked</span>' : ''}</div>` : ''}
    ${flagged}<dl>${facts}</dl>`;
  $('#tip').hidden = false;
  moveTip(e);
}
function moveTip(e) {                          // fixed in the window: over the side panels, never under them
  const t = $('#tip'), w = t.offsetWidth, h = t.offsetHeight;
  let x = e.clientX + 16, y = e.clientY + 16;
  if (x + w > window.innerWidth - 8) x = e.clientX - w - 16;
  if (y + h > window.innerHeight - 8) y = window.innerHeight - h - 8;
  t.style.left = `${Math.max(8, x)}px`;
  t.style.top = `${Math.max(8, y)}px`;
}

// ---------------------------------------------------------------- the run on the graph
const stepsOf = (run, lane) => (run ? run.trace.timelines[lane] || [] : []);
const laneSteps = () => stepsOf(state.view, state.lane);
function pathOf(run, lane) {                   // the nodes the lane crosses, in order, once each
  const out = [];
  for (const s of stepsOf(run, lane)) if (state.pos[s.node] && !out.includes(s.node)) out.push(s.node);
  return out;
}
const linkEl = (a, b) => document.querySelector(`.link[data-from="${CSS.escape(a)}"][data-to="${CSS.escape(b)}"]`) ||
  document.querySelector(`.link[data-from="${CSS.escape(b)}"][data-to="${CSS.escape(a)}"]`);
const nodeEl = (id) => document.querySelector(`.node[data-id="${CSS.escape(id)}"]`);

function nodeSignature(run, lane, id) {        // what a node did on the way in: a response only carries the decided answer back
  return JSON.stringify(stepsOf(run, lane).filter((s) => s.node === id && !/resp|deliver/.test(s.part))
    .map((s) => [s.part, s.status, s.env?.cache_key, mask(s.env?.forward_url || '')]));
}

function paint() {
  const g = $('#graph');
  $$('.node').forEach((n) => n.classList.remove('on', 'decided', 'ok', 'bad', 'warn', 'sel', 'flagged', 'step', 'differs'));
  $$('.link').forEach((l) => l.classList.remove('on', 'pa', 'pb'));
  const v = state.view?.verdict;
  g.classList.toggle('dim', !!v);
  if (!v) return;
  const path = pathOf(state.view, state.lane);
  for (const id of path) nodeEl(id)?.classList.add('on');
  if (state.compare && state.viewA) {
    const pa = pathOf(state.viewA, state.lane);
    for (const id of pa) nodeEl(id)?.classList.add('on');
    for (let i = 1; i < pa.length; i++) linkEl(pa[i - 1], pa[i])?.classList.add('pa');
    for (let i = 1; i < path.length; i++) linkEl(path[i - 1], path[i])?.classList.add('pb');
    for (const id of new Set([...pa, ...path])) {
      if (nodeSignature(state.viewA, state.lane, id) !== nodeSignature(state.view, state.lane, id)) nodeEl(id)?.classList.add('differs');
    }
    const da = state.viewA.verdict.decided_by.node;
    if (da !== v.decided_by.node || state.viewA.verdict.status !== v.status) [da, v.decided_by.node].forEach((id) => nodeEl(id)?.classList.add('differs'));
  } else {
    for (let i = 1; i < path.length; i++) linkEl(path[i - 1], path[i])?.classList.add('on');
  }
  if (state.lane === v.lane) nodeEl(v.decided_by.node)?.classList.add('decided', tone(v.status));
  for (const f of v.fidelity || []) if (f.level === 'substituted') nodeEl(f.node)?.classList.add('flagged', 'on');
  if (state.sel) nodeEl(state.sel)?.classList.add('sel');
  const cur = state.step !== null ? laneSteps()[state.step] : null;
  if (cur) nodeEl(cur.node)?.classList.add('step');
}

function travel() {
  const packet = $('#packet');
  if (!state.view || !packet) return;
  const path = pathOf(state.view, state.lane);
  const ds = [];
  for (let i = 1; i < path.length; i++) ds.push(curve(path[i - 1], path[i]) || '');
  if (!ds.length) return;
  const route = svg('path', { d: ds.join(' '), fill: 'none', stroke: 'none' });
  $('#world').append(route);
  const len = route.getTotalLength();
  const t0 = performance.now(), dur = Math.min(2600, 380 * path.length);
  packet.setAttribute('opacity', 1);
  const tick = (t) => {
    const u = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - u, 2);
    const pt = route.getPointAtLength(e * len);
    packet.setAttribute('cx', pt.x);
    packet.setAttribute('cy', pt.y);
    if (u < 1) requestAnimationFrame(tick);
    else { packet.setAttribute('opacity', 0); route.remove(); }
  };
  requestAnimationFrame(tick);
}

// ---------------------------------------------------------------- lanes and the step strip
function renderLanes() {
  const box = $('#lanes');
  if (!state.view) { box.innerHTML = ''; return; }
  const chosen = state.view.trace.chosen;
  box.innerHTML = ['fastly', 'cloudfront'].map((l) => `<button data-lane="${l}" class="${l === state.lane ? 'on' : ''}"
    title="${l === chosen ? 'the lane the Stream Router chose' : 'the other lane, as if the player went there'}">${l === 'fastly' ? 'Fastly' : 'CloudFront'}${
    l === chosen ? '<i>chosen</i>' : ''}</button>`).join('');
  $$('[data-lane]', box).forEach((b) => b.addEventListener('click', () => {
    state.lane = b.dataset.lane;
    state.step = null; state.sel = null;
    renderAll(false);
  }));
}

function renderStrip() {
  const box = $('#strip');
  const steps = laneSteps();
  const dec = state.lane === state.view?.verdict?.lane ? state.view.verdict.decided_by.index : -1;
  box.innerHTML = steps.map((s, i) => `<li data-step="${i}" class="${esc(s.status)} ${i === state.step ? 'cur' : ''} ${i === dec ? 'dec' : ''}"
    title="${esc(`${s.hop} · ${s.title}${s.summary ? ' — ' + mask(s.summary) : ''}`)}"><i></i><em>${i + 1}</em><span>${esc(s.title)}</span></li>`).join('');
  $$('[data-step]', box).forEach((li) => li.addEventListener('click', () => goStep(+li.dataset.step)));
  box.querySelector('.cur')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}

function goStep(i) {
  const steps = laneSteps();
  if (!steps[i]) return;
  state.step = i;
  state.sel = steps[i].node;
  renderStrip(); renderInspector(); paint();
}

function stepBy(delta) {
  const steps = laneSteps();
  if (!steps.length) return;
  goStep(state.step === null ? (delta > 0 ? 0 : steps.length - 1) : Math.max(0, Math.min(steps.length - 1, state.step + delta)));
}

function select(id) {
  state.sel = id;
  if (id) {
    const first = laneSteps().findIndex((s) => s.node === id);
    state.step = first >= 0 ? first : null;
  } else state.step = null;
  renderStrip(); renderInspector(); paint();
}

// ---------------------------------------------------------------- verdict panel
function nodeLink(id) {
  const n = state.topo?.nodes.find((x) => x.id === id);
  return `<a class="node" data-node="${esc(id)}">${esc(n ? `${n.label} · ${n.sub}` : id)}</a>`;
}

function verdictHtml(r, title, short) {
  const v = r.verdict;
  const flags = (v.fidelity || []).map((f) => `<p class="flag ${f.level}">${esc(f.text)}</p>`).join('');
  const notes = (r.notes || []).map((n) => `<p class="note">${esc(n)}</p>`).join('');
  const sub = r.substituted ? `<p class="flag substituted">The Stream Router chose ${esc(r.substituted.verdict.chosen_host)}: the run uses ${esc(r.bundle)}, the bundle that holds it (on ${esc(r.substituted.bundle)}: ${r.substituted.verdict.status}).</p>` : '';
  const oracle = r.oracle ? `<p class="oracle">Oracle · <b>${esc(r.oracle.verdict)}</b> · rule ${esc(r.oracle.rule)} · expected ${esc(r.oracle.expected)} · observed ${esc(r.oracle.observed)}</p>` : '';
  return `${title || '<h3>verdict</h3>'}
    <div class="status ${tone(v.status)}">${v.status ?? '—'}<small>${esc(v.kind)} · ${esc(v.lane)} lane${r.ms ? ` · ${r.ms} ms` : ''}</small></div>
    <p class="reason">${esc(mask(v.reason))}</p>
    <p class="by">decided by ${nodeLink(v.decided_by.node)} · <span class="mono">${esc(v.decided_by.title)}</span></p>
    ${oracle}${sub}${flags}${short ? '' : notes}
    ${short ? '' : `<dl class="facts">${(v.evidence || []).map(([k, val]) => `<dt>${esc(k)}</dt><dd>${esc(mask(val))}</dd>`).join('')}
    <dt>setup</dt><dd>${esc(r.label || r.profile || '')}</dd>${r.bundle && r.bundle !== r.profile ? `<dt>bundle</dt><dd>${esc(r.bundle)}</dd>` : ''}</dl>`}`;
}

function renderVerdict() {
  const box = $('#verdict');
  if (state.compare && state.viewA) {
    const d = state.diff || {};
    const fields = Object.entries(d.fields || {}).map(([k, [a, b]]) => `<p class="change">${esc(k)}: ${esc(mask(a))} → ${esc(mask(b))}</p>`).join('');
    const kids = (d.children || []).map((c) => `<p class="change">${esc(c.label)}: ${c.a ?? '—'} → ${c.b ?? '—'}</p>`).join('');
    box.innerHTML = `<div class="pair"><div>${verdictHtml(state.viewA, `<h3><span class="lab a">A</span>${esc(state.viewA.label || '')}</h3>`, true)}</div>
      <div>${verdictHtml(state.view, `<h3><span class="lab b">B</span>${esc(state.view.label || '')}</h3>`, true)}</div></div>
      <h3 style="margin-top:22px">what changes</h3>${fields || kids ? fields + kids : '<p class="empty">nothing: the same answer on A and B, children included</p>'}`;
  } else if (state.view) {
    const back = state.view !== state.root ? `<p class="note"><a class="node" data-back="1">← back to the manifest</a> · viewing ${esc(state.view.label)}</p>` : '';
    box.innerHTML = back + verdictHtml(state.view);
  }
  $$('[data-node]', box).forEach((a) => a.addEventListener('click', () => select(a.dataset.node)));
  box.querySelector('[data-back]')?.addEventListener('click', () => view(state.root, state.rootA));
}

function treeHtml(r, side, other, all) {
  if (!r) return '';
  const items = r.playback;
  const v = r.verdict;
  const was = {};
  const index = (l) => l.forEach((c) => { was[c.url] = c.status; index(c.children || []); });
  if (other) index(other.playback || []);
  const li = (c) => {
    all.push({ c, side });
    const why = (c.notes || []).concat(c.error ? [c.error] : []);
    const flip = other && c.url in was && was[c.url] !== c.status;
    const on = (side === 'b' ? state.view : state.viewA)?.id === c.id;
    return `<li><div data-i="${all.length - 1}" class="${on ? 'on' : ''} ${flip ? 'flip' : ''}" title="${flip ? `the other side: ${was[c.url] ?? '—'}` : ''}">
      <span class="code ${tone(c.status)}">${c.status ?? '—'}</span><span class="name">${esc(c.label)}</span><span class="kind">${esc(c.kind)}</span></div>
      ${c.status >= 400 ? `<div class="why">${esc(mask(c.reason))}</div>` : ''}
      ${why.length ? `<div class="why">${why.map((w) => esc(mask(w))).join('<br>')}</div>` : ''}
      ${c.children?.length ? `<ul class="tree">${c.children.map(li).join('')}</ul>` : ''}</li>`;
  };
  const root = side === 'b' ? state.root : state.rootA;
  const name = (r.request.path || r.request.vector || '').split('?')[0].split('/').pop();
  return `<ul class="tree"><li><div data-root="${side}" class="${(side === 'b' ? state.view : state.viewA) === root ? 'on' : ''}">
    <span class="code ${tone(v.status)}">${v.status ?? '—'}</span><span class="name">${esc(name)}</span><span class="kind">manifest</span></div>
    ${!items ? '<div class="why">not followed: the manifest itself is refused</div>'
      : items.length ? `<ul class="tree">${items.map(li).join('')}</ul>` : '<div class="why">no child URL in this answer</div>'}</li></ul>`;
}

function renderTree() {
  const box = $('#tree');
  if (!state.root) { box.innerHTML = ''; return; }
  const all = [];
  const bad = [];
  const walk = (l) => (l || []).forEach((c) => { if (c.status >= 400) bad.push(c); walk(c.children); });
  walk(state.root.playback);
  if (state.compare && state.rootA) {
    const flips = (state.diff?.children || []).length;
    box.innerHTML = `<h3>playback${flips ? ` <span class="change">· ${flips} changed</span>` : ''}</h3>
      <div class="cols2"><div><h3><span class="lab a">A</span></h3>${treeHtml(state.rootA, 'a', state.root, all)}</div>
      <div><h3><span class="lab b">B</span></h3>${treeHtml(state.root, 'b', state.rootA, all)}</div></div>`;
  } else {
    box.innerHTML = `<h3>playback ${bad.length ? `<span style="color:var(--bad)">· ${bad.length} refused</span>` : state.root.playback?.length ? '· every request answered' : ''}</h3>
      ${treeHtml(state.root, 'b', null, all)}`;
  }
  $$('[data-root]', box).forEach((el) => el.addEventListener('click', () => view(state.root, state.rootA)));
  $$('[data-i]', box).forEach((el) => el.addEventListener('click', async () => {
    const { c, side } = all[+el.dataset.i];
    if (!c.id) return;
    const load = async (item) => ({ ...(await api(`/api/trace?id=${item.id}`)), label: item.label, notes: item.notes, id: item.id });
    const twin = (list) => { let hit = null; const w = (l) => (l || []).forEach((x) => { if (x.url === c.url) hit = x; w(x.children); }); w(list); return hit; };
    try {
      if (state.compare && state.rootA) {
        const other = twin((side === 'b' ? state.rootA : state.root).playback);
        const mine = await load(c);
        const theirs = other?.id ? await load(other) : null;
        view(side === 'b' ? mine : theirs || state.root, side === 'b' ? theirs || state.rootA : mine);
      } else view(await load(c));
    } catch (err) { $('#verdict').insertAdjacentHTML('afterbegin', `<p class="err">${esc(err.message)}</p>`); }
  }));
}

function idle(on) {                            // before the first run, the inspector has nothing to show: it is hidden
  if (document.body.classList.contains('idle') === on) return;
  document.body.classList.toggle('idle', on);
  if (state.topo) fit();
}

function renderEmpty() {
  idle(true);
  const ex = state.topo?.profile?.examples || [];
  const b = baseInfo(state.setup.base);
  $('#verdict').innerHTML = `<h3>${esc(b.name || state.setup.base || '')}</h3>
    <p class="reason">Ask one URL. The Explorer runs it on this base (its deployed config and the What-If), gives the answer and the node that decided it, then follows the manifest to its segments.</p>
    ${b.stale ? `<p class="flag warning">${esc(b.stale)}</p>` : ''}
    ${ex.length ? `<div class="examples">${ex.map((e) => `<a data-path="${esc(e.path)}"><span>${esc(e.label)}</span>${esc(e.path)}</a>`).join('')}</div>` : ''}`;
  $$('[data-path]', $('#verdict')).forEach((a) => a.addEventListener('click', () => { $('#url').value = a.dataset.path; run(); }));
  $('#tree').innerHTML = '';
  $('#strip').innerHTML = '';
  $('#lanes').innerHTML = '';
  $('#inspector').innerHTML = '<h3>inspector</h3><p class="empty">Run a request, then click a node or a step.</p>';
}

// ---------------------------------------------------------------- inspector
const kvRows = (rows) => rows.filter(([, v]) => v !== undefined && v !== null && v !== '');
const check = (ok) => (ok === null || ok === undefined ? '<span class="na-mark">—</span>' : ok ? '<span class="ok-mark">✓</span>' : '<span class="bad-mark">✗</span>');

function claimsRows(claims, prefix, env, trace) {
  if (!claims) return [];
  const now = Date.now() / 1000;
  const client = trace.input?.client_ip || '127.0.0.1';
  const rows = [];
  if (claims.exp !== undefined) {
    const left = Math.round(claims.exp - now);
    rows.push([`${prefix} exp`, `${new Date(claims.exp * 1000).toISOString().replace('.000', '')} (${left >= 0 ? `in ${left} s` : `${-left} s ago`})`, left >= 0]);
  } else rows.push([`${prefix} exp`, 'absent', false]);
  const ip = claims.ip ?? claims.geo?.ip;
  if (ip !== undefined) rows.push([`${prefix} ip`, `${ip} (viewer ${client})`, ip === client]);
  if (claims.r_hash) {
    const want = prefix === 'srtoken' ? trace.srtoken?.path_sha1 : undefined;
    rows.push([`${prefix} r_hash`, claims.r_hash, want ? claims.r_hash.toLowerCase() === want : null]);
    if (want) rows.push([`sha1(${trace.srtoken.path})`, want, claims.r_hash.toLowerCase() === want]);
  } else if (prefix === 'srtoken') rows.push(['srtoken r_hash', 'absent', false]);
  if (claims.scope) {
    const dir = claims.scope.replace(/[^/]*$/, '');
    const path = env.path || '';
    rows.push([`${prefix} scope`, claims.scope, path ? path.includes(dir) : null]);
  }
  for (const k of ['sub', 'deviceid', 'accountid', 'iss']) if (claims[k]) rows.push([`${prefix} ${k}`, claims[k], null]);
  return rows;
}

// One step as sections of [label, value, check] rows: the same rows feed the single view and the A | B table.
function stepSections(s, trace, lane, index) {
  const env = s.env || {};
  const rule = s.rule || {};
  const out = {};
  const fwd = s.part === 'origin-req';
  const resp = ['deliver', 'respond', 'response'].includes(s.part) || s.hop === 'player' && s.part === 'response';
  out.request = kvRows([['method', env.method], ['url', mask(env.url)], ['host', env.host], ['sid at', env.sid_at],
    ...(env.query || []).map(([k, v]) => [`?${k}`, mask(v)]),
    ...(!fwd && !resp ? Object.entries(env.headers || {}).map(([k, v]) => [k, mask(v)]) : [])]);
  out.decision = kvRows([['step', `${s.hop} · ${s.part}`], ['title', s.title], [rule.label, rule.detail], ['summary', mask(s.summary)],
    ['status', s.status === 'blocked' ? 'blocked' : ''], ['decision', env.decision], ['token', env.token_result],
    ['token source', env.token_source], ['client ip', env.client_ip], ['country / asn', env.cc ? `${env.cc} / ${env.asn}` : ''],
    ['chosen host', env.chosen_host], ['changes', (s.changes || []).join(', ')]]);
  const tokenish = s.hop === 'sr' || env.token_result || env.sid_at || (env.store_reads || []).some((r) => /sid_key|token|jwt/.test(r.key));
  if (tokenish) {
    out.token = [...claimsRows(trace.srtoken?.claims, 'srtoken', env, trace), ...claimsRows(trace.sid?.claims, 'SID', env, trace)];
    if (!trace.srtoken?.claims) out.token.unshift(['srtoken', 'none in the request', null]);
    if (!trace.sid?.claims) out.token.push(['SID', trace.sid?.present ? 'present' : 'none issued', null]);
  }
  const layer = (trace.cache?.[lane] || []).find((l) => l.step === index);
  if (env.cache_key || layer || (env.store_reads || []).length) {
    out.cache = kvRows([['key', (env.cache_key || layer?.key || []).join(' + ')],
      ['ttl', layer?.ttl !== undefined ? `${layer.ttl} s` : ''], ['stored', layer ? String(!!layer.stored) : ''],
      ['why', layer?.why], ...(env.store_reads || []).map((r) => [`read ${r.key}`, r.found ? 'found' : 'not found', r.found])]);
    out.cache.key = env.cache_key || layer?.key || [];
  }
  if (fwd || env.forward_url || env.origin_host) {
    out.forward = kvRows([['url', mask(env.forward_url)], ['origin', env.origin_host],
      ...(fwd ? Object.entries(env.headers || {}).map(([k, v]) => [k, mask(v)]) : [])]);
  }
  if (env.status || env.resp_headers || env.body) {
    out.response = kvRows([['status', env.status], ...Object.entries(env.resp_headers || {}).map(([k, v]) => [k, mask(v)])]);
    out.response.body = env.body;
  }
  return out;
}

const TITLES = { request: 'Request', decision: 'Decision', token: 'Token', cache: 'Cache', forward: 'Forward', response: 'Response' };

function rowsTable(rows) {
  return `<table class="kv">${rows.map(([k, v, ok]) => `<tr><td>${esc(k)}</td><td class="v">${esc(str(v))}${ok !== undefined ? ' ' + check(ok) : ''}</td></tr>`).join('')}</table>`;
}

function renderInspector() {
  const box = $('#inspector');
  if (!state.view) return;
  const steps = laneSteps();
  const s = state.step !== null ? steps[state.step] : null;
  const id = s?.node || state.sel;
  const n = state.topo?.nodes.find((x) => x.id === id);
  if (!s && !n) {
    box.innerHTML = '<h3>inspector</h3><p class="empty">Click a node or a step, or use ← →. The strip under the graph lists every step of the lane.</p>';
    return;
  }
  const head = `<div class="ihead"><div class="t">${esc(n ? n.label : id)}</div>
    <div class="s">${esc(n?.sub || '')}${n ? ' · ' + esc(SIM[n.simulated] || '') : ''}${n?.twin ? ' · ' + esc(n.twin) : ''}</div>
    ${s ? `<div class="s">step ${state.step + 1} / ${steps.length} · ${esc(state.lane)} lane</div>` : ''}</div>`;
  if (!s) {                                     // a node the lane does not cross: its facts
    box.innerHTML = head + `<div class="card"><h4>node</h4>${rowsTable((n.facts || []).map(([k, v]) => [k, mask(v)]))}</div>
      <p class="empty">the ${esc(state.lane)} lane does not cross this node</p>`;
    return;
  }
  if (state.compare && state.viewA) { box.innerHTML = head + compareCards(s); return; }
  const sec = stepSections(s, state.view.trace, state.lane, state.step);
  const others = steps.map((x, i) => ({ x, i })).filter(({ x, i }) => x.node === s.node && i !== state.step);
  let html = head;
  for (const [name, rows] of Object.entries(sec)) {
    if (!rows.length && !rows.body && !(rows.key || []).length) continue;
    let extra = '';
    if (name === 'cache') extra = `${(rows.key || []).length ? `<div class="chips" style="margin-bottom:8px">${rows.key.map((p) => `<span class="chip">${esc(mask(p))}</span>`).join('')}</div>` : ''}${viewer2Html()}`;
    if (name === 'response' && rows.body) extra = `<details class="body"><summary>body · ${rows.body.length} chars</summary><pre>${esc(mask(rows.body).slice(0, 20000))}</pre></details>`;
    if (name === 'decision' && (s.sources || []).length) extra = `<div class="src">${s.sources.map((src) => src.path
      ? `<a href="vscode://file${esc(src.path)}${src.line ? ':' + src.line : ''}" title="${esc(src.path)}">${esc(src.label)}${src.line ? ':' + src.line : ''}</a>`
      : `<span class="quiet">${esc(src.label)}</span>`).join('')}</div>`;
    const shown = name === 'cache' ? rows.filter(([k]) => k !== 'key') : rows;
    html += `<div class="card"><h4>${TITLES[name]}</h4>${name === 'cache' ? extra : ''}${rowsTable(shown)}${name !== 'cache' ? extra : ''}</div>`;
  }
  if (others.length) html += `<div class="card"><h4>other steps on this node</h4><ul class="nodesteps">${others.map(({ x, i }) =>
    `<li data-go="${i}"><span class="code ${x.status === 'blocked' ? 'bad' : 'ok'}">${i + 1}</span>${esc(x.title)}</li>`).join('')}</ul></div>`;
  box.innerHTML = html;
  $$('[data-go]', box).forEach((li) => li.addEventListener('click', () => goStep(+li.dataset.go)));
  wireViewer2(box);
}

function compareCards(s) {
  // B's step against A's step on the same node and part (the n-th of its kind)
  const bSteps = laneSteps(), aSteps = stepsOf(state.viewA, state.lane);
  const nth = bSteps.slice(0, state.step).filter((x) => x.node === s.node && x.part === s.part).length;
  const ai = aSteps.map((x, i) => ({ x, i })).filter(({ x }) => x.node === s.node && x.part === s.part)[nth]?.i;
  const secB = stepSections(s, state.view.trace, state.lane, state.step);
  const secA = ai !== undefined ? stepSections(aSteps[ai], state.viewA.trace, state.lane, ai) : {};
  let html = ai === undefined ? '<p class="flag what-if">A has no such step on this node: its request takes another path.</p>' : '';
  for (const name of Object.keys(TITLES)) {
    const a = secA[name] || [], b = secB[name] || [];
    if (!a.length && !b.length) continue;
    const keys = [...new Set([...a.map((r) => r[0]), ...b.map((r) => r[0])])];
    const get = (rows, k) => rows.find((r) => r[0] === k);
    const rows = keys.map((k) => {
      const ra = get(a, k), rb = get(b, k);
      const va = ra ? str(ra[1]) + (ra[2] !== undefined && ra[2] !== null ? ` ${ra[2] ? '✓' : '✗'}` : '') : '';
      const vb = rb ? str(rb[1]) + (rb[2] !== undefined && rb[2] !== null ? ` ${rb[2] ? '✓' : '✗'}` : '') : '';
      return `<tr class="${va !== vb ? 'diff' : ''}"><td>${esc(k)}</td><td class="va">${esc(va)}</td><td class="vb">${esc(vb)}</td></tr>`;
    }).join('');
    const changed = keys.filter((k) => str(get(a, k)?.[1]) !== str(get(b, k)?.[1])).length;
    html += `<div class="card"><h4>${TITLES[name]}<span class="r ${changed ? 'change' : 'quiet'}">${changed ? `${changed} changed` : 'same'}</span></h4>
      <table class="kv three"><tr><th></th><th><span class="lab a">A</span></th><th><span class="lab b">B</span></th></tr>${rows}</table></div>`;
  }
  return html;
}

// ---------------------------------------------------------------- viewer 2 (the second viewer's cache)
function viewer2Html() {
  if (state.view.request?.vector) return '<p class="quiet">viewer 2 replays an Explorer run, not a matrix vector</p>';
  const ips = ['127.0.0.1', ...(state.profiles?.viewer_aliases || [])];
  const r = state.replay[state.view.id];
  let result = '';
  if (r?.error) result = `<p class="err">${esc(r.error)}</p>`;
  else if (r) {
    const e = r.replay?.edges?.[state.lane];
    result = e ? `<table class="kv" style="margin-top:8px"><tr><th>layer</th><th>viewer 2</th><th>its key (a part that differs is marked)</th></tr>${e.rows.map((row) => {
      const hot = new Set(row.differs || []);
      return `<tr><td>${esc(row.layer)}</td><td><span class="${row.verdict === 'hit' ? 'hit' : 'miss'}">${esc(String(row.verdict).toUpperCase())}</span>
        <div class="quiet">${esc(row.why || '')}</div></td><td><div class="chips">${(row.key || []).map((p, i) =>
        `<span class="chip ${hot.has(i) ? 'hot' : ''}">${esc(mask(p))}</span>`).join('')}</div></td></tr>`;
    }).join('')}</table><p class="quiet">served by <b>${esc(e.served_by)}</b> after ${esc(r.replay.delay)} s · the cache itself is not simulated: keys and TTLs are compared</p>`
      : '<p class="quiet">no cache layer on this lane</p>';
  }
  return `<div class="v2"><b>viewer 2</b> after <input id="v2-delay" value="${esc(r?.delay ?? 1)}" aria-label="delay"> s from
    <select id="v2-ip">${ips.map((ip) => `<option ${r?.ip === ip ? 'selected' : ''}>${ip}</option>`).join('')}</select>
    query <input id="v2-q" class="q" placeholder="the same" value="${esc(r?.q ?? '')}" spellcheck="false">
    <button class="small" id="v2-go">replay</button></div>${result}`;
}
function wireViewer2(box) {
  const go = $('#v2-go', box);
  if (!go) return;
  go.addEventListener('click', async () => {
    const delay = parseFloat($('#v2-delay', box).value) || 1, ip = $('#v2-ip', box).value, q = $('#v2-q', box).value.trim();
    const id = state.view.id;
    busy('viewer 2…');
    try {
      const r = await api('/api/replay', { id, delay, ...(ip !== '127.0.0.1' ? { viewer2_ip: ip } : {}), ...(q ? { query2: q } : {}) });
      state.replay[id] = { ...r, delay, ip, q };
    } catch (err) { state.replay[id] = { error: err.message, delay, ip, q }; }
    busy('');
    renderInspector();
  });
}

// ---------------------------------------------------------------- one view
function view(r, a) {
  state.view = r;
  state.viewA = a || null;
  state.lane = r.verdict.lane;
  state.step = r.verdict.decided_by.index ?? null;
  state.sel = r.verdict.decided_by.node;
  idle(false);
  renderAll(true);
}
function renderAll(animate) {
  renderVerdict(); renderTree(); renderLanes(); renderStrip(); renderInspector(); paint();
  if (animate) travel();
}

// ---------------------------------------------------------------- running
function busy(text) {
  $('#busy').hidden = !text;
  document.body.classList.toggle('busy', !!text);
  $('#busy span').textContent = text || '';
}

function requestBody(url) {
  const body = { url, follow: true };
  const token = $('#token').value, entry = $('#entry').value;
  if (token && token !== 'asis') body.token = token;
  if (entry) body.entry = entry;
  if (state.req.origin === 'real') body.origin = 'real';
  if (Object.keys(state.req.faults).length) body.faults = state.req.faults;
  if (state.req.segments.length) body.segments = state.req.segments;
  return body;
}
const currentSpec = () => (state.custom && !dirty() ? { custom: state.custom } : cleanSetup(state.setup));
function specOf(value) {
  if (value === 'setup') return currentSpec();
  if (value.startsWith('custom:')) return { custom: value.slice(7) };
  return { base: value.slice(5) };
}

function link(body) {
  const q = { url: body.url };
  const spec = body.setup || body.b;
  if (spec?.custom) q.custom = spec.custom;
  else if (spec) q.setup = btoa(unescape(encodeURIComponent(JSON.stringify(spec))));
  if (body.token) q.token = body.token;
  if (body.entry) q.entry = body.entry;
  if (body.a) q.a = btoa(unescape(encodeURIComponent(JSON.stringify(body.a))));
  history.replaceState(null, '', `?${new URLSearchParams(q)}`);
}

// the dropdowns show the vector's own Values (the combination leaves out the default Values)
const MATRIX_TOKEN = { valid: 'fresh', other_subnet: 'other_ip' };
function showCombination(c) {
  const token = c.srtoken || 'valid';
  $('#token').value = MATRIX_TOKEN[token] || token;
  $('#entry').value = c.entry || 'sr';
  state.custom = null; state.customSetup = null;
  state.setup = { base: c.base }; $('#base').value = c.base;
  localStorage.setItem('explorer.base', c.base); refreshSetup();
}

async function run(given) {
  const url = (given?.url ?? $('#url').value).trim();
  if (!url) return;
  closePop();
  busy('running…');
  const slow = setTimeout(() => busy('starting an engine for this setup (a few seconds, once)…'), 1500);
  try {
    let r, a = null, diff = null;
    if (VECTOR.test(url)) {
      history.replaceState(null, '', `?${new URLSearchParams({ vector: url })}`);
      r = await api('/api/vector', { vector: url });
      setCompare(false);
      showCombination(r.combination);
    } else {
      const route = given?.route || (state.compare ? '/api/compare' : '/api/run');
      let body;
      if (given) { body = { ...given }; delete body.route; } else {
        body = requestBody(url);
        if (route === '/api/compare') { body.a = specOf($('#cmp-a').value); body.b = specOf($('#cmp-b').value); } else body.setup = currentSpec();
      }
      if (route === '/api/compare') setCompare(true);
      link(body);
      const res = await api(route, body);
      if (route === '/api/compare') { r = res.b; a = res.a; diff = res.diff; } else r = res;
      // the server ran the URL's own base (no What-If): the selector shows it
      if (route === '/api/run' && !state.custom && r.setup?.base && r.setup.base !== state.setup.base) {
        state.setup = { base: r.setup.base }; $('#base').value = r.setup.base;
        localStorage.setItem('explorer.base', r.setup.base); refreshSetup();
      }
    }
    state.root = r; state.rootA = a; state.diff = diff; state.replay = {};
    const bundle = r.bundle || r.profile;
    if (bundle !== state.shown) { state.topo = null; await show(bundle); }
    view(r, a);
  } catch (err) {
    $('#verdict').innerHTML = `<h3>error</h3><p class="err">${esc(err.message)}</p>`;
  } finally {
    clearTimeout(slow);
    busy('');
  }
}

// ---------------------------------------------------------------- compare
function setCompare(on) {
  state.compare = on;
  document.body.classList.toggle('cmp', on);
  $('#compare').setAttribute('aria-pressed', String(on));
  $('#cmpbar').hidden = !on;
  if (on) fillCompare();
  requestAnimationFrame(fit);
}
function fillCompare() {
  const p = state.profiles;
  if (!p) return;
  const opts = (sel) => {
    const keep = sel.value;
    sel.innerHTML = `<option value="setup">current: ${esc(setupLabel(currentSpec()))}</option>
      <optgroup label="base profiles">${p.bases.filter((b) => b.runnable).map((b) => `<option value="base:${esc(b.id)}">${esc(b.id)}</option>`).join('')}</optgroup>
      ${p.custom.length ? `<optgroup label="custom profiles">${p.custom.map((c) => `<option value="custom:${esc(c.name)}">${esc(c.name)} · ${esc(c.base)}</option>`).join('')}</optgroup>` : ''}`;
    if (keep && [...sel.options].some((o) => o.value === keep)) sel.value = keep;
    return !!keep;
  };
  if (!opts($('#cmp-a'))) $('#cmp-a').value = `base:${state.setup.base}`;
  if (!opts($('#cmp-b'))) $('#cmp-b').value = 'setup';
}

// ---------------------------------------------------------------- popovers: open, save
function pop(anchor, html) {
  const p = $('#pop');
  p.innerHTML = html;
  p.hidden = false;
  const r = anchor.getBoundingClientRect();
  p.style.top = `${r.bottom + 8}px`;
  p.style.left = `${Math.max(12, Math.min(window.innerWidth - p.offsetWidth - 12, r.left - 40))}px`;
  return p;
}
function closePop() { $('#pop').hidden = true; }

async function openCustom(anchor) {
  let list;
  try { list = await api('/api/custom'); } catch (err) { list = []; }
  state.profiles.custom = list;
  const p = pop(anchor, `<h4>custom profiles</h4>${list.length ? list.map((c) => `<div class="row"><a data-load="${esc(c.name)}">${esc(c.name)}</a>
    <span class="quiet">${esc(c.base)} · ${esc((c.saved || '').replace('T', ' '))}</span><button class="icon" data-del="${esc(c.name)}" title="delete">✕</button></div>`).join('')
    : '<p class="empty">none yet: open the What-If, then “save as custom…”</p>'}`);
  $$('[data-load]', p).forEach((a) => a.addEventListener('click', () => loadCustom(a.dataset.load)));
  $$('[data-del]', p).forEach((b) => b.addEventListener('click', async () => {
    await api('/api/custom/delete', { name: b.dataset.del });
    if (state.custom === b.dataset.del) { state.custom = null; state.customSetup = null; refreshSetup(); }
    openCustom(anchor);
  }));
}
async function loadCustom(name) {
  const item = await api(`/api/custom?name=${encodeURIComponent(name)}`);
  state.setup = clone(item.setup);
  state.custom = item.name;
  state.customSetup = clone(item.setup);
  $('#base').value = item.setup.base;
  closePop();
  refreshSetup();
  if (!state.root) await show(item.setup.base);
}
function saveCustom(anchor, setup, after) {
  const p = pop(anchor, `<h4>save as a custom profile</h4><p class="quiet">${esc(setupLabel(cleanSetup(setup)))}</p>
    <input id="save-name" placeholder="a name, e.g. m6web prod live · protected 100 %" value="${esc(state.custom || '')}">
    <button class="run" id="save-go">save</button> <span id="save-err" class="err"></span>`);
  $('#save-name', p).focus();
  const go = async () => {
    const name = $('#save-name', p).value.trim();
    if (!name) return;
    try {
      const item = await api('/api/custom', { name, setup: cleanSetup(setup) });
      state.setup = clone(item.setup); state.custom = item.name; state.customSetup = clone(item.setup);
      state.profiles.custom = await api('/api/custom');
      closePop(); refreshSetup(); after?.();
    } catch (err) { $('#save-err', p).textContent = err.message; }
  };
  $('#save-go', p).addEventListener('click', go);
  $('#save-name', p).addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
}

// ---------------------------------------------------------------- What-If modal
const M = { tab: 'shortcuts', draft: null, cfg: null, sub: {} };
const TABS = [['shortcuts', 'Shortcuts'], ['sr', 'Stream Router'], ['fastly', 'Fastly'], ['cloudfront', 'CloudFront'], ['secrets', 'Secrets'], ['git', 'Git']];

async function openWhatIf() {
  if (!state.setup.base) return;
  M.draft = clone(state.setup);
  if (baseInfo(M.draft.base).protected_configured && !M.draft.aspects?.pools) (M.draft.aspects ||= {}).pools = 'protected';   // the twin holds the token tables and the KVS
  $('#modal').hidden = false;
  $('#m-base').textContent = state.setup.base + (state.custom ? ` · ${state.custom}` : '');
  await loadConfig();
}
async function loadConfig() {                   // the config of the draft's bundle: an aspect (pools) can change it
  const aspects = JSON.stringify(M.draft.aspects || {}), key = M.draft.base + aspects;
  M.cfg = state.configs[key] || null;
  renderModal();
  if (M.cfg) return;
  let cfg;
  try { cfg = await api(`/api/config?base=${encodeURIComponent(M.draft.base)}&aspects=${encodeURIComponent(aspects)}`); state.configs[key] = cfg; } catch (err) { cfg = { error: err.message }; }
  if (key !== M.draft.base + JSON.stringify(M.draft.aspects || {})) return;   // the aspects changed meanwhile
  M.cfg = cfg;
  renderModal();
}
function closeWhatIf() { $('#modal').hidden = true; }

const ov = (side) => ((M.draft.overrides ||= {})[side] ||= {});
function tabCount(tab) {
  const d = M.draft, o = d.overrides || {};
  return {
    shortcuts: Object.keys(d.aspects || {}).length + (d.origin_fault ? 1 : 0) + (d.fastly_version ? 1 : 0),
    sr: Object.keys(o.stream_router || {}).length,
    fastly: Object.values(o.fastly || {}).reduce((t, e) => t + Object.keys(e).length, 0) + (d.files?.vcl ? 1 : 0),
    cloudfront: Object.keys(o.cloudfront || {}).length + (d.files?.cf_function ? 1 : 0),
    secrets: Object.keys(o.stream_router_secrets || {}).length,
    git: Object.keys(d.git || {}).length + (o.stream_router_wasm ? 1 : 0),
  }[tab] || 0;
}
function renderModal() {
  $('#tabs').innerHTML = TABS.map(([k, label]) => `<button data-tab="${k}" class="${M.tab === k ? 'on' : ''}">${label}${tabCount(k) ? `<b>${tabCount(k)}</b>` : ''}</button>`).join('');
  $$('[data-tab]', $('#tabs')).forEach((b) => b.addEventListener('click', () => { M.tab = b.dataset.tab; renderModal(); }));
  const n = countChanges(cleanSetup(M.draft));
  $('#m-count').textContent = n ? `${n} change${n > 1 ? 's' : ''} from the deployed config` : 'the deployed config, no change';
  const body = $('#m-body');
  if (M.tab === 'shortcuts') return renderShortcuts(body);
  if (M.tab === 'git') return renderGit(body);
  if (!M.cfg) { body.innerHTML = '<p class="empty">reading the deployed config…</p>'; return; }
  if (M.cfg.error) { body.innerHTML = `<p class="err">${esc(M.cfg.error)}</p>`; return; }
  ({ sr: renderSR, fastly: renderFastly, cloudfront: renderCloudFront, secrets: renderSecrets }[M.tab])(body);
}
const refreshCounts = () => {
  const n = countChanges(cleanSetup(M.draft));
  $('#m-count').textContent = n ? `${n} change${n > 1 ? 's' : ''} from the deployed config` : 'the deployed config, no change';
  $$('[data-tab]', $('#tabs')).forEach((b) => { const c = tabCount(b.dataset.tab); b.innerHTML = TABS.find(([k]) => k === b.dataset.tab)[1] + (c ? `<b>${c}</b>` : ''); });
};

function field(label, control, changed, title = '') {
  return `<label class="field ${changed ? 'changed' : ''}" title="${esc(title)}"><span>${esc(label)}</span>${control}</label>`;
}

function renderShortcuts(body) {
  const d = M.draft, p = state.profiles;
  const asp = d.aspects || {};
  const aspects = Object.entries(p.aspects).map(([name, values]) => field(name.replace(/_/g, ' '),
    `<select data-aspect="${name}">${values.map((v, i) => `<option value="${esc(v)}" ${(asp[name] || values[0]) === v ? 'selected' : ''}>${esc(v)}${i === 0 ? ' (deployed)' : ''}</option>`).join('')}</select>`,
    name in asp)).join('');
  const of = d.origin_fault || {};
  const fastly = M.cfg?.fastly || {}, kvs = M.cfg?.cloudfront || {};
  const tables = BAN_KINDS.filter((k) => `bl_${k}` in fastly);
  const canBan = tables.length > 0 || Object.keys(kvs).length > 0;
  const bans = [];
  for (const k of BAN_KINDS) {
    for (const [v, val] of Object.entries(d.overrides?.fastly?.[`bl_${k}`] || {})) if (val !== null) bans.push([k, v, 'Fastly']);
    for (const [key, val] of Object.entries(d.overrides?.cloudfront || {})) if (key.startsWith(`bl_${k}_`) && val !== null) bans.push([k, key.slice(k.length + 4), 'CloudFront']);
  }
  const debug = d.overrides?.cloudfront?.debug_enabled;
  const sids = Object.entries(p.sid_faults || {}).map(([name, values]) => field(name.replace(/_/g, ' '),
    `<select data-fault="${name}">${values.map((v, i) => `<option ${(state.req.faults[name] || values[0]) === v ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select>`,
    name in state.req.faults)).join('');
  body.innerHTML = `<div class="grid3">
    <div><h3>config aspects</h3><p class="hint">The matrix Axes: each one changes the config the way the matrix does. The first value is the deployed one.</p>${aspects}</div>
    <div><h3>origin state</h3><p class="hint">What the stub origin answers (MediaPackage, S3): an error, a delay, its Cache-Control.</p>
      ${field('status', `<select id="of-status">${['', 403, 404, 500, 502, 503, 504].map((s) => `<option value="${s}" ${String(of.status ?? '') === String(s) ? 'selected' : ''}>${s || 'answers (200)'}</option>`).join('')}</select>`, !!of.status)}
      ${field('delay (ms)', `<input id="of-delay" type="number" min="0" max="30000" value="${esc(of.delay_ms || '')}" placeholder="0">`, !!of.delay_ms)}
      ${field('cache-control', `<input id="of-cc" value="${esc(of.cache_control || '')}" placeholder="no-store">`, !!of.cache_control)}
      <h3 class="section">rollback</h3><p class="hint">Run an older version of the nominal Fastly edge service (its VCL is fetched once, read only).</p>
      ${field('Fastly version', `<input id="fv" type="number" min="1" value="${esc(d.fastly_version || '')}" placeholder="active">`, !!d.fastly_version)}
      <h3 class="section">debug</h3>
      ${field('debug_enabled (KVS)', `<select id="dbg"><option value="">deployed${'debug_enabled' in kvs ? ` (${esc(kvs.debug_enabled)})` : ''}</option><option ${debug === 'true' ? 'selected' : ''}>true</option><option ${debug === 'false' ? 'selected' : ''}>false</option></select>`, debug !== undefined)}
    </div>
    <div><h3>ban lists</h3><p class="hint">Ban a value on the edges: the Fastly tables bl_ip, bl_tok, bl_dev, bl_acct and the CloudFront KVS keys bl_&lt;kind&gt;_&lt;value&gt;.${M.cfg ? '' : ' (reading the deployed config…)'}</p>
      <div class="field"><select id="ban-kind" ${canBan ? '' : 'disabled'}>${BAN_KINDS.map((k) => `<option>${k}</option>`).join('')}</select><input id="ban-value" placeholder="127.0.0.1, a token, a device…" style="width:220px" ${canBan ? '' : 'disabled'}><button class="small" id="ban-add" ${canBan ? '' : 'disabled'}>ban</button></div>
      ${M.cfg && !canBan ? '<p class="quiet">this bundle has no ban list (no bl_* Fastly table, no CloudFront KVS): the aspect pools=protected runs the protected edges, which have them</p>' : ''}
      ${bans.map(([k, v, where]) => `<div class="field changed"><span>${esc(k)} · ${esc(v)}</span><span class="quiet">${where}</span><button class="icon" data-unban="${esc(k)}|${esc(v)}|${where}">✕</button></div>`).join('')}
      ${tables.length || !canBan ? '' : M.cfg ? '<p class="quiet">no bl_* table in this Fastly service: the ban goes to the CloudFront KVS only</p>' : ''}
      <h3 class="section">request · this run, not saved</h3>
      ${field('origin', `<select id="rq-origin"><option value="stub" ${state.req.origin === 'stub' ? 'selected' : ''}>stub</option><option value="real" ${state.req.origin === 'real' ? 'selected' : ''}>real</option></select>`, state.req.origin === 'real')}
      ${sids}
      <label class="field" style="flex-direction:column;align-items:stretch">next requests (segment paths, one per line)<textarea id="rq-seg" rows="3" spellcheck="false" style="font-family:var(--mono);font-size:11px;border:1px solid var(--hair)">${esc(state.req.segments.join('\n'))}</textarea></label>
    </div></div>`;
  $$('[data-aspect]', body).forEach((s) => s.addEventListener('change', () => {
    const values = p.aspects[s.dataset.aspect];
    d.aspects ||= {};
    // an explicit pools=deployed stays: without it the What-If opens on the protected twin again
    const keep = s.dataset.aspect === 'pools' && baseInfo(d.base).protected_configured;
    if (s.value === values[0] && !keep) delete d.aspects[s.dataset.aspect]; else d.aspects[s.dataset.aspect] = s.value;
    loadConfig();
  }));
  const setFault = () => {
    const f = { status: +$('#of-status', body).value || undefined, delay_ms: +$('#of-delay', body).value || undefined, cache_control: $('#of-cc', body).value.trim() || undefined };
    const kept = Object.fromEntries(Object.entries(f).filter(([, v]) => v !== undefined));
    if (Object.keys(kept).length) d.origin_fault = kept; else delete d.origin_fault;
    refreshCounts();
  };
  ['#of-status', '#of-delay', '#of-cc'].forEach((s) => $(s, body).addEventListener('change', setFault));
  $('#fv', body).addEventListener('change', (e) => { if (+e.target.value > 0) d.fastly_version = +e.target.value; else delete d.fastly_version; refreshCounts(); });
  $('#dbg', body).addEventListener('change', (e) => { if (e.target.value) ov('cloudfront').debug_enabled = e.target.value; else delete ov('cloudfront').debug_enabled; refreshCounts(); });
  $('#ban-add', body).addEventListener('click', () => {
    const kind = $('#ban-kind', body).value, value = $('#ban-value', body).value.trim();
    if (!value) return;
    if (`bl_${kind}` in fastly) ((ov('fastly'))[`bl_${kind}`] ||= {})[value] = '0';   // "<exp>|<created>": exp 0 is a permanent ban
    if (Object.keys(kvs).length) ov('cloudfront')[`bl_${kind}_${value}`] = '1';
    renderModal();
  });
  $$('[data-unban]', body).forEach((b) => b.addEventListener('click', () => {
    const [k, v, where] = b.dataset.unban.split('|');
    if (where === 'Fastly') delete d.overrides.fastly[`bl_${k}`][v]; else delete d.overrides.cloudfront[`bl_${k}_${v}`];
    renderModal();
  }));
  $('#rq-origin', body).addEventListener('change', (e) => { state.req.origin = e.target.value; });
  $$('[data-fault]', body).forEach((s) => s.addEventListener('change', () => {
    const values = p.sid_faults[s.dataset.fault];
    if (s.value === values[0]) delete state.req.faults[s.dataset.fault]; else state.req.faults[s.dataset.fault] = s.value;
    renderModal();
  }));
  $('#rq-seg', body).addEventListener('change', (e) => { state.req.segments = e.target.value.split('\n').map((x) => x.trim()).filter(Boolean); });
}

function renderSR(body) {
  const sr = M.cfg.sr || {};
  const keys = Object.keys(sr);
  M.sub.sr ||= keys.find((k) => k === 'cfg:' + (baseInfo(state.setup.base).service || 'live')) || keys[0];
  const key = M.sub.sr;
  const patches = M.draft.overrides?.stream_router || {};
  const value = patches[key] !== undefined ? applyPatch(sr[key], patches[key]) : sr[key];
  body.innerHTML = `<div class="split"><ul class="keys-list">${keys.map((k) => `<li data-k="${esc(k)}" class="${k === key ? 'on' : ''}"><span>${esc(k)}</span>${patches[k] !== undefined ? '<i>●</i>' : ''}</li>`).join('')}</ul>
    <div style="display:flex;flex-direction:column;min-height:0"><div class="edhead"><b>${esc(key)}</b><span>the whole value of the config store key; on change the page keeps the RFC 7386 merge patch from the deployed value</span>
    <span class="grow"></span>${patches[key] !== undefined ? '<button class="small" id="sr-revert">deployed value</button>' : ''}</div>
    <textarea class="code" id="sr-ed" spellcheck="false">${esc(JSON.stringify(value, null, 2))}</textarea>
    <div class="quiet" id="sr-msg">${patches[key] !== undefined ? 'patch: ' + esc(JSON.stringify(patches[key])).slice(0, 400) : 'deployed'}</div></div></div>`;
  $$('[data-k]', body).forEach((li) => li.addEventListener('click', () => { M.sub.sr = li.dataset.k; renderSR(body); }));
  $('#sr-revert', body)?.addEventListener('click', () => { delete ov('stream_router')[key]; renderSR(body); refreshCounts(); });
  const ed = $('#sr-ed', body);
  ed.addEventListener('input', () => {
    let parsed;
    try { parsed = JSON.parse(ed.value); } catch (err) { ed.classList.add('bad'); $('#sr-msg', body).textContent = `not JSON: ${err.message}`; return; }
    ed.classList.remove('bad');
    const patch = mergePatch(sr[key], parsed);
    if (patch === undefined) delete ov('stream_router')[key];
    else if (patch && typeof patch === 'object') ov('stream_router')[key] = patch;
    else { ed.classList.add('bad'); $('#sr-msg', body).textContent = 'the value must stay a JSON object (the Stream Router overrides are merge patches)'; return; }
    $('#sr-msg', body).textContent = patch === undefined ? 'deployed' : 'patch: ' + JSON.stringify(patch).slice(0, 400);
    $$('[data-k]', body).forEach((li) => { li.querySelector('i')?.remove(); if (ov('stream_router')[li.dataset.k] !== undefined) li.insertAdjacentHTML('beforeend', '<i>●</i>'); });
    refreshCounts();
  });
}

// a key/value grid of a flat string map: edits are kept as {key: value | null (removed)}
function grid(box, deployed, getPatch, setPatch, secretRow) {
  const draw = () => {
    const patch = getPatch() || {};
    const keys = [...new Set([...Object.keys(deployed), ...Object.keys(patch)])].sort();
    box.innerHTML = `<table class="grid"><tr><th>key</th><th>value</th><th></th></tr>${keys.map((k) => {
      const removed = patch[k] === null, changed = k in patch && !removed;
      const v = changed ? patch[k] : deployed[k] ?? '';
      const secret = secretRow(k), shown = !secret || state.reveal.has('g:' + k);
      return `<tr class="${changed ? 'changed' : ''} ${removed ? 'removed' : ''}"><td style="width:34%"><input value="${esc(k)}" readonly></td>
        <td><input data-v="${esc(k)}" type="${shown ? 'text' : 'password'}" value="${esc(v)}" spellcheck="false"></td>
        <td class="ctl">${secret ? `<button class="icon" data-eye="${esc(k)}" title="show / hide">${shown ? '◉' : '◎'}</button>` : ''}
        ${k in patch ? `<button class="icon" data-undo="${esc(k)}" title="deployed value">↺</button>` : ''}
        ${!removed ? `<button class="icon" data-rm="${esc(k)}" title="remove">✕</button>` : ''}</td></tr>`;
    }).join('')}<tr><td><input id="new-k" placeholder="new key"></td><td><input id="new-v" placeholder="value"></td><td class="ctl"><button class="icon" id="new-add" title="add">＋</button></td></tr></table>`;
    const set = (k, v) => {
      const p = { ...(getPatch() || {}) };
      if (v === undefined || (v !== null && deployed[k] === v)) delete p[k]; else p[k] = v;
      setPatch(p);
      refreshCounts();
    };
    $$('[data-v]', box).forEach((i) => i.addEventListener('change', () => { set(i.dataset.v, i.value); draw(); }));
    $$('[data-rm]', box).forEach((b) => b.addEventListener('click', () => { set(b.dataset.rm, k_in(deployed, b.dataset.rm) ? null : undefined); draw(); }));
    $$('[data-undo]', box).forEach((b) => b.addEventListener('click', () => { set(b.dataset.undo, undefined); draw(); }));
    $$('[data-eye]', box).forEach((b) => b.addEventListener('click', () => { const id = 'g:' + b.dataset.eye; state.reveal.has(id) ? state.reveal.delete(id) : state.reveal.add(id); draw(); }));
    $('#new-add', box).addEventListener('click', () => { const k = $('#new-k', box).value.trim(); if (k) { set(k, $('#new-v', box).value); draw(); } });
  };
  draw();
}
const k_in = (o, k) => Object.prototype.hasOwnProperty.call(o, k);

function textEditor(box, title, deployed, get, set) {
  box.innerHTML = `<div class="edhead"><b>${esc(title)}</b><span>${get() !== undefined ? 'edited: the engine restarts with this file' : 'deployed'}</span><span class="grow"></span>
    ${get() !== undefined ? '<button class="small" id="tx-revert">deployed text</button>' : ''}</div>
    <textarea class="code" id="tx" spellcheck="false" style="min-height:58vh">${esc(get() ?? deployed ?? '')}</textarea>`;
  $('#tx', box).addEventListener('change', (e) => { set(e.target.value === (deployed ?? '') ? undefined : e.target.value); textEditor(box, title, deployed, get, set); refreshCounts(); });
  $('#tx-revert', box)?.addEventListener('click', () => { set(undefined); textEditor(box, title, deployed, get, set); refreshCounts(); });
}
const setFile = (k) => (v) => { M.draft.files ||= {}; if (v === undefined) delete M.draft.files[k]; else M.draft.files[k] = v; };

// the deployed pools send viewers to the nominal edges, which hold no token table, KVS or function: say where they are
const twinHint = () => baseInfo(M.draft.base).protected_configured && (M.draft.aspects?.pools || 'deployed') === 'deployed'
  ? ' <b>This shows the nominal edges (no token tables, no KVS: as deployed). The protected edges hold them: set Shortcuts → Pools → protected.</b>' : '';
function renderFastly(body) {
  const tables = M.cfg.fastly || {};
  const names = Object.keys(tables);
  M.sub.fastly ||= names.find((n) => n === 'token_config') || names[0] || '#vcl';
  const cur = M.sub.fastly;
  const patch = M.draft.overrides?.fastly || {};
  body.innerHTML = `<p class="hint">The edge dictionaries of the VCL (Fastly tables). A change applies per request; the whole VCL restarts the engine.${twinHint()}</p>
    <div class="tablist">${names.map((n) => `<button data-t="${esc(n)}" class="${n === cur ? 'on' : ''}">${esc(n)} ${patch[n] && Object.keys(patch[n]).length ? '<i>●</i>' : ''}<span class="quiet"> ${Object.keys(tables[n]).length}</span></button>`).join('')}
    <button data-t="#vcl" class="${cur === '#vcl' ? 'on' : ''}">whole VCL ${M.draft.files?.vcl ? '<i>●</i>' : ''}</button></div><div id="fx"></div>`;
  $$('[data-t]', body).forEach((b) => b.addEventListener('click', () => { M.sub.fastly = b.dataset.t; renderFastly(body); }));
  const box = $('#fx', body);
  if (cur === '#vcl') textEditor(box, 'edge.vcl', M.cfg.vcl, () => M.draft.files?.vcl, setFile('vcl'));
  else grid(box, tables[cur] || {}, () => patch[cur], (p) => { if (Object.keys(p).length) ov('fastly')[cur] = p; else delete ov('fastly')[cur]; }, () => cur === 'jwt_keys');
}

function renderCloudFront(body) {
  M.sub.cf ||= 'kvs';
  const cur = M.sub.cf;
  body.innerHTML = `<p class="hint">The KeyValueStore the edge function reads, and the function code itself.${twinHint()}</p>
    <div class="tablist"><button data-c="kvs" class="${cur === 'kvs' ? 'on' : ''}">KVS ${Object.keys(M.draft.overrides?.cloudfront || {}).length ? '<i>●</i>' : ''}</button>
    <button data-c="fn" class="${cur === 'fn' ? 'on' : ''}">edge function ${M.draft.files?.cf_function ? '<i>●</i>' : ''}</button></div><div id="cx"></div>`;
  $$('[data-c]', body).forEach((b) => b.addEventListener('click', () => { M.sub.cf = b.dataset.c; renderCloudFront(body); }));
  const box = $('#cx', body);
  if (cur === 'fn') {
    if (!M.cfg.cf_function && !M.draft.files?.cf_function) { box.innerHTML = '<p class="empty">this CloudFront edge runs no function</p>'; return; }
    textEditor(box, 'edge function', M.cfg.cf_function, () => M.draft.files?.cf_function, setFile('cf_function'));
  } else {
    grid(box, M.cfg.cloudfront || {}, () => M.draft.overrides?.cloudfront, (p) => { M.draft.overrides ||= {}; M.draft.overrides.cloudfront = p; }, (k) => SECRET.test(k));
  }
}

const norm = (v) => { try { const j = JSON.parse(v); if (j && typeof j === 'object' && 'key' in j) return String(j.key); } catch { /* bare */ } return String(v ?? ''); };

function renderSecrets(body) {
  const rows = M.cfg.secrets || [];
  // every value a key name has across the SR secret store, Secrets Manager, the KVS and the Fastly jwt_keys
  const seen = {};
  const note = (name, where, v) => { if (v !== undefined && v !== null && v !== '') (seen[name] ||= []).push([where, norm(v)]); };
  rows.forEach((r) => note(r.name, r.source.startsWith('AWS') ? 'Secrets Manager' : 'SR store', r.value));
  for (const [k, v] of Object.entries(M.cfg.cloudfront || {})) if (seen[k]) note(k, 'CloudFront KVS', v);
  for (const [k, v] of Object.entries(M.cfg.fastly?.jwt_keys || {})) if (seen[k]) note(k, 'Fastly jwt_keys', v);
  const patch = M.draft.overrides?.stream_router_secrets || {};
  const editable = (r) => !r.source.startsWith('AWS');
  const draw = () => {
    body.innerHTML = `<p class="hint">Values are masked: the eye shows one. A Stream Router secret store entry can be changed for this setup (a rotation, a wrong key); AWS Secrets Manager rows are read only. A key whose value differs between two places is marked.</p>
      <table class="grid"><tr><th>name</th><th>value</th><th></th><th>source</th><th>consistency</th></tr>${rows.map((r, i) => {
      const id = `s:${i}`, shown = state.reveal.has(id);
      const changed = editable(r) && r.name in patch;
      const v = changed ? (patch[r.name] ?? '') : r.value ?? '';
      const places = seen[r.name] || [];
      const distinct = new Set(places.map(([, x]) => x));
      const mark = distinct.size > 1 ? `differs: ${places.map(([w]) => w).join(' / ')}` : places.length > 1 ? `<span class="ok-mark">same in ${places.length} places</span>` : '';
      return `<tr class="${changed ? 'changed' : ''}"><td style="width:20%"><input value="${esc(r.name)}" readonly></td>
        <td><input data-s="${i}" type="${shown ? 'text' : 'password'}" value="${esc(v)}" ${editable(r) ? '' : 'readonly'} spellcheck="false"></td>
        <td class="ctl"><button class="icon" data-eye="${i}" title="show / hide">${shown ? '◉' : '◎'}</button>${changed ? `<button class="icon" data-undo="${i}" title="deployed value">↺</button>` : ''}</td>
        <td class="src">${esc(r.source)}</td><td class="mark">${mark}</td></tr>`;
    }).join('')}</table>${rows.length ? '' : '<p class="empty">no secret in this bundle</p>'}`;
    $$('[data-eye]', body).forEach((b) => b.addEventListener('click', () => { const id = 's:' + b.dataset.eye; state.reveal.has(id) ? state.reveal.delete(id) : state.reveal.add(id); draw(); }));
    $$('[data-s]', body).forEach((inp) => inp.addEventListener('change', () => {
      const r = rows[+inp.dataset.s];
      if (inp.value === (r.value ?? '')) delete ov('stream_router_secrets')[r.name]; else ov('stream_router_secrets')[r.name] = inp.value;
      draw(); refreshCounts();
    }));
    $$('[data-undo]', body).forEach((b) => b.addEventListener('click', () => { delete ov('stream_router_secrets')[rows[+b.dataset.undo].name]; draw(); refreshCounts(); }));
  };
  draw();
}

function renderGit(body) {
  const g = M.draft.git || {};
  body.innerHTML = `<div class="grid3"><div style="grid-column: span 2"><h3>git worktrees</h3>
    <p class="hint">A branch to test before it is deployed. The Stream Router of a stream-router worktree is built (fastly compute build, cached by commit and diff); a cdn-video worktree gives the CloudFront edge function.</p>
    ${field('stream-router worktree', `<input id="g-sr" style="width:460px" value="${esc(g.stream_router || '')}" placeholder="~/Documents/stream-router-…">`, !!g.stream_router)}
    ${field('cdn-video worktree', `<input id="g-cdn" style="width:460px" value="${esc(g.cdn_video || '')}" placeholder="~/Documents/cdn-video-…">`, !!g.cdn_video)}
    ${field('Stream Router .wasm', `<input id="g-wasm" style="width:460px" value="${esc(M.draft.overrides?.stream_router_wasm || '')}" placeholder=".local/…/main.wasm (a build under .local/)">`, !!M.draft.overrides?.stream_router_wasm)}
    </div></div>`;
  const set = (k, v) => { M.draft.git ||= {}; if (v) M.draft.git[k] = v; else delete M.draft.git[k]; refreshCounts(); };
  $('#g-sr', body).addEventListener('change', (e) => set('stream_router', e.target.value.trim()));
  $('#g-cdn', body).addEventListener('change', (e) => set('cdn_video', e.target.value.trim()));
  $('#g-wasm', body).addEventListener('change', (e) => {
    const v = e.target.value.trim();
    M.draft.overrides ||= {};
    if (v) M.draft.overrides.stream_router_wasm = v; else delete M.draft.overrides.stream_router_wasm;
    refreshCounts();
  });
}

function applyWhatIf() {
  state.setup = cleanSetup(M.draft);
  closeWhatIf();
  refreshSetup();
}

// ---------------------------------------------------------------- wiring
async function init() {
  setupPanZoom();
  $('#ask').addEventListener('submit', (e) => { e.preventDefault(); run(); });
  $('#go').addEventListener('click', () => run());
  $('#base').addEventListener('change', async (e) => {
    state.root = null; state.view = null; state.rootA = null; state.viewA = null; state.topo = null; state.shown = null;
    await setBase(e.target.value);
  });
  $('#open').addEventListener('click', (e) => { e.stopPropagation(); openCustom(e.currentTarget); });
  $('#whatif').addEventListener('click', openWhatIf);
  $('#compare').addEventListener('click', () => setCompare(!state.compare));
  $('#m-close').addEventListener('click', closeWhatIf);
  $('#m-apply').addEventListener('click', applyWhatIf);
  $('#m-reset').addEventListener('click', () => { M.draft = { base: state.setup.base }; renderModal(); });
  $('#m-save').addEventListener('click', (e) => { e.stopPropagation(); saveCustom(e.currentTarget, M.draft, () => { closeWhatIf(); }); });
  $('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeWhatIf(); });
  document.addEventListener('click', (e) => { if (!e.target.closest('#pop')) closePop(); if (!e.target.closest('#pages')) $('#pages').open = false; });
  $('#help-toggle').addEventListener('click', (e) => { e.preventDefault(); $('#help').hidden = !$('#help').hidden; });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { $('#pages').open = false; if (!$('#modal').hidden) closeWhatIf(); else if (!$('#pop').hidden) closePop(); else select(null); return; }
    const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName) || !$('#modal').hidden;
    if (e.key === '/' && !typing) { e.preventDefault(); $('#url').focus(); }
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'f' || e.key === 'F') fit();
    if (e.key === '+' || e.key === '=') zoomBy(1.25);
    if (e.key === '-' || e.key === '_') zoomBy(0.8);
    if (e.key === '[' || e.key === 'l' || e.key === 'L') fold('left');
    if (e.key === ']' || e.key === 'r' || e.key === 'R') fold('right');
    if (e.key === 'ArrowRight') { e.preventDefault(); stepBy(1); }
    if (e.key === 'ArrowLeft') { e.preventDefault(); stepBy(-1); }
  });
  $('#reset').addEventListener('click', reset);
  try {
    await loadProfiles();
  } catch (err) { $('#verdict').innerHTML = `<p class="err">${esc(err.message)}</p>`; return; }
  const q = new URLSearchParams(location.search);
  const decode = (s) => JSON.parse(decodeURIComponent(escape(atob(s.replace(/-/g, '+').replace(/_/g, '/')))));
  const runnable = state.profiles.bases.filter((b) => b.runnable);
  const wanted = localStorage.getItem('explorer.base');
  let base = (runnable.find((b) => b.id === wanted) || runnable.find((b) => b.id === 'm6web-staging-live') || runnable[0])?.id;
  try {
    if (q.get('token')) $('#token').value = q.get('token');
    if (q.get('entry')) $('#entry').value = q.get('entry');
    if (q.get('custom')) await loadCustom(q.get('custom'));
    else if (q.get('setup')) { state.setup = cleanSetup(decode(q.get('setup'))); base = state.setup.base; }
    else await setBase(base, false);
    if (!q.get('custom')) { $('#base').value = state.setup.base || base; state.setup.base ||= base; refreshSetup(); await show(state.setup.base); }
    if (q.get('a')) { setCompare(true); const a = decode(q.get('a')); $('#cmp-a').value = a.custom ? `custom:${a.custom}` : `base:${a.base}`; }
    if (q.get('req')) {                          // a link from `tiktok explore`: the request body as it was run
      const given = decode(q.get('req'));
      $('#url').value = given.url;
      if (given.setup && !given.setup.custom) { state.setup = cleanSetup(given.setup); $('#base').value = state.setup.base; refreshSetup(); }
      run(given);
    } else if (q.get('vector') || q.get('url')) { $('#url').value = q.get('vector') || q.get('url'); run(); }
  } catch (err) {                               // the page stays usable: the default base, a clean address
    history.replaceState(null, '', location.pathname);
    state.custom = null; state.customSetup = null;
    await setBase(base, false).catch(() => {});
    $('#verdict').innerHTML = `<p class="err">bad link: ${esc(err.message)}</p>`;
  }
}

function reset() {
  for (const k of Object.keys(localStorage)) if (k.startsWith('explorer.')) localStorage.removeItem(k);
  location.href = location.pathname;
}

init();
