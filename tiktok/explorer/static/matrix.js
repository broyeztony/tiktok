// Matrix screen: the runs of `tiktok matrix` (ui/matrix_api.py), their Verdicts per profile and the violations.
'use strict';

const $ = (sel) => document.querySelector(sel);
const VERDICTS = ['pass', 'pass (SR only)', 'n.a.', 'refused wrongly', 'served wrongly', 'wrong answer', 'harness error',
  'forbidden state', 'forbidden state (deployed)'];   // the last two: runs before 2026-11-25 only
const BAD = new Set(['forbidden state (deployed)', 'refused wrongly', 'served wrongly', 'wrong answer', 'harness error']);
const STATUS = { waits: 'waits for a fix', accepted: 'accepted', finding: 'finding', new: 'unexplained', 'n.a.': 'not traced' };
const state = { run: null, summary: null, legend: null, open: null, rule: '' };

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) node.setAttribute(k, v === true ? '' : v);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const verdictClass = (v) => (BAD.has(v) ? 'bad' : v.startsWith('forbidden') ? 'warn' : v.startsWith('pass') ? 'ok' : 'muted');
const verdictHelp = (v) => state.legend?.verdicts[v] || '';
const ruleOf = (id) => state.legend?.rules.find((r) => r.id === id);

function status(text, error) {
  $('#mx-status').textContent = text || '';
  $('#mx-status').className = `note ${error ? 'err' : ''}`;
}

async function api(route) {
  const res = await fetch(route);
  const body = await res.json();
  if (!res.ok) throw new Error(body.error || res.statusText);
  return body;
}

function renderLegend() {
  $('#mx-verdicts').replaceChildren(...VERDICTS.flatMap((v) => [
    el('dt', { class: verdictClass(v) }, v), el('dd', {}, verdictHelp(v))]));
}

function ruleBreakdown(profile, verdict) {
  const rules = state.summary.by_rule[profile]?.[verdict] || {};
  return Object.entries(rules).sort((a, b) => b[1] - a[1])
    .map(([id, n]) => `${n} × ${id}${ruleOf(id) ? ` (${ruleOf(id).formula})` : ''}`).join('\n');
}

function renderProfiles() {
  const profiles = state.summary.profiles;
  const used = VERDICTS.filter((v) => Object.values(profiles).some((counts) => counts[v]));
  const head = el('tr', {}, el('th', { scope: 'col' }, 'profile'),
    used.map((v) => el('th', { scope: 'col', class: 'num', title: verdictHelp(v) }, v)));
  const rows = Object.entries(profiles).map(([name, counts]) => el('tr', { class: $('#profile-filter').value === name ? 'mx-selected' : null },
    el('th', { scope: 'row' }, el('button', { type: 'button', class: 'mx-link', title: 'List the violations of this profile',
      onclick: () => filterBy(name, '') }, name)),
    used.map((v) => el('td', { class: `num ${counts[v] ? verdictClass(v) : 'muted'}` }, counts[v]
      ? el('button', { type: 'button', class: 'mx-cell', title: `${verdictHelp(v)}\n\n${ruleBreakdown(name, v)}`,
        onclick: () => filterBy(name, v.startsWith('pass') ? '' : v) }, String(counts[v]))
      : '·'))));
  $('#mx-profiles').replaceChildren(el('thead', {}, head), el('tbody', {}, rows));
  const filter = $('#profile-filter');
  const chosen = filter.value;
  filter.replaceChildren(el('option', { value: '' }, 'all'), ...Object.keys(profiles).map((p) => el('option', { value: p }, p)));
  filter.value = Object.keys(profiles).includes(chosen) ? chosen : '';
  const verdicts = $('#verdict-filter');
  const picked = verdicts.value;
  verdicts.replaceChildren(el('option', { value: '' }, 'every violation'),
    ...VERDICTS.filter((v) => !v.startsWith('pass') && used.includes(v)).map((v) => el('option', { value: v }, v)));
  verdicts.value = used.includes(picked) ? picked : '';
}

