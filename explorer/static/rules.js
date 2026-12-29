// The matrix Oracle, explained (/api/rules, computed by matrix/ruletable.py from the Oracle code).
'use strict';

const HOP = { 'stream-router': 'Stream Router', edge: 'Edge', middle: 'Middle' };
const yesno = (v) => (v === true ? 'yes' : v === false ? 'no' : String(v));

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else e.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) e.append(kid.nodeType ? kid : String(kid));
  return e;
}

// A formula with its Fact and predicate names linked to their definitions
function formula(text, names) {
  const out = el('code', { class: 'formula' });
  for (const part of text.split(/([A-Za-z_]\w*)/)) {
    if (names.facts.has(part)) out.append(el('a', { href: `#fact-${part}`, class: 'fact' }, part));
    else if (names.preds.has(part)) out.append(el('a', { href: `#pred-${part}`, class: 'pred' }, part));
    else out.append(part);
  }
  return out;
}

// One row of the exact condition: fact = v, fact ∈ {a, b}, joined by ∧
function conjunction(row) {
  const parts = Object.entries(row).map(([f, vs]) =>
    vs.length === 1 ? `${f} = ${yesno(vs[0])}` : `${f} ∈ {${vs.map(yesno).join(', ')}}`);
  return parts.length ? parts.join(' ∧ ') : 'true (any Value)';
}

// What one Axis Value gives: "srtoken_exp = past", "sr_mode = strict | optional (the base)", or every field valid
function factValues(facts) {
  const parts = Object.entries(facts).map(([f, vs]) => `${f} = ${vs.map(yesno).join(' | ')}${vs.length > 1 ? ' (the base)' : ''}`);
  return parts.length ? parts.join(', ') : 'every field as issued';
}

function outcome(rule) {
  const label = rule.outcome === 'pass' ? 'pass → next hop' : rule.outcome;
  return el('span', { class: 'verdict-tag' },
    el('span', { class: `outcome o-${rule.outcome.replace(/ /g, '-')}` }, label),
    rule.status.length ? el('span', { class: 'mono st' }, rule.status.join(' or ')) : null);
}

function ruleCard(rule, names) {
  const exact = rule.rows.length
    ? el('details', {}, el('summary', {}, `exact condition, value by value (${rule.rows.length} case${rule.rows.length > 1 ? 's' : ''}, any one)`),
      el('ul', { class: 'dnf' }, rule.rows.map((row, i) =>
        el('li', {}, i ? el('span', { class: 'or' }, '∨ ') : null, formula(conjunction(row), names)))))
    : el('p', { class: 'never' }, 'Never reached by the matrix: it needs ',
      formula(Object.entries(rule.never).map(([f, v]) => `${f} = ${v.map(yesno).join(' | ')}`).join(' ∧ '), names),
      ', and the engine never varies that fact.');
  return el('article', { class: 'rule', id: `rule-${rule.id}` },
    el('div', { class: 'rule-head' }, el('b', { class: 'mono' }, rule.id), outcome(rule)),
    el('p', { class: 'note' }, rule.note),
    el('div', { class: 'math' }, el('span', { class: 'quiet' }, 'holds when '), formula(rule.formula, names),
      el('span', { class: 'quiet' }, ' ⇒ '), outcome(rule)),
    exact);
}

function render(t) {
  const names = { facts: new Set(t.facts.map((f) => f.fact)), preds: new Set(t.predicates.map((p) => p.name)) };
  const axisOf = Object.fromEntries(t.axes.map((a) => [a.axis, a]));

  document.getElementById('rule-list').replaceChildren(...t.hops.map((hop, i) => el('div', { class: 'hop-block' },
    el('h3', {}, `${i + 1}. ${HOP[hop.hop]}`, el('span', { class: 'quiet' },
      hop.hop === 'stream-router' ? ' · first; skipped on a DNS failover'
        : ` · after ${hop.after.join(', ')}${hop.hop === 'edge' ? ', or first on a DNS failover' : ''}`)),
    t.rules.filter((r) => r.hop === hop.hop).map((r) => ruleCard(r, names)))));

  document.getElementById('pred-list').replaceChildren(el('table', { class: 'doc-table' },
    t.predicates.map((p) => el('tr', { id: `pred-${p.name}` }, el('td', { class: 'mono name' }, p.name),
      el('td', {}, '≝ ', formula(p.formula, names))))));
  document.getElementById('post-list').replaceChildren(el('table', { class: 'doc-table' },
    t.postconditions.map((p) => el('tr', {}, el('td', { class: 'mono name' }, p.id), el('td', {}, el('code', { class: 'formula' }, p.formula))))));

  document.getElementById('fact-table').replaceChildren(
    el('tr', {}, el('th', {}, 'fact'), el('th', {}, 'meaning'), el('th', {}, 'values'), el('th', {}, 'set by')),
    ...t.facts.map((f) => el('tr', { id: `fact-${f.fact}` },
      el('td', { class: 'mono name' }, f.fact), el('td', {}, f.doc),
      el('td', {}, f.values.map((v) => el('span', { class: 'chip' }, yesno(v)))),
      el('td', {}, f.axis ? el('a', { href: `#axis-${f.axis}` }, `A${axisOf[f.axis].index} ${f.axis}`)
        : f.base ? `the base: ${f.base}` : `fixed = ${yesno(f.fixed)} (matrix/engine.py FIXED_FACTS)`))));

  const blocks = [['base', 'Base'], ['aspect', 'Config aspects (what a What-If changes on the base)'],
    ['request', 'Request (what the player sends)'], ['output', 'Output']];
  document.getElementById('axis-list').replaceChildren(...blocks.map(([b, title]) => el('div', { class: 'axis-block' },
    el('h3', {}, title),
    t.axes.filter((a) => a.block === b).map((a) => el('article', { class: 'axis', id: `axis-${a.axis}` },
      el('div', { class: 'rule-head' }, el('span', { class: 'mono quiet' }, `A${a.index}`), el('b', { class: 'mono' }, a.axis),
        el('span', {}, a.title)),
      el('p', {}, a.definition),
      el('p', { class: 'reads' }, a.facts.length
        ? [`The Oracle reads it as the fact${a.facts.length > 1 ? 's' : ''} `,
          a.facts.map((f, i) => [i ? ', ' : '', el('a', { href: `#fact-${f}`, class: 'mono' }, f)]), '.']
        : ['The Oracle does not read it: ', a.indirect, '.']),
      el('table', { class: 'doc-table values' },
        el('tr', {}, el('th', {}, '#'), el('th', {}, 'value'), el('th', {}, 'meaning'), a.facts.length ? el('th', {}, '→ facts') : null),
        a.values.map((v) => el('tr', {}, el('td', { class: 'mono quiet' }, v.index), el('td', { class: 'mono name' }, v.value),
          el('td', {}, v.doc), a.facts.length ? el('td', { class: 'mono' }, factValues(v.facts)) : null))))))));
}

fetch('/api/rules').then((r) => r.json()).then((t) => {
  if (t.error) throw new Error(t.error);
  document.getElementById('loading').hidden = true;
  render(t);
  if (location.hash) document.querySelector(location.hash)?.scrollIntoView();
}).catch((err) => {
  const p = document.getElementById('err');
  p.textContent = `Cannot read /api/rules: ${err.message}`;
  p.hidden = false;
});
