// app.js — the tiktok trace debugger. One recorded trace, scrubbed step by step: the graph lights
// the node and part a step belongs to, the track shows where every query parameter stands, the
// environment box shows the request as the step left it. No framework, no build.

const $ = (sel) => document.querySelector(sel);
const NS = 'http://www.w3.org/2000/svg';

const HOPS = {
  player: { label: 'Player', x: 6, y: 10, w: 140 },
  proxylegacy: { label: 'Proxylegacy', x: 176, y: 92, w: 158 },
  sr: { label: 'Stream Router', x: 6, y: 180, w: 140 },
  fastly: { label: 'Fastly edge', x: 6, y: 274, w: 158 },
  cloudfront: { label: 'CloudFront edge', x: 176, y: 274, w: 158 },
  middle: { label: 'Middle CloudFront', x: 91, y: 352, w: 158 },   // y follows the edges (buildGraph)
  origin: { label: 'Origin shield · packager', x: 85, y: 438, w: 170 },
};
// player -> cloudfront: the DNS failover (Route 53 secondary answers the SR hostname with the CloudFront edge)
const LINKS = [['player', 'sr'], ['player', 'proxylegacy'], ['proxylegacy', 'sr'], ['player', 'cloudfront'], ['sr', 'fastly'], ['sr', 'cloudfront'], ['fastly', 'middle'],
               ['cloudfront', 'middle'], ['middle', 'origin']];
const EDGES = ['fastly', 'cloudfront'];
const PART_LABEL = { 'origin-req': 'origin req', 'viewer-req': 'viewer req', 'origin-resp': 'origin resp',
                     'viewer-resp': 'viewer resp' };
// What each part of a node does, for its tooltip.
const PART_HELP = {
  request: 'the request the player sends', response: 'what the player gets back',
  route: 'Stream Router picks the edge and issues the SID',
  recv: 'vcl_recv: the request comes in (token check, normalisation)', hash: 'vcl_hash: builds the cache key',
  miss: 'vcl_miss: cache miss, the request is prepared for the origin', pass: 'vcl_pass: bypasses the cache',
  fetch: 'vcl_fetch: the origin response comes back (TTL)', deliver: 'the response is sent back to the client',
  error: 'vcl_error: a synthetic response (e.g. a rejected token)',
  behavior: 'the cache behavior matched by path', 'viewer-req': 'viewer-request functions (token check, rewrites)',
  cache: 'cache lookup on the cache key', 'origin-req': 'the request sent to the origin on a miss',
  'origin-resp': 'origin-response functions', 'viewer-resp': 'viewer-response functions',
  received: 'what the middle receives from the edge', respond: 'the origin answers',
};
const CF_PARTS = ['behavior', 'viewer-req', 'cache', 'origin-req', 'origin-resp', 'viewer-resp', 'deliver'];
const DEFAULT_PARTS = {
  player: ['request', 'response'], proxylegacy: ['recv'], sr: ['route'],
  fastly: ['recv', 'hash', 'miss', 'pass', 'fetch', 'deliver', 'error'],
  cloudfront: CF_PARTS, middle: ['received', ...CF_PARTS], origin: ['respond'],
};
const RETURN_PARTS = new Set(['origin:respond', 'middle:origin-resp', 'middle:viewer-resp', 'middle:deliver',
                              'fastly:fetch', 'fastly:deliver', 'fastly:error', 'fastly:log',
                              'cloudfront:origin-resp', 'cloudfront:viewer-resp', 'cloudfront:deliver', 'player:response']);

const state = {
  meta: null, trace: null, edge: null, i: 0, origin: 'stub', playing: null,
  geometry: {}, packet: { x: 170, y: 30 }, hoverCol: null,
  first: null,                                   // viewer 1's trace while viewer 2's is shown
  stores: null, overrides: loadOverrides(),      // the store panel
  matrix: null,                                  // {vector, verdicts} of a Combination opened from the Matrix screen
};
const VERDICT = { hit: 'HIT', miss: 'MISS', expired: 'EXPIRED', pass: 'PASS' };

// ---------------------------------------------------------------- helpers
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') node.className = v;
    else if (k === 'html') node.innerHTML = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') node.setAttribute('class', v);
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const fill = (node, ...kids) => node.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function claimsTitle() {
  const claims = state.trace?.sid?.claims;
  return claims ? Object.entries(claims).map(([k, v]) => `${k}: ${v}`).join('\n') : 'SID';
}

// Placeholders become chips; the query part of a URL is dimmed with its keys highlighted.
function tokens(html) {
  return html
    .replaceAll('⟨SID⟩', `<span class="tok" title="${esc(claimsTitle())}">SID</span>`)
    .replaceAll('⟨srtoken⟩', '<span class="tok srtoken" title="BFF srtoken (HS512)">srtoken</span>')
    .replaceAll('⟨sig⟩', '<span class="tok sig" title="SID signature">sig</span>');
}

function urlHtml(url) {
  if (!url) return '<span class="q">—</span>';
  const [base, query] = String(url).split(/\?(.*)/s);
  let out = esc(base);
  if (query !== undefined) {
    const parts = query.split('&').map((kv) => {
      const [k, ...v] = kv.split('=');
      return `<span class="qk">${esc(k)}</span>${v.length ? '=' + esc(v.join('=')) : ''}`;
    });
    out += `<span class="q">?${parts.join('<span class="q">&amp;</span>')}</span>`;
  }
  return tokens(out);
}

const hopLabel = (hop) => HOPS[hop]?.label || hop;
const timeline = () => (state.trace && state.edge ? state.trace.timelines[state.edge] : []);
const current = () => timeline()[state.i];
const ghostEdge = () => EDGES.find((e) => e !== state.edge);

function age(ts) {
  if (!ts) return '?';
  const s = Date.now() / 1000 - ts;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

// The environment as it stood before step i: each field keeps its last value.
function seenBefore(i) {
  const seen = {};
  const T = timeline();
  for (let j = 0; j < i; j++) {
    const env = T[j].env || {};
    for (const [k, v] of Object.entries(env)) if (v !== null && v !== undefined) seen[k] = v;
    if ('url' in env) seen.sid_at = env.sid_at ?? null;
  }
  return seen;
}

// ---------------------------------------------------------------- graph
function urlRoute(value, points) {
  if (value.startsWith('/') && !value.startsWith('//')) return 'direct';
  try {
    const url = new URL(value);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password ||
        (url.port && !['80', '443'].includes(url.port)) || url.hash) return null;
    return points?.[url.hostname] || null;
  } catch { return null; }
}

function previewRoute() {
  $('#viewer-ip-control').hidden = !$('#through-proxy').checked;
  const route = state.trace?.input?.route || ($('#through-proxy').checked ? 'proxylegacy' : 'direct');
  const proxy = route === 'proxylegacy';
  $('#node-proxylegacy')?.classList.toggle('route-unused', !proxy);
  for (const [id, selected] of [['player-sr', route === 'direct'],
                              ['player-proxylegacy', proxy], ['proxylegacy-sr', proxy]]) {
    const link = $(`#link-${id}`);
    link?.classList.toggle('route-selected', selected);
    link?.classList.toggle('route-unused', !selected);
  }
}

function partRows(hop) {
  const parts = state.trace?.parts?.[hop] || DEFAULT_PARTS[hop];
  const perRow = parts.length > 2 ? 2 : parts.length;
  const rows = [];
  for (let i = 0; i < parts.length; i += perRow) rows.push(parts.slice(i, i + perRow));
  return rows;
}