function filterBy(profile, verdict) {
  $('#profile-filter').value = profile;
  $('#verdict-filter').value = verdict;
  state.open = null;
  renderProfiles();
  renderClusters();
  $('#mx-violations').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function shownClusters() {
  const profile = $('#profile-filter').value;
  const verdict = $('#verdict-filter').value;
  return state.summary.clusters.map((c, index) => ({ ...c, index }))
    .filter((c) => (!profile || c.profile === profile) && (!state.rule || c.rule === state.rule)
      && (verdict ? c.verdict === verdict : c.verdict !== 'n.a.'));
}

function causeCell(cause) {
  return el('td', { class: 'mx-cause' }, el('span', { class: `mx-badge ${cause.status}` }, STATUS[cause.status] || cause.status),
    ' ', cause.text, cause.ref ? el('span', { class: 'n' }, ` — ${cause.ref}`) : null);
}

function renderClusters() {
  const shown = shownClusters();
  const profile = $('#profile-filter').value;
  const verdict = $('#verdict-filter').value;
  $('#mx-clusters-count').replaceChildren(`${profile || 'every profile'} · ${verdict || 'every violation (n.a. excluded)'}`
    + `${state.rule ? ` · rule ${state.rule}` : ''}: ${shown.length} clusters, ${shown.reduce((n, c) => n + c.count, 0)} rows `,
    state.rule ? el('button', { type: 'button', class: 'mx-link', onclick: () => pickRule('') }, 'every rule') : null);
  const head = el('tr', {}, ['rows', 'profile', 'edge', 'rule', 'Verdict', 'expected', 'observed', 'cause'].map((h) => el('th', { scope: 'col' }, h)));
  const rows = shown.slice(0, 300).flatMap((c) => {
    const line = el('tr', { class: `mx-row ${state.open === c.index ? 'mx-selected' : ''}`, tabindex: '0', 'aria-expanded': String(state.open === c.index),
      title: 'Show what the rows of this cluster have in common', onclick: () => toggle(c.index),
      onkeydown: (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggle(c.index); } } },
    el('td', { class: 'num' }, String(c.count)), el('td', {}, c.profile), el('td', {}, c.edge),
    el('td', { class: 'mono', title: ruleOf(c.rule)?.formula || '' }, c.rule),
    el('td', { class: verdictClass(c.verdict), title: verdictHelp(c.verdict) }, c.verdict), el('td', { class: 'mono' }, c.expected),
    el('td', { class: 'mono mx-observed' }, c.observed), causeCell(c.cause));
    return state.open === c.index ? [line, el('tr', { class: 'mx-detail' }, el('td', { colspan: '8', id: 'mx-detail' }, 'Loading…'))] : [line];
  });
  $('#mx-clusters').replaceChildren(el('thead', {}, head), el('tbody', {}, rows));
  if (state.open !== null && shown.some((c) => c.index === state.open)) loadDetail(state.open);
}

function toggle(index) {
  state.open = state.open === index ? null : index;
  renderClusters();
}

function tracerLink(vector, label) {
  return el('a', { href: `/?vector=${encodeURIComponent(vector)}`, title: `Replay this Combination in the Explorer: ${label}` }, 'Open in Explorer');
}

async function loadDetail(index) {
  try {
    const d = await api(`/api/matrix/cluster?name=${encodeURIComponent(state.run)}&index=${index}`);
    if (state.open !== index || !$('#mx-detail')) return;
    const constant = Object.entries(d.constant);
    $('#mx-detail').replaceChildren(el('div', { class: 'mx-detail-body' },
      el('p', {}, el('b', {}, `${d.rule}`), ` (${ruleOf(d.rule)?.hop || ''}): `, el('code', {}, d.rule_formula || '–'),
        el('br'), el('b', {}, d.verdict), ': ', verdictHelp(d.verdict)),
      el('p', {}, el('b', {}, 'Cause: '), d.cause.text, d.cause.ref ? ` (${d.cause.ref})` : ''),
      el('div', { class: 'mx-axes' },
        el('div', {}, el('h3', {}, 'Same in every row'), el('ul', {}, constant.map(([n, v]) => el('li', {}, el('span', { class: 'mono' }, n), ' = ', v)))),
        el('div', {}, el('h3', {}, 'Varies between rows'), Object.keys(d.varying).length
          ? el('ul', {}, Object.entries(d.varying).map(([n, vals]) => el('li', {}, el('span', { class: 'mono' }, n), ': ',
            Object.entries(vals).map(([v, k]) => `${v} (${k})`).join(', '))))
          : el('p', { class: 'n' }, 'nothing: one Combination'))),
      el('h3', {}, `Combinations (${d.shown} of ${d.count})`),
      el('ol', { class: 'mx-combos' }, d.combinations.map((c) => el('li', {}, el('span', {}, c.label), ' ',
        el('span', { class: 'mono n' }, c.vector), ' ', tracerLink(c.vector, c.label))))));
  } catch (err) {
    if ($('#mx-detail')) $('#mx-detail').textContent = String(err.message || err);
  }
}

