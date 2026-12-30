// The Canary screen: /api/canary (the controls, judged; the server samples when its newest sample is older than 55 s)
// and /api/canary/series (the traffic per minute, from Fastly and CloudWatch) every minute. The smoke test: on demand.
const $ = (s, root = document) => root.querySelector(s);
const esc = (v) => String(v ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const hhmm = (t) => new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
const fmt = (v) => (v == null ? '?' : v.toLocaleString('en').replace(/,/g, ' '));
const pct = (n, d) => (d ? 100 * n / d : null);
const label = (pair) => pair.replace('cloudfront', 'CF').replace('fastly', 'Fastly').replace('-legacy', ' legacy');
// The 4 combinations, in stack order (bottom to top). The colors are the user's theme in the order that keeps each
// adjacent pair apart, also for colorblind readers (dataviz validator: orange next to yellow fails).
const COMBOS = [
  { cdn: 'cloudfront', side: 'protected', name: 'CF protected', color: '--k-cfp' },
  { cdn: 'fastly', side: 'protected', name: 'Fastly protected', color: '--k-fp' },
  { cdn: 'cloudfront', side: 'normal', name: 'CF nominal', color: '--k-cfn' },
  { cdn: 'fastly', side: 'normal', name: 'Fastly nominal', color: '--k-fn' },
];
const TABLE_ORDER = [0, 2, 1, 3];                  // CF protected, CF nominal, Fastly protected, Fastly nominal
const ROWS = { main: '', legacy: '-legacy' };      // the pair name of a CDN: cdn + suffix
const MIN_BIN = 20;                                // a 4xx rate on fewer requests in a bin is noise: not drawn
let current = new URLSearchParams(location.search).get('name') || 'videoland-prod-live';      // canary_api.DEFAULT
let hours = 1;

async function getJSON(url, options) {
  const r = await fetch(url, options);
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || r.status);
  return data;
}

async function load() {
  try {
    const [screen, series] = await Promise.all([
      getJSON(`/api/canary?name=${encodeURIComponent(current)}`),
      getJSON(`/api/canary/series?name=${encodeURIComponent(current)}&hours=${hours}`)]);
    render(screen);
    charts(screen, series);
    $('#cn-status').textContent = '';
    $('#cn-status').classList.remove('err');
  } catch (err) {
    $('#cn-status').textContent = `cannot load the canary: ${err.message}`;
    $('#cn-status').classList.add('err');
  }
}

function render(data) {
  const s = data.latest, j = s.judgement, cfg = data.config, sr = s.sr || {};
  $('#canary-select').innerHTML = data.canaries.map((c) => `<option${c === data.canary ? ' selected' : ''}>${esc(c)}</option>`).join('');
  $('#cn-clock').textContent = `sample ${hhmm(s.at)}`;
  const stop = j.alerts.some((a) => a.level === 'stop');
  $('.cn-phase').classList.toggle('cn-stop', stop);
  $('#cn-phase').textContent = `Phase ${j.phase}`;
  $('#cn-phase-sub').textContent = `${j.share_configured ?? '?'} % configured on protected edges, pool ${sr.pool || 'default'} (legacy devices: ${j.share_configured_legacy ?? '?'} %)`;
  $('#cn-rollback').innerHTML = cfg.rollback ? `<span class="n">Too many 403: check off on the 4 protected edges, in about 1 min.</span>
    <code>${esc(cfg.rollback)}</code> <button type="button" class="cn-copy${stop ? ' cn-hot' : ''}" data-copy="${esc(cfg.rollback)}">copy</button>` : '';
  $('#cn-alerts').innerHTML = j.alerts.map((a) => `<li class="cn-${a.level}"><b>${a.level === 'stop' ? '⛔ STOP' : '⚠ warn'}</b> ${esc(a.text)}</li>`).join('')
    || '<li class="cn-ok"><b>✓ ok</b> no stop criterion met</li>';

  const state = (v) => (v === true ? 'on' : v === false ? 'off' : 'unk');
  const share = j.share_configured, legacy = j.share_configured_legacy;
  const meter = (v) => `<span class="cn-meter"><i style="width:${Math.min(v ?? 0, 100)}%"></i></span>`;
  const tokens = sr.tokens_mode && sr.tokens_mode !== 'disabled' ? ` · srtoken ${esc(sr.tokens_mode)}` : '';
  $('#cn-controls').innerHTML = `
    <div class="cn-tile cn-${state(j.signs)}" title="sidConfigs: ${esc((sr.sid_configs || []).join(', ') || 'none')}">
      <span class="cn-tile-k">SID</span><b class="cn-tile-v">${j.signs === null ? '?' : j.signs ? '✓' : '✗'}</b>
      <span class="n">${j.signs ? 'the SR signs' : 'no SID'}${tokens}</span></div>
    <div class="cn-tile" title="weights of the pool ${esc(sr.pool || 'default')}">
      <span class="cn-tile-k">Share</span><b class="cn-tile-v">${share ?? '?'} %</b>${meter(share)}
      <span class="n">legacy ${legacy ?? '?'} %</span>${meter(legacy)}</div>
    <div class="cn-tile" title="token_config.enabled of each protected edge">
      <span class="cn-tile-k">Check</span>
      <span class="cn-chips">${Object.keys(cfg.pairs).map((n) => `<span class="cn-chip cn-${state(j.checks[n])}">${label(n)}</span>`).join('')}</span></div>`;
  srTokens(j.sr_tokens, cfg, sr.tokens_mode);
}