function buildGraph() {
  const g = $('#graph');
  fill(g);
  const defs = svg('defs', {},
    svg('filter', { id: 'glow', x: '-50%', y: '-50%', width: '200%', height: '200%' },
      svg('feGaussianBlur', { stdDeviation: '2.2', result: 'b' }),
      svg('feMerge', {}, svg('feMergeNode', { in: 'b' }), svg('feMergeNode', { in: 'SourceGraphic' }))));
  g.append(defs);
  const geometry = {};
  for (const [hop, spec] of Object.entries(HOPS)) {
    const rows = partRows(hop);
    const h = 34 + rows.length * 21 + 4;
    geometry[hop] = { ...spec, h, parts: {} };
  }
  // The middle and the origin stack under the taller edge, whatever their part counts.
  geometry.middle.y = Math.max(...EDGES.map((e) => geometry[e].y + geometry[e].h)) + 40;
  geometry.origin.y = geometry.middle.y + geometry.middle.h + 34;
  const linkLayer = svg('g', {});
  g.append(linkLayer);
  for (const [a, b] of LINKS) {
    const A = geometry[a], B = geometry[b];
    const x1 = A.x + A.w / 2, y1 = A.y + A.h, x2 = B.x + B.w / 2, y2 = B.y;
    const my = (y1 + y2) / 2;
    linkLayer.append(svg('path', { class: 'edge-line', id: `link-${a}-${b}`, d: `M${x1},${y1} C${x1},${my} ${x2},${my} ${x2},${y2}` }));
  }
  for (const [hop, geo] of Object.entries(geometry)) {
    const node = svg('g', { class: 'node', id: `node-${hop}`, transform: `translate(${geo.x},${geo.y})` });
    node.append(svg('rect', { class: 'box', width: geo.w, height: geo.h, rx: 6 }));
    node.append(svg('text', { class: 'label', x: 10, y: 17 }, geo.label));
    node.append(svg('text', { class: 'sub', x: 10, y: 29, id: `sub-${hop}` }, ''));
    node.append(svg('text', { class: 'status', x: geo.w - 10, y: 17, 'text-anchor': 'end', id: `status-${hop}` }, ''));
    const rows = partRows(hop);
    const pw = (geo.w - 16 - (rows[0].length - 1) * 5) / rows[0].length;
    rows.forEach((row, r) => row.forEach((part, c) => {
      const px = 8 + c * (pw + 5), py = 36 + r * 21;
      const p = svg('g', { class: 'part', id: `part-${hop}-${part}`, transform: `translate(${px},${py})`,
                           onclick: (ev) => { ev.stopPropagation(); jumpToPart(hop, part); } });
      p.append(svg('title', {}, `${geo.label} · ${PART_LABEL[part] || part}: ${PART_HELP[part] || part}. Click to jump to its step.`));
      p.append(svg('rect', { width: pw, height: 16, rx: 3 }));
      p.append(svg('text', { x: pw / 2, y: 11.5, 'text-anchor': 'middle' }, PART_LABEL[part] || part));
      node.append(p);
      geo.parts[part] = { x: geo.x + px + 1, y: geo.y + py + 8 };
    }));
    node.append(svg('title', { id: `tip-${hop}` }, geo.label));
    node.addEventListener('click', () => { if (node.classList.contains('ghost')) switchEdge(); });
    g.append(node);
  }
  const packet = svg('circle', { id: 'packet', r: 4, cx: state.packet.x, cy: state.packet.y, opacity: 0 });
  g.append(packet);
  const bottom = Math.max(...Object.values(geometry).map((geo) => geo.y + geo.h)) + 12;
  g.setAttribute('viewBox', `0 0 340 ${bottom}`);
  state.geometry = geometry;
  previewRoute();
}

function updateGraph() {
  previewRoute();
  const T = timeline();
  const s = current();
  const trace = state.trace;
  for (const hop of Object.keys(HOPS)) {
    const node = $(`#node-${hop}`);
    node.classList.remove('active', 'visited', 'ghost', 'blocked');
    for (const part of (trace?.parts?.[hop] || DEFAULT_PARTS[hop])) {
      $(`#part-${hop}-${part}`)?.classList.remove('active', 'visited', 'skipped', 'blocked', 'hover');
    }
    $(`#status-${hop}`).textContent = '';
  }
  if (!trace || !s) {
    $('#packet').setAttribute('opacity', 0);
    document.querySelectorAll('.edge-line').forEach((l) => l.classList.remove('walked', 'ghost'));
    return;
  }
  // Hosts as subtitles, and which edge Stream Router picked.
  $('#sub-sr').textContent = 'local Viceroy';
  // Stream Router may pick a legacy edge (legacy-edge-cf-…, from the pool's legacyHosts). tier 'legacy': the Tracer
  // ran the legacy pair from its own bundle; otherwise (a bundle without them) it ran the modern edge's config there,
  // and the node says so instead of passing it off as the real path.
  const simulatedLegacy = trace.tier === 'legacy';
  const legacy = !simulatedLegacy && trace.chosen && (trace.chosen_host || '').startsWith('legacy-') ? trace.chosen : null;
  for (const edge of EDGES) {
    const host = edge === legacy ? trace.chosen_host : (trace.hosts?.[edge] || '');
    $(`#sub-${edge}`).textContent = (trace.chosen === edge ? '● ' : '') + host.replace(/\.(live|vod)\.staging\.6cloud\.fr$/, '');
    $(`#node-${edge}`).classList.toggle('legacy', edge === legacy);
    $(`#node-${edge}`).classList.toggle('legacy-simulated', simulatedLegacy);
  }
  $('#sub-middle').textContent = 'middle-cf';
  $('#sub-origin').textContent = trace.input?.origin === 'real' ? 'staging' : 'stub';
  $('#sub-player').textContent = trace.input?.route === 'dns_failover' ? 'DNS failover → CloudFront' : trace.input?.client_ip || '';

  const hopsInTimeline = new Set(T.map((x) => x.hop));
  const visited = new Set(T.slice(0, state.i + 1).map((x) => `${x.hop}:${x.part}`));
  const everywhere = new Set(T.map((x) => `${x.hop}:${x.part}`));
  for (const hop of hopsInTimeline) {
    for (const part of trace.parts[hop] || []) {
      const p = $(`#part-${hop}-${part}`);
      if (!p) continue;
      if (visited.has(`${hop}:${part}`)) p.classList.add('visited');
      else if (!everywhere.has(`${hop}:${part}`)) p.classList.add('skipped');
    }
    const blocked = T.find((x) => x.hop === hop && x.status === 'blocked');
    if (blocked) {
      $(`#part-${blocked.hop}-${blocked.part}`)?.classList.add('blocked');
      if (T.indexOf(blocked) <= state.i) $(`#node-${hop}`).classList.add('blocked');
    }
    if (T.slice(0, state.i + 1).some((x) => x.hop === hop)) $(`#node-${hop}`).classList.add('visited');
  }
  $(`#node-${ghostEdge()}`).classList.add('ghost');
  for (const edge of EDGES) {
    $(`#tip-${edge}`).textContent = `${hopLabel(edge)}${trace.chosen === edge ? ' (● chosen by Stream Router)' : ''}`
      + (edge === legacy ? `: Stream Router chose the legacy edge ${trace.chosen_host}, not in this bundle (tiktok reconfig): this trace runs the modern edge's config` : '')
      + (simulatedLegacy ? `: legacy edge ${trace.hosts?.[edge] || ''}, simulated from its own deployed config` : '')
      + (edge === ghostEdge() ? ': not on this trace, click to see what would have happened there (g)' : '');
  }
  $(`#node-${s.hop}`).classList.add('active');
  $(`#part-${s.hop}-${s.part}`)?.classList.add('active');
  for (const edge of EDGES) {
    const out = trace.outcome?.[edge];
    if (out?.status) {
      const st = $(`#status-${edge}`);
      st.textContent = out.status;
      st.setAttribute('fill', out.status >= 400 ? 'var(--bad)' : 'var(--ok)');
    }
  }

  // Links walked so far (both directions), and the ghost branch dashed.
  document.querySelectorAll('.edge-line').forEach((l) => l.classList.remove('walked', 'ghost'));
  for (let j = 1; j <= state.i; j++) {
    const a = T[j - 1].hop, b = T[j].hop;
    if (a !== b) ($(`#link-${a}-${b}`) || $(`#link-${b}-${a}`))?.classList.add('walked');
  }
  const ghost = ghostEdge();
  $(`#link-sr-${ghost}`)?.classList.add('ghost');
  $(`#link-${ghost}-middle`)?.classList.add('ghost');

  movePacket(s);
}