async function loadRun(name) {
  status(`Loading ${name}…`);
  try {
    state.run = name;
    state.open = null;
    state.summary = await api(`/api/matrix/run?name=${encodeURIComponent(name)}`);
    status('');
    renderProfiles();
    renderRules();
    renderClusters();
    try { localStorage.setItem('tiktok-matrix-run', name); } catch { /* per-viewer convenience only */ }
  } catch (err) { status(String(err.message || err), true); }
}

const OUTCOME = { refused: ['refused', 'refused'], served: ['served', 'served'], 'accepted bypass': ['bypass', 'accepted bypass'],
  pass: ['pass', 'next hop'] };
const HOP_NAMES = { 'stream-router': 'Stream Router', edge: 'Edge (Fastly or CloudFront)', middle: 'Middle' };

function ruleCounts() {
  const profile = $('#profile-filter').value;
  const out = {};
  for (const [p, verdicts] of Object.entries(state.summary?.by_rule || {})) {
    if (profile && p !== profile) continue;
    for (const [verdict, rules] of Object.entries(verdicts)) {
      for (const [id, n] of Object.entries(rules)) {
        const c = out[id] || (out[id] = { rows: 0, bad: 0 });
        c.rows += n;
        if (!verdict.startsWith('pass') && verdict !== 'n.a.') c.bad += n;
      }
    }
  }
  return out;
}

function renderRules() {
  if (!state.legend) return;
  const counts = ruleCounts();
  const hops = [...new Set(state.legend.rules.map((r) => r.hop))];
  $('#mx-flow').replaceChildren(...hops.map((hop, i) => el('div', { class: 'mx-hop' },
    el('h3', {}, el('span', {}, `${i + 1}. ${HOP_NAMES[hop] || hop}`), i < hops.length - 1 ? el('span', { 'aria-hidden': 'true' }, '→') : null),
    state.legend.rules.filter((r) => r.hop === hop).map((r) => {
      const [kind, label] = OUTCOME[r.outcome] || ['pass', r.outcome];
      const when = r.formula;
      const then = r.note || '';
      const c = counts[r.id] || { rows: 0, bad: 0 };
      return el('button', { type: 'button', class: `mx-rule ${kind} ${state.rule === r.id ? 'mx-on' : ''}`,
        title: `${r.formula}\n\nClick: the violations ${r.id} decided`, onclick: () => pickRule(state.rule === r.id ? '' : r.id) },
      el('div', { class: 'head' }, el('b', {}, r.id), el('span', { class: `mx-out ${kind}` }, label),
        r.status.length ? el('span', { class: 'mono n' }, r.status.join(' or ')) : null,
        el('span', { class: 'count' }, c.rows ? `${c.rows} rows` : '·', c.bad ? el('span', { class: 'bad' }, ` · ${c.bad} violations`) : '')),
      el('div', { class: 'when' }, when), then ? el('div', { class: 'then' }, '→ ', then) : null);
    }))));
}