// The viewers (IPs) of each device app the SR answered in the window, and the share whose srtoken it refused (in
// report mode: would refuse). Above sr_stop_pct with sr_min_ips viewers, the row is hot (the judgement stops or warns).
function srTokens(st, cfg, mode) {
  const el = $('#cn-sr-table');
  if (!st) { el.innerHTML = ''; $('#cn-sr-span').textContent = ''; return; }
  if (st.error) { el.innerHTML = `<tr><td class="note err">${esc(st.error)}</td></tr>`; $('#cn-sr-span').textContent = ''; return; }
  $('#cn-sr-span').textContent = `mode ${mode || '?'} · viewers = IPs answered 302 or 498, ${hhmm(st.from * 1e3)}-${hhmm(st.to * 1e3)} (New Relic)`;
  const verb = mode === 'report' ? 'would refuse' : 'refused';
  el.innerHTML = `<tr><th>device app (Origin)</th><th class="num">viewers</th><th class="num">srtoken ${verb}</th><th class="num">no srtoken</th><th>reasons (viewers)</th></tr>`
    + st.origins.map((o) => {
      const hot = o.ips >= cfg.sr_min_ips && o.refused_pct > cfg.sr_stop_pct;
      const reasons = Object.entries(o.reasons || {}).sort((a, b) => b[1] - a[1]).map(([r, n]) => `${esc(r)} ${fmt(n)}`).join(' · ');
      return `<tr${hot ? ' class="cn-hot"' : ''}><td>${esc(o.name)}</td><td class="num">${fmt(o.ips)}</td>
        <td class="num">${fmt(o.refused)} <span class="n">${o.refused_pct.toFixed(1)} %</span></td>
        <td class="num">${fmt(o.missing)} <span class="n">${o.missing_pct.toFixed(1)} %</span></td><td class="n">${reasons}</td></tr>`;
    }).join('');
}

// The weight and switch changes the samples saw, as marks on the charts. A sample exists only while a page or
// `tiktok canary --watch` runs: after a gap, the mark is at the first sample, not at the change.
function marks(points, key) {
  const check = (q) => (q.phase.match(/check (on|off)/) || [])[1];
  return points.filter((q, i) => i && (q[key] !== points[i - 1][key] || check(q) !== check(points[i - 1])))
    .map((q) => ({ t: Date.parse(q.at), text: `${q[key] ?? '?'} %${check(q) ? ` · ${check(q)}` : ''}`, title: q.phase }));
}

function charts(screen, ser) {
  const step = ser.step_min * 60e3, times = Array.from({ length: ser.count }, (_, i) => ser.start * 1e3 + i * step);
  $('#cn-keys').innerHTML = COMBOS.map((k) => `<span><i style="--c:var(${k.color})"></i>${k.name}</span>`).join('');
  Object.entries(ROWS).forEach(([row, suffix]) => {
    const root = $(`[data-row="${row}"]`);
    const combos = COMBOS.map((k) => ({ ...k, e: ((ser.edges[k.cdn + suffix] || {})[k.side]) || { error: 'no data' } }));
    const ms = marks(screen.points, row === 'main' ? 'share_configured' : 'share_configured_legacy').filter((m) => m.t >= times[0]);
    barChart($('[data-chart="share"]', root), times, step, combos, ms);
    lineChart($('[data-chart="rate"]', root), times, step, combos.map((k) => ({
      name: k.name, color: k.color,
      values: k.e.error ? [] : k.e.req.map((r, i) => (r >= MIN_BIN ? { v: pct(k.e.e4[i], r), note: `${fmt(k.e.e4[i])} of ${fmt(r)}` } : null)),
    })), ms);
    $('[data-span]', root).textContent = `last ${ser.hours} h`;
    $('[data-logs]', root).textContent = logsNote(ser.logs || {}, suffix);
    totals($('[data-table]', root), combos);
  });
}

