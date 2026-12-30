import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../../tiktok/ui/static/app.js', import.meta.url), 'utf8');
const picker = source.slice(source.indexOf('function selectionControls()'), source.indexOf('function clearTrace()'));
function harness(accept = true) {
  const nodes = Object.fromEntries(['path', 'query', 'through-proxy', 'viewer-ip', 'url-toggle', 'url-menu', 'profile-status', 'url-options', 'run']
    .map(id => [id, { value: '', hidden: false, setAttribute() {}, focus() {}, select() {} }]));
  const profile = { id: 'rtl', name: 'RTL DE staging VoD', available: true,
    presets: [{ label: 'DASH manifest', path: '/rtlde/manifest.mpd', query: 'start=1' }] };
  const calls = [];
  const ctx = vm.createContext({
    state: { meta: { profile_id: 'm6', ready: true }, profiles: { profiles: [profile] } },
    $: selector => nodes[selector.slice(1)],
    document: { body: { classList: { contains: () => false } }, querySelectorAll: () => [] },
    el: (tag, attrs, ...children) => ({ tag, attrs, children }),
    fill: (node, ...children) => { node.children = children; },
    changeProfile: async (id, preserve) => { calls.push([id, preserve]); return accept; },
    clearTrace: () => calls.push('clear'), saveHash: () => calls.push('save'),
    previewRoute: () => {},
  });
  vm.runInContext(picker + '\nrenderPresets();', ctx);
  return { nodes, calls, ctx };
}
test('one editable picker, no profile/preset selects or second bar', () => {
  const html = fs.readFileSync(new URL('../../tiktok/ui/static/index.html', import.meta.url), 'utf8');
  assert.match(html, /id="url-picker"/);
  assert.doesNotMatch(html, /selection-bar|id="preset"|id="profile"/);
  assert.doesNotMatch(html.match(/<header[\s\S]*?<\/header>/)[0], /<select/);
  assert.doesNotMatch(html, /id="request-route"/);
  assert.match(html.match(/<header[\s\S]*?<\/header>/)[0], /id="through-proxy" type="checkbox"/);
  assert.match(html, /id="viewer-ip-control" hidden/);
  assert.doesNotMatch(html, /id="token-ip"|id="request-headers"/);
});

test('checkbox previews either path independently of URL and survives shared links', () => {
  const nodes = { 'through-proxy': { checked: false }, 'viewer-ip-control': {}, 'viewer-ip': { value: '192.0.2.10' }, path: { value: 'http://proxy.example/a' }, query: { value: '' } };
  const links = {};
  for (const id of ['node-proxylegacy', 'link-player-sr', 'link-player-proxylegacy', 'link-proxylegacy-sr']) {
    links[id] = {};
    nodes[id] = { classList: { toggle: (name, value) => { links[id][name] = value; } } };
  }
  const location = { hash: '' };
  const ctx = vm.createContext({ state: { origin: 'stub' }, URLSearchParams, location,
    history: { replaceState: (_, __, hash) => { location.hash = hash; } },
    $: selector => nodes[selector.slice(1)] });
  vm.runInContext(source.slice(source.indexOf('function previewRoute()'), source.indexOf('function partRows(')) +
    source.slice(source.indexOf('function saveHash()'), source.indexOf('function setOrigin(')), ctx);
  ctx.previewRoute();
  assert.equal(nodes['viewer-ip-control'].hidden, true);
  assert.equal(links['link-player-sr']['route-selected'], true);
  nodes['through-proxy'].checked = true;
  ctx.previewRoute(); ctx.saveHash();
  assert.equal(nodes['viewer-ip-control'].hidden, false);
  assert.equal(links['link-player-proxylegacy']['route-selected'], true);
  assert.equal(links['link-player-sr']['route-selected'], false);
  nodes['through-proxy'].checked = false;
  nodes['viewer-ip'].value = '';
  ctx.loadHash();
  assert.equal(nodes['through-proxy'].checked, true);
  assert.equal(nodes['viewer-ip'].value, '192.0.2.10');
});

test('URL route preview uses exact configured hosts', () => {
  const code = source.slice(source.indexOf('function urlRoute('), source.indexOf('function previewRoute('));
  const ctx = vm.createContext({ URL });
  vm.runInContext(code, ctx);
  const points = { 'sr.example': 'direct', 'proxy.example': 'proxylegacy' };
  assert.equal(ctx.urlRoute('http://proxy.example/a', points), 'proxylegacy');
  assert.equal(ctx.urlRoute('https://sr.example/a', points), 'direct');
  assert.equal(ctx.urlRoute('/a', points), 'direct');
  for (const url of ['http://proxy.example.evil/a', 'http://user@proxy.example/a', '//proxy.example/a']) {
    assert.equal(ctx.urlRoute(url, points), null);
  }
  const graph = source.slice(source.indexOf('function buildGraph()'), source.indexOf('function updateGraph()'));
  assert.doesNotMatch(graph, /viaProxy|style.display/);
});

test('Run submits the proxy viewer IP but always uses loopback for direct requests', async () => {
  const nodes = { path: { value: '/a' }, query: { value: '' }, run: {},
    'through-proxy': { checked: true }, 'viewer-ip': { value: '192.0.2.10' } };
  const requests = [];
  const ctx = vm.createContext({
    state: { meta: { ready: true }, origin: 'stub' },
    $: selector => nodes[selector.slice(1)],
    document: { body: { classList: { contains: () => false, add() {}, remove() {} } } },
    togglePlay() {}, selectionControls() {}, renderNotes() {}, show() {},
    fetch: async (_, options) => {
      requests.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({}) };
    },
  });
  vm.runInContext(source.slice(source.indexOf('async function run()'), source.indexOf('function show(')), ctx);
  await ctx.run();
  nodes['through-proxy'].checked = false;
  await ctx.run();
  assert.equal(requests[0].viewer_ip, '192.0.2.10');
  assert.equal(requests[0].route, 'proxylegacy');
  assert.equal(requests[1].viewer_ip, '127.0.0.1');
  assert.equal(requests[1].route, 'direct');
  assert.equal(requests[0].token_ip, undefined); // Backend defaults token IP to viewer IP.
});
test('preset loads its configuration before filling the request', async () => {
  const { nodes, calls } = harness();
  await nodes['url-options'].children[2].attrs.onclick();
  assert.deepEqual(calls, [['rtl', true], 'clear', 'save']);
  assert.equal(nodes.path.value, '/rtlde/manifest.mpd');
  assert.equal(nodes.query.value, 'start=1');
  assert.equal(nodes['url-menu'].hidden, true);
});
test('failed switch preserves the request', async () => {
  const { nodes } = harness(false);
  nodes.path.value = '/original';
  await nodes['url-options'].children[2].attrs.onclick();
  assert.equal(nodes.path.value, '/original');
  assert.equal(nodes['url-menu'].hidden, false);
});
test('manual entry preserves the typed URL and does not switch configurations', () => {
  const { nodes, calls } = harness();
  nodes.path.value = 'https://example.test/custom.mpd';
  nodes['url-options'].children[0].attrs.onclick();
  assert.equal(nodes.path.value, 'https://example.test/custom.mpd');
  assert.deepEqual(calls, []);
});