function movePacket(s) {
  const target = state.geometry[s.hop]?.parts?.[s.part] || { x: 170, y: 30 };
  const packet = $('#packet');
  packet.setAttribute('opacity', 1);
  const goingBack = timeline().slice(0, state.i + 1).some((x) => RETURN_PARTS.has(`${x.hop}:${x.part}`));
  packet.classList.toggle('up', goingBack);
  const from = { ...state.packet };
  const start = performance.now();
  const dur = 380;
  const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
  cancelAnimationFrame(state.anim);
  const frame = (now) => {
    const t = Math.min(1, (now - start) / dur);
    const k = ease(t);
    state.packet = { x: from.x + (target.x - from.x) * k, y: from.y + (target.y - from.y) * k };
    packet.setAttribute('cx', state.packet.x);
    packet.setAttribute('cy', state.packet.y);
    if (t < 1) state.anim = requestAnimationFrame(frame);
  };
  state.anim = requestAnimationFrame(frame);
}

function jumpToPart(hop, part) {
  if (hop === ghostEdge()) { switchEdge(); return; }
  const T = timeline();
  // A part with several steps (Fastly snippets): cycle through them on repeated clicks.
  const hits = T.map((s, i) => [s, i]).filter(([s]) => s.hop === hop && s.part === part).map(([, i]) => i);
  if (!hits.length) return;
  const next = hits.find((i) => i > state.i) ?? hits[0];
  go(next);
}

// ---------------------------------------------------------------- track
function buildTrack() {
  const track = $('#track');
  fill(track);
  const T = timeline();
  if (!T.length) return;
  const lanes = state.trace.lanes[state.edge];
  track.style.gridTemplateColumns = `96px repeat(${T.length}, minmax(16px, 1fr))`;
  state.cols = T.map(() => []);
  let row = 1;

  // Hop bands.
  track.append(el('div', { class: 'lbl', style: `grid-row:${row};grid-column:1` }, ''));
  let start = 0;
  for (let i = 1; i <= T.length; i++) {
    if (i === T.length || T[i].hop !== T[start].hop) {
      const band = el('div', { class: 'band', 'data-hop': T[start].hop, title: `${hopLabel(T[start].hop)}: the steps this hop runs`,
                               style: `grid-row:${row};grid-column:${start + 2} / span ${i - start}` },
                      i - start > 2 ? hopLabel(T[start].hop) : T[start].hop === 'cloudfront' ? 'cf' : T[start].hop);
      track.append(band);
      start = i;
    }
  }
  row++;

  // One tick per step.
  track.append(el('div', { class: 'lbl', style: `grid-row:${row};grid-column:1` }, 'step'));
  T.forEach((s, i) => {
    const tick = el('div', { class: `tick ${s.kind === 'snippet' ? 'snippet' : ''} st-${s.status}`,
                             title: `${hopLabel(s.hop)} · ${s.title}\nclick to jump to this step`, style: `grid-row:${row};grid-column:${i + 2}`,
                             'data-col': i });
    track.append(tick);
    state.cols[i].push(tick);
  });
  row++;
  track.append(el('div', { class: 'lanes-sep', style: `grid-row:${row}` }));
  row++;

  // One lane per query parameter, the SID first.
  for (const lane of lanes) {
    track.append(el('div', { class: 'lbl', style: `grid-row:${row};grid-column:1`,
                     title: lane.kind === 'sid' ? 'SID: the session token Stream Router puts in the path' : `query parameter ${lane.name}: what each step does with it` },
                    lane.kind === 'sid' ? el('span', { html: tokens('⟨SID⟩') }) : lane.name));
    lane.cells.forEach((cell, i) => {
      const title = lane.kind === 'sid'
        ? `SID: ${cell.v || 'absent'}`
        : `${lane.name}: ${cell.v === null || cell.v === undefined ? 'absent' : cell.v}`
          + (cell.key !== undefined ? `\nin cache key: ${cell.key ? 'yes' : 'no'}` : '')
          + (cell.fwd !== undefined ? `\nsent to origin: ${cell.fwd ? 'yes' : 'no'}` : '');
      const c = el('div', { class: 'cell', style: `grid-row:${row};grid-column:${i + 2}`, title, 'data-col': i },
                   el('i', { class: `g ${cell.state}` }),
                   cell.key ? el('span', { class: 'mk-key' }) : null,
                   cell.fwd ? el('span', { class: 'mk-fwd' }) : null);
      track.append(c);
      state.cols[i].push(c);
    });
    row++;
  }
  track.onclick = (ev) => {
    const col = ev.target.closest('[data-col]');
    if (col) go(Number(col.dataset.col));
  };
  track.onmouseover = (ev) => {
    const col = ev.target.closest('[data-col]');
    hoverCol(col ? Number(col.dataset.col) : null);
  };
  track.onmouseleave = () => hoverCol(null);
}

function hoverCol(i) {
  if (state.hoverCol !== null) {
    state.cols?.[state.hoverCol]?.forEach((c) => c.classList.remove('col-hover'));
    document.querySelectorAll('.part.hover').forEach((p) => p.classList.remove('hover'));
  }
  state.hoverCol = i;
  if (i === null || !state.cols?.[i]) return;
  state.cols[i].forEach((c) => c.classList.add('col-hover'));
  const s = timeline()[i];
  $(`#part-${s.hop}-${s.part}`)?.classList.add('hover');
}

function updateTrack() {
  const T = timeline();
  (state.cols || []).forEach((cells, i) => cells.forEach((c) => {
    c.classList.toggle('col-on', i === state.i);
    if (c.classList.contains('tick')) {
      c.classList.toggle('on', i === state.i);
      c.classList.toggle('done', i < state.i);
    }
  }));
  document.querySelectorAll('#track .band').forEach((b) => b.classList.toggle('on', b.dataset.hop === T[state.i]?.hop));
  const scrub = $('#scrub');
  scrub.max = Math.max(0, T.length - 1);
  scrub.value = state.i;
  scrub.style.setProperty('--p', `${scrub.max > 0 ? (state.i / scrub.max) * 100 : 0}%`);
  $('#counter').textContent = T.length ? `${state.i + 1} / ${T.length}` : '–';
}

// ---------------------------------------------------------------- story
function buildStory() {
  const T = timeline();
  fill($('#story'), T.map((s, i) => el('li', { class: `st-${s.status}`, 'data-i': i, onclick: () => go(i) },
    el('span', { class: 'n' }, i + 1),
    el('span', { class: 'h' }, `${s.hop === 'cloudfront' ? 'cf' : s.hop} · ${PART_LABEL[s.part] || s.part}`),
    el('span', { class: `t ${s.kind === 'snippet' ? 'snippet' : ''}` }, s.title),
    el('span', { class: 'd', html: tokens(esc(s.did || s.summary || '')) }))));
}