function pickRule(id) {
  state.rule = id;
  state.open = null;
  renderRules();
  renderClusters();
  if (id) $('#mx-violations').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

async function loadMaterial() {
  try {
    const d = await api('/api/matrix/material');
    const head = el('tr', {}, ['profile', 'env', 'manifests traced', 'no material (n.a.)'].map((h) => el('th', { scope: 'col' }, h)));
    const rows = d.profiles.map((p) => el('tr', {}, el('th', { scope: 'row' }, p.name, el('div', { class: 'mono n' }, p.id)),
      el('td', {}, p.env),
      el('td', {}, Object.keys(p.material).length ? el('dl', { class: 'mx-defs' }, Object.entries(p.material).flatMap(([kind, path]) =>
        [el('dt', {}, kind), el('dd', { class: 'mono mx-path' }, path)])) : el('span', { class: 'muted' }, 'none: not run')),
      // a live profile has no static or USP manifests to lack, a VoD one no live ones
      el('td', { class: 'n' }, d.kinds.filter((k) => !(k in p.material) && (k === 'segment' || k.includes(' live') === (p.type === 'live')))
        .join(', ') || '–')));
    $('#mx-material-table').replaceChildren(el('thead', {}, head), el('tbody', {}, rows));
  } catch (err) { $('#mx-material-table').replaceChildren(el('tbody', {}, el('tr', {}, el('td', {}, String(err.message || err))))); }
}

// --- jobs: a new run, a refresh of the deployed config ---
let polling = null;

function renderJob(job) {
  $('#mx-job').hidden = !job;
  if (!job) return;
  const took = Math.round(((job.ended || Date.now() / 1000) - job.started));
  const what = job.kind === 'run' ? 'Matrix run' : 'Refresh of the deployed config';
  $('#mx-job-title').replaceChildren(`${what}: ${job.state}`, el('span', { class: 'n' },
    ` · step ${job.step + 1}/${job.steps.length} (${job.steps[job.step]}) · ${took} s${job.exit ? ` · exit ${job.exit}` : ''}`));
  $('#mx-job-title').className = job.state === 'failed' ? 'bad' : '';
  $('#mx-job-log').textContent = (job.tail || []).join('\n');
  $('#job-run').disabled = $('#job-refresh').disabled = job.state === 'running';
}

async function pollJob(wasRunning) {
  try {
    const { job } = await api('/api/matrix/jobs');
    renderJob(job);
    const running = job?.state === 'running';
    clearTimeout(polling);
    if (running) polling = setTimeout(() => pollJob(true), 2000);
    else if (wasRunning && job?.kind === 'run') loadRuns(true);
    else if (wasRunning) loadMaterial();
  } catch (err) { status(String(err.message || err), true); }
}

async function startJob(body) {
  const res = await fetch('/api/matrix/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const out = await res.json();
  if (!res.ok) { status(out.error || res.statusText, true); return; }
  status('');
  renderJob(out.job);
  pollJob(true);
}

async function bootJobs() {
  const { profiles, bases } = await api('/api/matrix/material');
  const runnable = new Set(profiles.filter((p) => Object.keys(p.material).length).map((p) => p.id));
  $('#mx-run-profiles').replaceChildren(...bases.filter((b) => runnable.has(b))
    .map((b) => el('option', { value: b }, b)));
  $('#job-run').addEventListener('click', () => { $('#mx-run-form').hidden = !$('#mx-run-form').hidden; });
  $('#mx-run-cancel').addEventListener('click', () => { $('#mx-run-form').hidden = true; });
  $('#mx-run-form').addEventListener('submit', (ev) => {
    ev.preventDefault();
    $('#mx-run-form').hidden = true;
    startJob({ kind: 'run', aspects: $('#mx-run-aspects').value, bases: [...$('#mx-run-profiles').selectedOptions].map((o) => o.value) });
  });
  $('#job-refresh').addEventListener('click', () => startJob({ kind: 'refresh' }));
  pollJob(false);
}

const GAP = { missing: ['bad', 'missing in the target'], differs: ['warn', 'differs'], extra: ['muted', 'only in the target'] };

async function loadGap() {
  const reference = $('#gap-reference').value;
  const target = $('#gap-target').value;
  try { localStorage.setItem('tiktok-matrix-gap', JSON.stringify([reference, target])); } catch { /* convenience only */ }
  $('#gap-count').textContent = 'Comparing…';
  try {
    const d = await api(`/api/matrix/gap?reference=${encodeURIComponent(reference)}&target=${encodeURIComponent(target)}`);
    const counts = d.rows.reduce((n, r) => ({ ...n, [r.status]: (n[r.status] || 0) + 1 }), {});
    $('#gap-count').textContent = `${counts.missing || 0} missing, ${counts.differs || 0} different, ${counts.extra || 0} only in the target`;
    const head = el('tr', {}, ['component', 'item', 'status', 'reference', 'target'].map((h) => el('th', { scope: 'col' }, h)));
    const rows = d.rows.map((r) => el('tr', {}, el('td', {}, r.component), el('td', { class: 'mono' }, r.item),
      el('td', {}, el('span', { class: `mx-badge ${GAP[r.status][0] === 'bad' ? 'finding' : GAP[r.status][0] === 'warn' ? 'waits' : ''}` }, GAP[r.status][1])),
      el('td', { class: 'mono mx-observed' }, r.reference ?? '–'), el('td', { class: 'mono mx-observed' }, r.target ?? '–')));
    $('#mx-gap-table').replaceChildren(el('thead', {}, head), el('tbody', {}, rows.length ? rows
      : [el('tr', {}, el('td', { colspan: '5' }, 'Nothing differs: the target is configured like the reference.'))]));
  } catch (err) { $('#gap-count').textContent = String(err.message || err); }
}

async function bootGap() {
  const { profiles } = await api('/api/matrix/gap');
  const options = (env) => profiles.filter((p) => !env || p.env === env).map((p) => el('option', { value: p.id }, `${p.name} (${p.id})`));
  $('#gap-reference').replaceChildren(...options());
  $('#gap-target').replaceChildren(...options());
  let pair = ['m6web-staging-live', 'm6web-prod-live'];
  try { pair = JSON.parse(localStorage.getItem('tiktok-matrix-gap')) || pair; } catch { /* default pair */ }
  const ids = profiles.map((p) => p.id);
  $('#gap-reference').value = ids.includes(pair[0]) ? pair[0] : ids[0];
  $('#gap-target').value = ids.includes(pair[1]) ? pair[1] : (profiles.find((p) => p.env === 'prod')?.id || ids[0]);
  $('#gap-reference').addEventListener('change', loadGap);
  $('#gap-target').addEventListener('change', loadGap);
  loadGap();
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem('tiktok-theme', theme); } catch { /* default next time */ }
}

async function boot() {
  let theme = 'light';
  try { theme = localStorage.getItem('tiktok-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'); } catch { /* default */ }
  setTheme(theme);
  $('#theme').addEventListener('click', () => setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'));
  document.addEventListener('keydown', (ev) => { if (ev.key === 't' && !ev.target.matches('input, select, tr')) $('#theme').click(); });
  $('#profile-filter').addEventListener('change', () => { state.open = null; renderProfiles(); renderRules(); renderClusters(); });
  $('#verdict-filter').addEventListener('change', () => { state.open = null; renderClusters(); });
  $('#run-select').addEventListener('change', (ev) => loadRun(ev.target.value));
  try {
    state.legend = await api('/api/matrix/legend');
    renderLegend();
    renderRules();
    bootGap().catch((err) => { $('#gap-count').textContent = String(err.message || err); });
    loadMaterial();
    bootJobs().catch((err) => status(String(err.message || err), true));
    await loadRuns(false);
  } catch (err) { status(String(err.message || err), true); }
}

async function loadRuns(newest) {
  const { runs } = await api('/api/matrix/runs');
  if (!runs.length) { status('No run yet: start one with "new run"'); return; }
  $('#run-select').replaceChildren(...runs.map((r) => el('option', { value: r.name },
    `${r.name.slice(4, -4)}${r.finished ? ` · ${r.traces} traces` : ' · running or stopped'}`)));
  let last = null;
  try { last = localStorage.getItem('tiktok-matrix-run'); } catch { /* none */ }
  const name = !newest && runs.some((r) => r.name === last) ? last : runs[0].name;
  $('#run-select').value = name;
  loadRun(name);
}

boot();