// Where the protected numbers come from: the viewer requests of the access logs (no scanner), then the metric.
function logsNote(logs, suffix) {
  const parts = ['cloudfront', 'fastly'].map((cdn) => {
    const l = logs[cdn + suffix], name = cdn === 'cloudfront' ? 'CF' : 'Fastly';
    if (!l) return null;
    if (l.error) return `${name} protected: access logs cannot be read, scanner requests included`;
    return `${name} protected: viewer requests only until ${hhmm(l.until * 1e3)} (access logs, ${fmt(l.others)} scanner requests left out), then the metric`;
  }).filter(Boolean);
  return parts.length ? `· ${parts.join(' · ')}` : '';
}

function totals(el, combos) {
  const sum = (a) => a.reduce((x, y) => x + y, 0);
  el.innerHTML = '<tr><th></th><th class="num">total</th><th class="num">4xx</th><th class="num">2xx</th><th class="num">5xx</th></tr>'
    + TABLE_ORDER.map((i) => combos[i]).map((k) => {
      const name = `<td><i class="cn-sw" style="--c:var(${k.color})"></i>${k.name}</td>`;
      if (k.e.error) return `<tr>${name}<td colspan="4" class="note err">${esc(k.e.error)}</td></tr>`;
      const req = sum(k.e.req), e4 = sum(k.e.e4), rate = pct(e4, req);
      const approx = k.cdn === 'cloudfront' ? ' title="CloudFront has no 2xx metric: the requests with no 4xx or 5xx (2xx and 3xx)">≈ ' : '>';
      return `<tr>${name}<td class="num">${fmt(req)}</td><td class="num">${fmt(e4)} <span class="n">${rate == null ? '' : `${rate.toFixed(2)} %`}</span></td>
        <td class="num"${approx}${fmt(sum(k.e.ok))}</td><td class="num">${fmt(sum(k.e.e5))}</td></tr>`;
    }).join('');
}

// A round axis step: 1, 2, 2.5 or 5 × 10^k, for about 4 intervals.
function niceStep(range) {
  const raw = range / 4, mag = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((m) => m >= raw);
}

// Time ticks on round minutes / hours, about 5 of them.
function timeTicks(t0, t1) {
  const steps = [5, 10, 15, 30, 60, 120, 180, 360, 720, 1440].map((m) => m * 60e3);
  const s = steps.find((m) => (t1 - t0) / m <= 5) || steps[steps.length - 1];
  const out = [];
  for (let t = Math.ceil(t0 / s) * s; t <= t1; t += s) out.push(t);
  return out;
}