function updateStory() {
  document.querySelectorAll('#story li').forEach((li) => {
    const i = Number(li.dataset.i);
    li.classList.toggle('on', i === state.i);
    li.classList.toggle('later', i > state.i);
  });
  document.querySelector('#story li.on')?.scrollIntoView({ block: 'nearest' });
}

// ---------------------------------------------------------------- head
function vscode(src) {
  if (!src.path) return null;
  const href = `vscode://file${src.path}${src.line ? `:${src.line}` : ''}`;
  const name = src.path.split('/').pop();
  return el('a', { href, title: src.path }, `${src.label || name}${src.line ? `:${src.line}` : ''} ↗`);
}

function renderHead() {
  const head = $('#head');
  const s = current();
  if (!s) {
    fill(head, el('div', { class: 'empty', html:
      '<b>Pick a manifest path and press Run.</b><br>The chain runs on this machine (Stream Router under Viceroy, '
      + 'falco on the deployed VCL, cf-simulate on both CloudFront distributions) and every step is recorded. '
      + 'Then scrub with ← →.' }));
    return;
  }
  const crumb = el('div', { class: 'crumb' },
    el('span', { class: 'chip hop' }, hopLabel(s.hop)),
    el('span', { class: 'chip' }, PART_LABEL[s.part] || s.part),
    s.kind === 'snippet' ? el('span', { class: 'chip' }, 'snippet') : null,
    s.status !== 'ok' ? el('span', { class: `chip st-${s.status}` }, s.status) : null,
    state.edge !== state.trace.chosen && EDGES.includes(s.hop) ? el('span', { class: 'chip st-info' }, 'what-if branch') : null,
    state.first ? el('span', { class: 'chip v2' }, 'viewer 2') : null);
  const meta = el('div', { class: 'meta' },
    s.rule ? el('span', {}, `${s.rule.label}: `, el('code', {}, s.rule.detail || '—')) : null,
    ...(s.sources || []).map(vscode).filter(Boolean));
  fill(head, crumb, el('h1', {}, s.title),
    s.did ? el('div', { class: 'did', html: tokens(esc(s.did)) }) : null,
    s.summary ? el('div', { class: 'summary', html: tokens(esc(s.summary)) }) : null, meta);
}

// ---------------------------------------------------------------- environment
function kvRow(k, v, { changed = false, was, html = false } = {}) {
  const val = el('div', { class: changed ? 'ch' : '' });
  if (html) val.innerHTML = v; else val.textContent = v ?? '—';
  if (changed && was !== undefined) val.prepend(el('span', { class: 'was', html: html ? was : esc(was ?? '—') }));
  return [el('div', { class: `k ${changed ? 'ch' : ''}`, title: k }, k), val];
}

function headerBlock(title, headers, before, open) {
  if (!headers) return null;
  const names = Object.keys(headers).sort();
  const rows = names.flatMap((name) => kvRow(name, tokens(esc(headers[name])), {
    html: true,
    changed: !!before && before[name] !== headers[name],
    was: before && before[name] !== undefined ? tokens(esc(before[name])) : undefined,
  }));
  const removed = before ? Object.keys(before).filter((n) => !(n in headers)) : [];
  for (const name of removed) rows.push(...kvRow(name, '(removed)', { changed: true, was: before[name] }));
  const changedCount = names.filter((n) => before && before[n] !== headers[n]).length + removed.length;
  const det = el('details', { class: 'hdrs', open: open || changedCount ? '' : null },
    el('summary', {}, `${title} `, el('span', { class: 'n' }, `${names.length}${changedCount ? ` · ${changedCount} changed` : ''}`)),
    el('div', { class: 'kv' }, rows));
  return det;
}

// A response body, its lines marked against the body the previous step carried.
function bodyBlock(body, previous) {
  const old = new Set((previous || '').split('\n'));
  const lines = body.split('\n');
  const added = previous == null ? 0 : lines.filter((l) => l && !old.has(l)).length;
  const now = new Set(lines);
  const removed = previous == null ? [] : (previous || '').split('\n').filter((l) => l && !now.has(l));
  const pre = el('pre', { class: 'body' },
    ...lines.map((l) => el('span', { class: previous != null && l && !old.has(l) ? 'add' : '' }, l || ' ')),
    ...removed.map((l) => el('span', { class: 'del' }, l)));
  return el('details', { class: 'hdrs', open: added || removed.length ? '' : null },
    el('summary', {}, 'Body ', el('span', { class: 'n' },
      `${lines.length} lines${added || removed.length ? ` · +${added} −${removed.length}` : ''}`)), pre);
}

function renderEnv() {
  const pane = $('#env-pane');
  const s = current();
  if (!s) {
    fill(pane, el('h3', {}, 'Environment'), el('div', { class: 'note' }, 'Nothing recorded yet.'));
    return;
  }
  const env = s.env || {};
  const before = seenBefore(state.i);
  const changed = new Set(s.changes || []);
  const out = [];
  const identityFields = ['viewer_ip', 'peer_ip', 'forwarded_ip', 'proxy_token_present',
                          'client_ip', 'token_result', 'token_source', 'cc', 'asn'];
  if (identityFields.some((k) => k in env)) {
    out.push(el('h3', {}, 'Viewer identity'), el('div', { class: 'kv' },
      identityFields.filter((k) => k in env).flatMap((k) => kvRow(k, String(env[k] ?? 'not recorded')))));
  }

  if (env.status !== undefined && env.status !== null) {
    out.push(el('h3', {}, 'Status'),
      el('div', { class: `status-big ${env.status >= 400 ? 'bad' : 'ok'}` }, env.status));
  }
  if (env.url !== undefined) {
    out.push(el('h3', {}, s.hop === 'middle' ? 'Received' : 'Request',
      env.sid_at ? el('span', { class: 'n' }, `SID in ${env.sid_at}`) : null));
    const box = el('div', { class: `url ${changed.has('url') ? 'ch' : ''}`, html: urlHtml(env.url) });
    out.push(box);
    if (changed.has('url') && before.url) {
      out.push(el('div', { class: 'url', style: 'opacity:.55;margin-top:4px', title: 'before this step', html: urlHtml(before.url) }));
    }
    if (env.query?.length) {
      const prevQ = Object.fromEntries((before.query || []).map(([k, v]) => [k, v]));
      out.push(el('h3', {}, 'Query', el('span', { class: 'n' }, env.query.length)),
        el('div', { class: 'kv' }, env.query.flatMap(([k, v]) =>
          kvRow(k, tokens(esc(v)), { html: true, changed: before.url !== undefined && prevQ[k] !== v,
                                     was: prevQ[k] !== undefined ? tokens(esc(prevQ[k])) : undefined }))));
    }
  }
  if (env.decision !== undefined) {
    out.push(el('h3', {}, 'Decision'), el('div', { class: 'kv' },
      kvRow('decision', env.decision), kvRow('edge', env.chosen_host)));
  }
  if (env.cache_key !== undefined) {
    out.push(el('h3', {}, 'Cache key'));
    out.push(env.cache_key === null
      ? el('div', { class: 'note' }, 'unresolved: the cache policy is not in the snapshot')
      : el('div', { class: `url ${changed.has('cache_key') ? 'ch' : ''}`,
                    html: env.cache_key.map((p) => tokens(esc(p))).join('<span class="q"> + </span>') }));
  }
  if (env.forward_url !== undefined || env.origin_host || env.host) {
    out.push(el('h3', {}, 'Towards'), el('div', { class: 'kv' },
      kvRow('host', env.origin_host || env.host || '—'),
      env.forward_url !== undefined ? kvRow('url', env.forward_url ? urlHtml(env.forward_url) : 'unresolved', { html: !!env.forward_url }) : []));
  }
  if (env.store_reads?.length) {
    out.push(el('h3', {}, 'Store reads', el('span', { class: 'n' }, env.store_reads.length)),
      el('div', { class: 'reads' }, env.store_reads.map((r) =>
        el('div', { class: r.found ? 'found' : 'miss', html: tokens(esc(r.key)) }))));
  }
  if (env.sid_at && state.trace.sid?.claims) {
    out.push(el('h3', {}, 'SID claims'), el('div', { class: 'kv claims' },
      Object.entries(state.trace.sid.claims).flatMap(([k, v]) => kvRow(k, typeof v === 'object' ? JSON.stringify(v) : String(v)))));
  }
  if (env.body !== undefined && env.body !== null) out.push(bodyBlock(env.body, before.body));
  out.push(headerBlock('Request headers', env.headers, before.headers, false));
  out.push(headerBlock('Backend request headers', env.bereq_headers, before.bereq_headers, false));
  out.push(headerBlock('Response headers', env.resp_headers, before.resp_headers, false));
  if (env.error) out.push(el('div', { class: 'note err' }, env.error));
  fill(pane, ...out.filter(Boolean));
}

// ---------------------------------------------------------------- notes, pills, what-if
function renderNotes(error) {
  const notes = $('#notes');
  const all = [...new Set([...(state.meta?.notes || []), ...(state.trace?.notes || [])])];
  fill(notes,
    error ? el('div', { class: 'note err' }, error) : null,
    ...(state.matrix?.verdicts || []).map((v) => el('div', { class: `note ${v.verdict.startsWith('pass') ? '' : 'err'}` },
      `Matrix ${state.matrix.vector} on ${v.edge}: ${v.verdict} (${v.rule}, expected ${v.expected}, observed ${v.observed})`)),
    ...all.map((n) => el('div', { class: 'note' }, n)));
}

function renderPills() {
  const m = state.meta;
  const pills = $('#pills');
  if (!m) { fill(pills, el('span', { class: 'pill wait' }, 'connecting')); return; }
  const a = m.artifacts || {};
  fill(pills,
    m.failed ? el('span', { class: 'pill bad', title: m.failed }, 'engine failed')
      : el('span', { class: `pill ${m.ready ? 'ok' : 'wait'}` }, m.ready ? 'engines' : 'starting'),
    a.vcl ? el('span', { class: 'pill', title: `deployed VCL, fetched ${new Date(a.vcl.mtime * 1000).toLocaleString()}` }, `vcl ${age(a.vcl.mtime)}`) : null,
    a.cloudfront ? el('span', { class: 'pill', title: `CloudFront ${a.cloudfront.distribution} (${a.cloudfront.stage}), fetched ${new Date(a.cloudfront.mtime * 1000).toLocaleString()}` }, `cf ${age(a.cloudfront.mtime)}`) : null,
    a.middle ? el('span', { class: 'pill', title: `middle CloudFront ${a.middle.distribution}, fetched ${new Date(a.middle.mtime * 1000).toLocaleString()}` }, `middle ${age(a.middle.mtime)}`) : null);
}

function backToFirst() {
  if (!state.first) return;
  const first = state.first;
  state.first = null;
  show(first, state.edge);
}

function keyHtml(key, differs, other) {
  if (!key) return '<span class="q">—</span>';
  return key.map((p, i) => {
    const d = differs?.includes(i);
    return `<span class="${d ? 'kd' : ''}" title="${d ? `not in viewer ${other}'s key` : ''}">${tokens(esc(p))}</span>`;
  }).join('<span class="q"> + </span>');
}

function renderViewer2() {
  const box = $('#viewer2');
  const t = state.trace;
  if (!t) { fill(box); return; }
  const first = state.first || t;
  const controls = el('div', { class: 'v2-controls' },
    el('input', { id: 'q2', spellcheck: 'false', value: state.first ? state.q2 ?? '' : first.input.query || '',
                  placeholder: 'viewer 2 query (same as viewer 1)', 'aria-label': 'viewer 2 query',
                  title: 'the query viewer 2 asks for: another value shows whether the cache key tells them apart' }),
    el('input', { id: 'delay', type: 'number', min: '0', step: '0.5', value: state.delay ?? 1,
                  'aria-label': 'seconds after viewer 1', title: 'How many seconds after viewer 1 viewer 2 asks: past the TTL, a cache answers EXPIRED' }),
    el('span', { class: 'q' }, 's'),
    el('button', { type: 'button', id: 'replay-btn', onclick: replay, title: 'Send the request again as a second viewer and show which cache serves it, and why (r)' }, 'replay'));
  const out = [el('h3', {}, 'Second viewer'), controls];
  const r = t.replay?.edges?.[state.edge];
  if (state.first && r) {
    out.push(el('div', { class: 'v2-sum' }, `Viewer 2, ${t.replay.delay} s later: served by `,
      el('b', {}, r.served_by === 'origin' ? 'the origin (every cache missed)' : `the ${r.served_by} cache`), ' · ',
      el('button', { type: 'button', onclick: backToFirst, title: 'Show viewer 1\'s trace again' }, 'back to viewer 1')));
    for (const row of r.rows) {
      out.push(el('div', { class: `v2-row v-${row.verdict}${row.wrong ? ' wrong' : ''}` },
        el('div', { class: 'v2-head' }, el('span', { class: 'layer' }, hopLabel(row.layer)),
          el('span', { class: `verdict v-${row.verdict}` }, VERDICT[row.verdict] || row.verdict),
          row.ttl != null ? el('span', { class: 'q' }, `ttl ${row.ttl} s`) : null),
        el('div', { class: 'why' }, row.wrong ? `⚠ wrong content: ${row.why}` : row.why),
        row.differs ? el('div', { class: 'keys' },
          el('div', { html: `<span class="q">v1</span> ${keyHtml(row.first_key, row.first_differs, 2)}` }),
          el('div', { html: `<span class="q">v2</span> ${keyHtml(row.key, row.differs, 1)}` })) : null));
    }
  } else {
    const layers = t.cache?.[state.edge] || [];
    if (layers.length) {
      out.push(el('div', { class: 'v2-layers' }, layers.map((l) => el('div', {},
        el('span', { class: 'layer' }, hopLabel(l.layer)), ' ',
        el('span', { class: 'q' }, l.stored ? `stores ${l.ttl} s` : 'stores nothing'),
        el('div', { class: 'why' }, l.why)))));
    }
  }
  fill(box, ...out);
}

// ---------------------------------------------------------------- store overrides
function loadOverrides() {
  try {
    const o = JSON.parse(localStorage.getItem('tiktok-overrides') || 'null');
    if (o && typeof o === 'object') return { cloudfront: o.cloudfront || {}, fastly: o.fastly || {} };
  } catch { /* none */ }
  return { cloudfront: {}, fastly: {} };
}

function saveOverrides() {
  try { localStorage.setItem('tiktok-overrides', JSON.stringify(state.overrides)); } catch { /* per-viewer only */ }
  renderStoresBtn();
}

const overrideCount = () => Object.keys(state.overrides.cloudfront).length
  + Object.values(state.overrides.fastly).reduce((n, t) => n + Object.keys(t).length, 0);

function renderStoresBtn() {
  const n = overrideCount();
  $('#stores-btn').textContent = n ? `stores · ${n}` : 'stores';
  $('#stores-btn').classList.toggle('on', n > 0);
}

// The overrides of one store: cloudfront -> the KVS map, fastly -> one table's map.
function bucket(kind, table, create) {
  if (kind === 'cloudfront') return state.overrides.cloudfront;
  if (!state.overrides.fastly[table] && create) state.overrides.fastly[table] = {};
  return state.overrides.fastly[table] || {};
}