// The frame both charts share: axes, time ticks, the marks, and a hover layer that calls tip(i) for the bin under the cursor.
function frame(el, times, step, { v1, yStep, body, tip, empty, marks = [] }) {
  const W = Math.max(280, el.clientWidth), H = 200, L = 54, R = 10, T = 18, B = 24;
  if (empty) { el.innerHTML = `<p class="n cn-empty" style="height:${H}px">${empty}</p>`; return null; }
  const t0 = times[0], t1 = times[times.length - 1] + step, n = times.length;
  const x = (t) => L + (W - L - R) * (t - t0) / (t1 - t0), y = (v) => T + (H - T - B) * (1 - Math.min(v, v1) / v1);
  const yt = []; for (let v = 0; v <= v1 + 1e-9; v += yStep) yt.push(v);
  const g = { W, H, L, R, T, B, x, y, bw: (W - L - R) / n };
  el.innerHTML = `<svg width="100%" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(el.parentElement.querySelector('figcaption').textContent)}">
    ${yt.map((v) => `<line class="${v ? 'cn-grid' : 'cn-base'}" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/>
      <text class="cn-axis" x="${L - 8}" y="${y(v) + 4}" text-anchor="end">${+v.toFixed(3)} %</text>`).join('')}
    ${timeTicks(t0, t1).map((t) => `<line class="cn-tick" x1="${x(t)}" x2="${x(t)}" y1="${H - B}" y2="${H - B + 4}"/>
      <text class="cn-axis" x="${x(t)}" y="${H - 6}" text-anchor="middle">${hhmm(t)}</text>`).join('')}
    ${body(g)}
    ${marks.map((m) => `<g class="cn-mark"><title>${esc(m.title)}</title><line x1="${x(m.t)}" x2="${x(m.t)}" y1="${T - 4}" y2="${H - B}"/>
      <text x="${x(m.t) + (x(m.t) > W - 70 ? -3 : 3)}" y="${T - 6}" text-anchor="${x(m.t) > W - 70 ? 'end' : 'start'}">${esc(m.text)}</text></g>`).join('')}
    <line class="cn-cross" x1="0" x2="0" y1="${T}" y2="${H - B}" visibility="hidden"/>
    <rect class="cn-hit" x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent"/></svg>`;
  const svg = $('svg', el), cross = $('.cn-cross', svg), tipEl = $('#cn-tip'), hit = $('.cn-hit', svg);
  hit.addEventListener('mousemove', (ev) => {
    const box = svg.getBoundingClientRect(), px = (ev.clientX - box.left) * W / box.width;
    const i = Math.max(0, Math.min(n - 1, Math.floor((px - L) / g.bw)));
    const cx = x(times[i] + step / 2);
    cross.setAttribute('x1', cx); cross.setAttribute('x2', cx); cross.setAttribute('visibility', 'visible');
    tipEl.innerHTML = `<b>${hhmm(times[i])}–${hhmm(times[i] + step)}</b>${tip(i)}`;
    tipEl.hidden = false;
    tipEl.style.left = `${ev.pageX + 14}px`; tipEl.style.top = `${ev.pageY + 10}px`;
  });
  hit.addEventListener('mouseleave', () => { cross.setAttribute('visibility', 'hidden'); tipEl.hidden = true; });
  return g;
}

// 100 % stacked bars: the share of each combination in each bin. A 2px gap (the card color) between the segments.
function barChart(el, times, step, combos, ms) {
  const ok = combos.filter((k) => !k.e.error), missing = combos.filter((k) => k.e.error).map((k) => k.name);
  const total = times.map((_, i) => ok.reduce((a, k) => a + k.e.req[i], 0));
  frame(el, times, step, {
    v1: 100, yStep: 25, marks: ms,
    empty: !ok.length ? 'traffic cannot be read' : total.every((v) => !v) ? 'no request in this span' : '',
    body: ({ x, y, bw }) => times.map((t, i) => {
      if (!total[i]) return '';
      let base = 0;                                        // the first combination at the bottom
      const w = Math.max(bw - (bw > 4 ? 1.5 : 0), 0.5);
      return ok.map((k) => {
        const v = 100 * k.e.req[i] / total[i], y0 = y(base + v), h = y(base) - y0;
        base += v;
        return h > 0 ? `<rect x="${x(t).toFixed(1)}" y="${y0.toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(h - (h > 3 ? 2 : 0), 0.5).toFixed(1)}" fill="var(${k.color})"/>` : '';
      }).join('');
    }).join(''),
    tip: (i) => ok.map((k) => `<div><i style="--c:var(${k.color})"></i>${k.name} <b>${total[i] ? (100 * k.e.req[i] / total[i]).toFixed(1) : 0} %</b> <span class="n">${fmt(k.e.req[i])}</span></div>`).join(''),
  });
  // a share without an edge is wrong for all the others: say it under the chart
  if (ok.length && missing.length) el.insertAdjacentHTML('beforeend', `<p class="note err">without ${esc(missing.join(', '))}: cannot read</p>`);
}