function setOverride(kind, table, key, value, original) {
  const b = bucket(kind, table, true);
  if (value === undefined || (value !== null && value === original)) delete b[key];
  else b[key] = value;
  if (kind === 'fastly' && !Object.keys(b).length) delete state.overrides.fastly[table];
  saveOverrides();
  renderStores();
}

function storeList(kind, table, entries) {
  const b = bucket(kind, table, false);
  const known = new Set(entries.map((e) => e.key));
  const rows = [...entries, ...Object.keys(b).filter((k) => !known.has(k)).map((k) => ({ key: k, value: null, added: true }))];
  const list = el('div', { class: 'store' });
  for (const e of rows) {
    const o = Object.prototype.hasOwnProperty.call(b, e.key) ? b[e.key] : undefined;
    const deleted = o === null;
    const input = el('input', { spellcheck: 'false', value: o ?? (e.secret ? '' : e.value ?? ''),
                                placeholder: e.secret ? 'withheld · type to replace' : '', disabled: deleted ? '' : null,
                                onchange: (ev) => setOverride(kind, table, e.key, ev.target.value, e.secret ? undefined : e.value) });
    list.append(el('div', { class: `entry${o !== undefined ? ' ovr' : ''}${deleted ? ' del' : ''}${e.added ? ' add' : ''}` },
      el('code', { class: 'k', title: e.key }, e.key), input,
      el('button', { type: 'button', class: 'x', title: deleted ? 'Restore the deployed entry' : (e.added ? 'Remove the entry you added' : 'Delete the entry for the next traces (the deployed store is not touched)'),
                     onclick: () => setOverride(kind, table, e.key, deleted || e.added ? undefined : null, e.value) },
        deleted ? '↺' : '✕')));
  }
  const k = el('input', { placeholder: 'new key', spellcheck: 'false' });
  const v = el('input', { placeholder: 'value', spellcheck: 'false' });
  list.append(el('div', { class: 'entry new' }, k, v,
    el('button', { type: 'button', class: 'x', title: 'Add this key and value to the store for the next traces',
                   onclick: () => { if (k.value.trim()) setOverride(kind, table, k.value.trim(), v.value, undefined); } }, '+')));
  return list;
}

async function openStores() {
  $('#stores').hidden = false;
  if (!state.stores) {
    fill($('#stores-body'), el('div', { class: 'note' }, 'loading…'));
    try {
      const res = await fetch('/api/stores');
      const body = await res.json();
      if (!res.ok) throw new Error(body.error || res.statusText);
      state.stores = body;
    } catch (err) {
      fill($('#stores-body'), el('div', { class: 'note err' }, String(err.message || err)));
      return;
    }
  }
  renderStores();
}

function renderStores() {
  const s = state.stores;
  $('#stores-count').textContent = overrideCount() ? `${overrideCount()} override(s)` : '';
  if (!s) return;
  const out = [el('h3', {}, s.cloudfront.label), storeList('cloudfront', null, s.cloudfront.entries),
               el('h3', {}, s.fastly.label)];
  for (const [name, entries] of Object.entries(s.fastly.tables)) {
    out.push(el('h4', {}, name), storeList('fastly', name, entries));
  }
  fill($('#stores-body'), ...out);
}

function renderWhatIf() {
  const box = $('#whatif');
  const t = state.trace;
  if (!t) { fill(box); return; }
  const other = ghostEdge();
  const chosenLabel = t.chosen ? hopLabel(t.chosen) : 'no edge';
  if (state.edge === t.chosen || !t.chosen) {
    fill(box, `Stream Router chose ${chosenLabel} · `,
      el('button', { type: 'button', onclick: switchEdge, title: `Show the trace as if Stream Router had sent the player to ${hopLabel(other)} (g)` }, `what if ${hopLabel(other)}?`));
  } else {
    fill(box, `Viewing ${hopLabel(state.edge)}, not chosen · `,
      el('button', { type: 'button', onclick: switchEdge, title: `Back to the edge Stream Router actually chose (g)` }, `back to ${hopLabel(t.chosen)}`));
  }
}

// ---------------------------------------------------------------- navigation
function go(i) {
  const T = timeline();
  if (!T.length) return;
  state.i = Math.max(0, Math.min(T.length - 1, i));
  updateGraph();
  updateTrack();
  updateStory();
  renderHead();
  renderEnv();
  saveHash();
}

function hopJump(dir) {
  const T = timeline();
  let i = state.i;
  const hop = T[i]?.hop;
  if (dir > 0) { while (i < T.length - 1 && T[i].hop === hop) i++; }
  else {
    while (i > 0 && T[i].hop === hop) i--;
    const prevHop = T[i].hop;
    while (i > 0 && T[i - 1].hop === prevHop) i--;
  }
  go(i);
}

function switchEdge() {
  if (!state.trace) return;
  const s = current();
  state.edge = ghostEdge();
  const T = timeline();
  const same = T.findIndex((x) => x.hop === s?.hop && x.part === s?.part);
  const firstEdge = T.findIndex((x) => EDGES.includes(x.hop));
  buildTrack();
  buildStory();
  renderWhatIf();
  renderViewer2();
  go(same >= 0 && !EDGES.includes(s.hop) ? same : firstEdge >= 0 ? firstEdge : 0);
}

function togglePlay(force) {
  const on = force ?? !state.playing;
  clearInterval(state.playing);
  state.playing = null;
  $('#play').textContent = on ? '❚❚' : '▶';
  $('#play').title = on ? 'Pause (space)' : 'Play the steps one after the other (space)';
  if (!on) return;
  if (state.i >= timeline().length - 1) go(0);
  state.playing = setInterval(() => {
    if (state.i >= timeline().length - 1) togglePlay(false);
    else go(state.i + 1);
  }, 650);
}

// ---------------------------------------------------------------- run
async function run() {
  if (document.body.classList.contains('busy') || !state.meta?.ready) return;
  const path = $('#path').value.trim();
  if (!path) { $('#path').focus(); return; }
  togglePlay(false);
  $('#run').disabled = true;
  document.body.classList.add('busy');
  selectionControls();
  renderNotes();
  try {
    const res = await fetch('/api/trace', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ path, query: $('#query').value.trim(), origin: state.origin,
                             route: $('#through-proxy').checked ? 'proxylegacy' : 'direct',
                             viewer_ip: $('#through-proxy').checked ? ($('#viewer-ip').value.trim() || '127.0.0.1') : '127.0.0.1',
                             overrides: state.overrides, profile_id: state.meta?.profile_id }),
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.error || res.statusText);
    state.first = null;
    show(body, body.chosen || 'fastly');
  } catch (err) {
    renderNotes(String(err.message || err));
  } finally {
    $('#run').disabled = false;
    document.body.classList.remove('busy');
    selectionControls();
  }
}

// Show a trace, staying on the same step when it still exists: tweak a parameter, compare.
function show(trace, edge) {
  const keep = state.trace ? current() : null;
  state.trace = trace;
  $('#through-proxy').checked = trace.input.route === 'proxylegacy';
  if ($('#through-proxy').checked) $('#viewer-ip').value = trace.input.client_ip || '127.0.0.1';
  state.edge = edge;
  buildGraph();
  buildTrack();
  buildStory();
  renderWhatIf();
  renderViewer2();
  renderNotes();
  const T = timeline();
  const again = keep ? T.findIndex((x) => x.hop === keep.hop && x.title === keep.title) : -1;
  state.packet = { ...(state.geometry.player?.parts?.request || state.packet) };
  go(again >= 0 ? again : 0);
}

// ---------------------------------------------------------------- second viewer
async function replay() {
  if (document.body.classList.contains('busy') || !state.meta?.ready) return;
  const path = $('#path').value.trim();
  if (!path || !state.trace) return;
  const first = state.first || state.trace;
  const query2 = $('#q2')?.value.trim() ?? first.input.query;
  const delay = Number($('#delay')?.value || 1);
  $('#replay-btn') && ($('#replay-btn').disabled = true);
  document.body.classList.add('busy');
  selectionControls();
  renderNotes();
  try {
    const res = await fetch('/api/replay', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ path, query: first.input.query, query2, delay, origin: state.origin,
                             viewer_ip: first.input.client_ip, route: first.input.route,
                             overrides: state.overrides, profile_id: state.meta?.profile_id }),
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.error || res.statusText);
    state.first = first;
    state.q2 = query2;
    state.delay = delay;
    show(body, state.edge);
  } catch (err) {
    renderNotes(String(err.message || err));
  } finally {
    if ($('#replay-btn')) $('#replay-btn').disabled = false;
    document.body.classList.remove('busy');
    selectionControls();
  }
}

// A Combination of the Matrix screen: the server selects its profile, sets its stores and faults, traces and judges it
async function openVector(vector) {
  document.body.classList.add('busy');
  selectionControls();
  renderNotes(`Matrix ${vector}: selecting its profile and tracing…`);
  try {
    const res = await fetch('/api/matrix/trace', {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ vector }) });
    const body = await res.json();
    if (!res.ok) throw new Error(body.error || res.statusText);
    await pollMeta();
    await loadProfiles();
    $('#path').value = body.trace.input.path || '';
    state.first = null;
    show(body.trace, body.verdicts[0]?.edge || body.trace.chosen || 'fastly');
    state.matrix = { vector, verdicts: body.verdicts };
    renderNotes(); saveHash();
  } catch (err) {
    renderNotes(String(err.message || err));
  } finally {
    document.body.classList.remove('busy');
    selectionControls();
  }
}

// ---------------------------------------------------------------- URL state
function saveHash() {
  const p = new URLSearchParams();
  if (state.meta?.profile_id) p.set('profile', state.meta.profile_id);
  const path = $('#path').value.trim();
  if (path) p.set('path', path);
  const q = $('#query').value.trim();
  if (q) p.set('q', q);
  if ($('#through-proxy').checked) p.set('route', 'proxylegacy');
  if ($('#through-proxy').checked && $('#viewer-ip').value.trim()) p.set('viewer_ip', $('#viewer-ip').value.trim());
  if (state.origin !== 'stub') p.set('origin', state.origin);
  if (state.trace) { p.set('edge', state.edge); p.set('step', state.i); }
  if (state.matrix) p.set('vector', state.matrix.vector);
  history.replaceState(null, '', `#${p.toString()}`);
}

function loadHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  if (p.get('path')) $('#path').value = p.get('path');
  if (p.get('q')) $('#query').value = p.get('q');
  $('#through-proxy').checked = p.get('route') === 'proxylegacy';
  $('#viewer-ip').value = p.get('viewer_ip') || '127.0.0.1';
  if (p.get('origin')) setOrigin(p.get('origin'));
  return p;
}

function setOrigin(v) {
  state.origin = v === 'real' ? 'real' : 'stub';
  document.querySelectorAll('#origin button').forEach((b) => b.classList.toggle('on', b.dataset.v === state.origin));
}

// ---------------------------------------------------------------- profile / preset selection
function selectionControls() {
  const busy = document.body.classList.contains('busy');
  $('#path').disabled = busy;
  $('#through-proxy').disabled = busy;
  $('#viewer-ip').disabled = busy;
  $('#url-toggle').disabled = busy;
  for (const button of document.querySelectorAll('#url-options button')) button.disabled = busy;
  $('#run').disabled = busy || !state.meta?.ready;
}

function renderPresets() {
  const options = [el('button', { type: 'button', onclick: () => {
    urlMenu(false); $('#path').focus(); $('#path').select();
  } }, 'Enter a URL / path manually')];
  for (const profile of state.profiles?.profiles || []) {
    options.push(el('h3', {}, profile.name));
    for (const preset of profile.presets || []) {
      options.push(el('button', { type: 'button', onclick: async () => {
        if (!await changeProfile(profile.id, true)) return;
        $('#path').value = preset.path;
        $('#query').value = preset.query || '';
        clearTrace(); syncPreset(); saveHash(); urlMenu(false);
        $('#path').focus();
      } }, preset.label + (profile.available ? '' : ' · setup needed'), el('small', {}, preset.path)));
    }
  }
  fill($('#url-options'), ...options);
  syncPreset();
}

function syncPreset() {
  const profile = state.profiles?.profiles.find(p => p.id === state.meta?.profile_id);
  $('#path').title = `Configuration: ${profile?.name || 'loading'}. Choose a preset or enter a URL / path.`;
  previewRoute();
}

function urlMenu(open) {
  $('#url-menu').hidden = !open;
  $('#url-toggle').setAttribute('aria-expanded', String(open));
  if (open) {
    const profile = state.profiles?.profiles.find(p => p.id === state.meta?.profile_id);
    $('#profile-status').textContent = `Manual URLs use ${profile?.name || 'the current configuration'}.`;
  }
}

function clearTrace() {
  togglePlay(false);
  state.trace = null;
  state.first = null;
  state.matrix = null;
  state.edge = null;
  state.i = 0;
  state.q2 = '';
  state.delay = 1;
  for (const id of ['track', 'story', 'viewer2', 'whatif']) fill($('#' + id));
  $('#counter').textContent = '–';
  $('#scrub').value = 0;
  $('#scrub').max = 0;
  if ($('#scenario-caption')) $('#scenario-caption').hidden = true;
  buildGraph(); updateGraph(); renderHead(); renderEnv(); renderNotes();
}

function resetProfileOverrides() {
  state.stores = null;
  state.overrides = { cloudfront: {}, fastly: {} };
  saveOverrides();
  try { localStorage.setItem('tiktok-overrides-profile', state.meta.profile_id); } catch { /* private mode */ }
  $('#stores').hidden = true;
  renderStoresBtn();
}

async function loadProfiles() {
  const response = await fetch('/api/profiles');
  if (!response.ok) throw new Error('Restart tiktok trace to enable profile selection.');
  state.profiles = await response.json();
  renderPresets();
  selectionControls();
}

async function changeProfile(id, preserveInput = false) {
  if (document.body.classList.contains('busy')) return false;
  const choice = state.profiles?.profiles.find(p => p.id === id);
  if (!choice?.available) {
    $('#profile-status').textContent = choice?.setup || 'Unknown profile';
    return false;
  }
  if (id === state.meta.profile_id) return true;
  document.body.classList.add('busy');
  selectionControls();
  togglePlay(false);
  $('#profile-status').textContent = `Loading ${choice.name}…`;
  try {
    const response = await fetch('/api/profile', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ profile_id: id }),
    });
    const meta = await response.json();
    if (!response.ok) throw new Error(meta.error || response.statusText);
    state.meta = meta;
    resetProfileOverrides();
    clearTrace();
    if (!preserveInput) {
      $('#path').value = meta.presets?.[0]?.path || '';
      $('#query').value = meta.presets?.[0]?.query || '';
      setOrigin('stub');
    }
    renderPresets(); renderPills(); saveHash();
    $('#profile-status').textContent = 'Profile loaded · trace and overrides reset';
    return true;
  } catch (err) {
    $('#profile-status').textContent = err.message;
    await pollMeta();
    // A failed startup may have restarted the previous profile: discard its cached replay too.
    clearTrace();
    return false;
  } finally {
    syncPreset();
    document.body.classList.remove('busy');
    selectionControls();
  }
}

// ---------------------------------------------------------------- boot
function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem('tiktok-theme', theme); } catch { /* private mode */ }
}