// One line per combination, 2px; a gap where the bin has too few requests; a direct label at the last point.
function lineChart(el, times, step, series, ms) {
  const vals = series.flatMap((s) => s.values.filter(Boolean).map((p) => p.v));
  const yStep = niceStep(Math.max(...vals, 0.1)), v1 = yStep * Math.ceil(Math.max(...vals, 0.1) / yStep);
  frame(el, times, step, {
    v1, yStep, marks: ms,
    empty: vals.length ? '' : `no bin with ${MIN_BIN} requests or more`,
    body: ({ x, y }) => series.map((s) => {
      const mid = (i) => x(times[i] + step / 2).toFixed(1);
      const d = s.values.map((p, i) => (p ? `${i && s.values[i - 1] ? 'L' : 'M'}${mid(i)},${y(p.v).toFixed(1)}` : '')).join('');
      const last = s.values.length - 1 - [...s.values].reverse().findIndex(Boolean);
      return `<path d="${d}" fill="none" stroke="var(${s.color})" stroke-width="2" stroke-linejoin="round"/>`
        + (last < s.values.length ? `<circle cx="${mid(last)}" cy="${y(s.values[last].v)}" r="4" fill="var(${s.color})" stroke="var(--card)" stroke-width="2"/>` : '');
    }).join(''),
    tip: (i) => series.map((s) => `<div><i style="--c:var(${s.color})"></i>${s.name} <b>${s.values[i] ? `${s.values[i].v.toFixed(2)} %` : '–'}</b> <span class="n">${s.values[i] ? s.values[i].note : ''}</span></div>`).join(''),
  });
}

async function smoke(ev) {
  ev.preventDefault();
  const button = $('#cn-smoke button'), status = $('#cn-smoke-status'), token = $('#cn-srtoken').value.trim();
  button.disabled = true;
  status.textContent = 'running…';
  try {
    const r = await getJSON('/api/canary/smoke', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(token ? { name: current, srtoken: token } : { name: current }) });
    const bad = r.rows.filter((x) => x.ok === false).length;
    status.textContent = `${hhmm(r.at)}: ${bad ? `${bad} of ${r.rows.length} not as expected` : `all ${r.rows.length} as expected`}`;
    $('#cn-smoke-alerts').innerHTML = r.alerts.map((a) => `<li class="cn-${a.level}"><b>${a.level === 'stop' ? '⛔ STOP' : '⚠ warn'}</b> ${esc(a.text)}</li>`).join('');
    const copy = (cmd, text) => (cmd ? `<button type="button" class="cn-copy" data-copy="${esc(cmd)}" title="${esc(cmd)}">${text}</button>` : '');
    $('#cn-smoke-table').innerHTML = '<tr><th></th><th>request</th><th>expected</th><th>got</th><th>curl</th></tr>'
      + r.rows.map((x) => `<tr><td class="${x.ok === false ? 'cn-bad' : x.ok ? 'cn-on' : ''}">${x.ok === false ? '✗' : x.ok ? '✓' : '?'}</td>
        <td><code>${esc(x.request)}</code></td><td>${esc(x.expect)}</td><td>${esc(x.got)}</td>
        <td>${copy(x.curl, x.curl_edge ? 'SR → edge' : 'edge')} ${copy(x.curl_edge, 'edge, this SID')}</td></tr>`).join('');
  } catch (err) {
    status.textContent = `smoke test failed: ${err.message}`;
  } finally {
    button.disabled = false;
  }
}

// The Clipboard API refuses when the page has no focus: then a hidden textarea and execCommand('copy').
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* the fallback below */ }
  const area = Object.assign(document.createElement('textarea'), { value: text });
  area.style.cssText = 'position:fixed;opacity:0';
  document.body.append(area);
  area.select();
  try { return document.execCommand('copy'); } catch { return false; } finally { area.remove(); }
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  try { localStorage.setItem('tiktok-theme', theme); } catch { /* default next time */ }
}

document.addEventListener('DOMContentLoaded', () => {
  let theme = 'light';
  try { theme = localStorage.getItem('tiktok-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'); } catch { /* default */ }
  setTheme(theme);
  $('#theme').addEventListener('click', () => { setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'); });
  document.addEventListener('keydown', (ev) => { if (ev.key === 't' && !ev.target.matches('input, select')) $('#theme').click(); });
  document.addEventListener('click', async (ev) => {
    const b = ev.target.closest('[data-copy]');
    if (!b) return;
    const was = b.textContent;
    b.textContent = (await copyText(b.dataset.copy)) ? 'copied' : 'copy failed: select the text';
    setTimeout(() => { b.textContent = was; }, 1500);
  });
  document.querySelectorAll('.cn-seg button').forEach((b) => b.addEventListener('click', () => {
    hours = +b.dataset.hours;
    document.querySelectorAll('.cn-seg button').forEach((o) => o.setAttribute('aria-pressed', String(o === b)));
    load();
  }));
  $('#cn-smoke').addEventListener('submit', smoke);
  $('#canary-select').addEventListener('change', (ev) => { current = ev.target.value; load(); });
  load();
  setInterval(load, 60e3);
});