async function pollMeta() {
  try {
    const res = await fetch('/api/meta');
    state.meta = await res.json();
  } catch {
    state.meta = null;
  }
  renderPills();
  renderNotes();
  selectionControls();
  if (state.meta && !state.meta.ready && !state.meta.failed) setTimeout(pollMeta, 1000);
  return state.meta;
}

async function boot() {
  let theme = 'light';
  try { theme = localStorage.getItem('tiktok-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'); } catch { /* default */ }
  setTheme(theme);
  buildGraph();
  updateGraph();
  renderHead();
  renderEnv();
  renderPills();
  renderStoresBtn();

  $('#stores-btn').addEventListener('click', openStores);
  $('#stores-close').addEventListener('click', () => { $('#stores').hidden = true; });
  $('#stores').addEventListener('click', (ev) => { if (ev.target.id === 'stores') $('#stores').hidden = true; });
  $('#stores-reset').addEventListener('click', () => { state.overrides = { cloudfront: {}, fastly: {} }; saveOverrides(); renderStores(); });
  $('#stores-apply').addEventListener('click', () => { $('#stores').hidden = true; run(); });
  $('#run-form').addEventListener('submit', (ev) => { ev.preventDefault(); run(); });
  $('#url-toggle').addEventListener('click', () => urlMenu($('#url-menu').hidden));
  $('#path').addEventListener('keydown', ev => {
    if (ev.key === 'ArrowDown') {
      ev.preventDefault(); urlMenu(true); $('#url-options button')?.focus();
    }
  });
  $('#url-menu').addEventListener('keydown', ev => {
    if (!['ArrowDown', 'ArrowUp', 'Escape'].includes(ev.key)) return;
    ev.preventDefault(); ev.stopPropagation();
    if (ev.key === 'Escape') { urlMenu(false); $('#path').focus(); return; }
    const buttons = [...document.querySelectorAll('#url-options button:not(:disabled)')];
    const i = buttons.indexOf(document.activeElement);
    buttons[(i + (ev.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length]?.focus();
  });
  document.addEventListener('click', ev => { if (!$('#url-picker').contains(ev.target)) urlMenu(false); });
  for (const id of ['path', 'query']) $('#' + id).addEventListener('input', syncPreset);
  $('#path').addEventListener('input', () => { if (state.trace) clearTrace(); else previewRoute(); });
  $('#through-proxy').addEventListener('change', () => {
    if (state.trace) clearTrace();
    previewRoute(); saveHash();
  });
  $('#viewer-ip').addEventListener('input', () => {
    if (state.trace) clearTrace();
    saveHash();
  });
  document.querySelectorAll('#origin button').forEach((b) => b.addEventListener('click', () => { setOrigin(b.dataset.v); saveHash(); }));
  $('#theme').addEventListener('click', () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'));
  $('#help-btn').addEventListener('click', () => { $('#help').hidden = false; });
  $('#help').addEventListener('click', () => { $('#help').hidden = true; });
  $('#prev').addEventListener('click', () => go(state.i - 1));
  $('#next').addEventListener('click', () => go(state.i + 1));
  $('#play').addEventListener('click', () => togglePlay());
  $('#scrub').addEventListener('input', (ev) => go(Number(ev.target.value)));

  document.addEventListener('keydown', (ev) => {
    const typing = ev.target.matches('input, select, textarea');
    if ((ev.metaKey || ev.ctrlKey) && ev.key === 'Enter') { ev.preventDefault(); run(); return; }
    if (ev.key === 'Escape') { urlMenu(false); $('#help').hidden = true; $('#stores').hidden = true; if (typing) ev.target.blur(); return; }
    if (typing) return;
    if (ev.key === 'ArrowRight') { ev.preventDefault(); ev.shiftKey ? hopJump(1) : go(state.i + 1); }
    else if (ev.key === 'ArrowLeft') { ev.preventDefault(); ev.shiftKey ? hopJump(-1) : go(state.i - 1); }
    else if (ev.key === 'Home') go(0);
    else if (ev.key === 'End') go(timeline().length - 1);
    else if (ev.key === ' ') { ev.preventDefault(); togglePlay(); }
    else if (ev.key === 'g') switchEdge();
    else if (ev.key === 'r') replay();
    else if (ev.key === 's') openStores();
    else if (ev.key === 't') $('#theme').click();
    else if (ev.key === '/') { ev.preventDefault(); $('#path').focus(); $('#path').select(); }
    else if (ev.key === '?') $('#help').hidden = !$('#help').hidden;
  });

  const params = loadHash();
  const meta = await pollMeta();
  try {
    await loadProfiles();
    if (params.get('profile') && params.get('profile') !== meta?.profile_id) {
      if (!await changeProfile(params.get('profile'), true)) return;
    }
    if (localStorage.getItem('tiktok-overrides-profile') !== state.meta.profile_id) resetProfileOverrides();
  } catch (err) { $('#profile-status').textContent = err.message; }
  if (!$('#path').value && state.meta?.presets?.length) $('#path').value = state.meta.presets[0].path;
  renderPresets(); selectionControls();
  if (params.get('vector')) {
    const wait = async () => {
      if (!state.meta?.ready && !state.meta?.failed) { setTimeout(wait, 800); return; }
      await openVector(params.get('vector'));
      if (params.get('step')) go(Number(params.get('step')));
    };
    wait();
  } else if (params.get('path')) {
    const wait = async () => {
      if (!state.meta?.ready && !state.meta?.failed) { setTimeout(wait, 800); return; }
      await run();
      if (params.get('edge') && params.get('edge') !== state.edge && EDGES.includes(params.get('edge'))) switchEdge();
      if (params.get('step')) go(Number(params.get('step')));
    };
    wait();
  }
}

// Stable presentation API for scenario recordings. Execution stays on /api/trace and /api/replay.
// Only already-redacted traces are passed here by the scenario runner.
window.tracer = {
  ready: false,
  present(trace, view = {}, first = null) {
    const edge = view.edge || trace.chosen || 'cloudfront';
    if (!EDGES.includes(edge)) throw new Error(`Unknown edge: ${edge}`);
    const matches = trace.timelines[edge].map((step, i) => ({ step, i })).filter(({ step }) =>
      (!view.hop || step.hop === view.hop) && (!view.part || step.part === view.part) &&
      (!view.title || step.title === view.title));
    const i = matches[view.occurrence || 0]?.i;
    if (i === undefined) throw new Error('Requested scenario step does not exist');
    togglePlay(false);
    state.first = trace.replay ? first : null;
    state.q2 = trace.input.query || '';
    state.delay = trace.replay?.delay ?? 1;
    // The supplied trace already carries sanitized notes. Do not mix raw live-server metadata
    // back into an exported recording (or duplicate the same notes with different paths).
    state.meta = { ...state.meta, notes: [] };
    $('#path').value = trace.input.source_url || trace.input.path;
    $('#query').value = trace.input.query || '';
    setOrigin(trace.input.origin || 'stub');
    show(trace, edge);
    go(i);
    let caption = $('#scenario-caption');
    if (!caption) {
      caption = el('div', { id: 'scenario-caption', role: 'status' });
      document.querySelector('main').before(caption);
    }
    caption.textContent = view.caption || '';
    caption.hidden = !view.caption;
    // show_body: the frame is about the body, open it and fold the headers above it
    if (view.show_body) {
      for (const d of document.querySelectorAll('#env-pane details.hdrs')) {
        d.open = d.querySelector('summary').textContent.startsWith('Body');
      }
    }
    return { edge, index: i, hop: current().hop, part: current().part };
  },
};
boot().then(() => { window.tracer.ready = true; });
