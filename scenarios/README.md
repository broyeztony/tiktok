# Script the Tracer and record a review

YAML drives the same local engines and debugger as `tiktok trace`. Assertion failures
return a nonzero exit code and **do not publish a GIF**. Runs use separate ports,
processes and working directories; your interactive Tracer stays running.

## Install once

From the repository root, after preparing the normal Tracer fixtures/runtime:

```bash
make e2e-setup
```

This creates an ignored `.local/scenario-venv` in the tiktok checkout and installs
the pinned dependencies plus Chromium. `tiktok scenario` automatically uses that Python:
**do not activate the venv**. Rerun the Make target after dependency updates or a partial
installation. Normal runs never install/download packages; missing dependencies print the
exact Make command. `make install` still only installs the lightweight `tiktok` command.

Behind a corporate proxy, point `NODE_EXTRA_CA_CERTS` at your approved CA bundle for
the Chromium download. Do not disable certificate verification.

## Record the geo fix

This executes [GEO_WALKTHROUGH.md](../ui/GEO_WALKTHROUGH.md) using its existing M6 live
fixtures, keys, WASM and both CloudFront snapshots. It does not use the selected RTL DE
profile or fetch credentials.

```bash
cd ~/Documents/tiktok
python scenarios/prepare_geo.py --cdn-video ~/Documents/cdn-video
tiktok scenario run scenarios/geo-before-sid.yaml --gif geo-before-sid.gif
```

Preparation extracts cdn-video #310 base `87950595` and candidate `80ed2a14`, plus the
VCL assembly helper from stream-router #99 `da0bf244`. These commits must exist locally.
It writes `.local/geo-review/revisions.json` and refuses to overwrite an existing directory.
For a fresh preparation, use `--output DIR`, then runner `--var assets=/absolute/DIR`.

The five-frame, 23-second GIF shows:

1. Germany-only whitelist + French viewer + valid SID → base CloudFront incorrectly returns 200.
2. The viewer reaches the middle distribution.
3. Fixed CloudFront returns 403 without reading `token_config` or reaching the middle.
4. Fixed Fastly returns 403 in `recv-geoblock`, without executing `jwt-recv`.
5. Allow France → CloudFront returns 200. Falco still denies its `unknown` country.

This proves local gate ordering, **not production GeoIP/header delivery**. GIF and
`report.json` go beneath `.local/scenarios/`; review and upload the GIF to the PR description.
The report records assertions and input fingerprints. Session logs, generated VCL and
profiles are private diagnostics: never upload the whole folder. Exports redact tokens,
claims, bodies, source code and non-allowlisted headers; application-specific personal
data can still require manual review.

## See a VoD discrepancy (cdn-video row 14)

[vod-geo-parity.yaml](vod-geo-parity.yaml) sends the same Germany-only geo rule and French viewer
to M6 live, then to RTL DE VoD. Live: 403 in the edge function, the middle is never reached. VoD:
the `/rtlde/*` behavior runs no viewer-request function, so the rule is never read; the request
reaches the USP origin, with no SID from Stream Router. Needs both catalog profiles prepared and
cdn-video's edge function built next to this repository (`--var cdn_video=DIR` otherwise):

```bash
tiktok scenario run scenarios/vod-geo-parity.yaml --gif vod-geo-parity.gif
```

[vod-sid-deployed.yaml](vod-sid-deployed.yaml) switches token security on in the VoD Stream Router
with `start.sr_overrides` (live's `tokensConfig` and `token-sec` SID), so it issues a SID exactly as on
live, and follows it through the deployed rtlde staging VoD edges: CloudFront matches `*/rtlde/*` and
its edge function moves the SID to `?token=`, Fastly `jwt-recv` does the same, both reach the origin
without it (200):

```bash
tiktok scenario run scenarios/vod-sid-deployed.yaml --gif vod-sid-deployed.gif
```

The edge simulator sends only the middle's origin to the middle simulator; any other edge origin
goes to the stub, which answers a `<tenant>-nothing-<env>` bucket with S3's 404 `NoSuchKey`.

[vod-sid-candidate.yaml](vod-sid-candidate.yaml) runs the same SID through the VoD edges a cdn-video
checkout would deploy. `start.vcl` and `start.edge_overlay` take what `--vod-candidate` builds, and
`start.secret_store` makes Stream Router sign with the key that VCL validates: use it to check a
cdn-video change before it is deployed.

```bash
tiktok run vod --vod-candidate ~/Documents/cdn-video     # builds .local/vod-candidate
tiktok scenario run scenarios/vod-sid-candidate.yaml --gif vod-sid-candidate.gif
```

## Yospace segments on the protected edges (stream-router #123, cdn-video #337)

[yospace-scope2.yaml](yospace-scope2.yaml) plays a Yospace session on the videoland prod protected edges with
the SID check on (phase 5 of the canary): the `/csm/` manifest through Stream Router, then one of its segments,
`/⟨SID⟩/out/v1/…/videoland-rtl7/cmaf_cenc00_scte/…` (`request.segment`: the edges get that path under the SID
Stream Router issued). BEFORE (Stream Router `main`, the edges as deployed): the segment is outside the SID's
scope (`/csm/extlive/`), 403 on both edges. AFTER (#123 signs `scope2`, the `yo.up` folder; #337 accepts it):
200 on both edges; a `videoland-rtl4` segment, or a `yo.up` of another channel, still gets 403.

```bash
# builds both Stream Routers, the no-check variant and the candidate edges into .local/yospace-scope2
python scenarios/prepare_yospace_scope2.py
tiktok scenario run scenarios/yospace-scope2.yaml --gif yospace-scope2.gif
tiktok scenario run scenarios/yospace-scope2-attack.yaml --gif yospace-scope2-attack.gif
```

[yospace-scope2-attack.yaml](yospace-scope2-attack.yaml) shows why #123 checks `sameChannel`. The srtoken
`r_hash` covers the path only, so a `videoland-rtl7` token with a `yo.up` of `videoland-rtl4` passes. With the
check: no `scope2`, the rtl4 segment gets 403. Without it (`nocheck.wasm`, `yo.up` as is): `scope2` is the rtl4
folder, 200 on both edges.

`--sr-after`, `--cdn-video-ref` pick other revisions (default: the PR branches); `revisions.json` records them.
Fastly answers 502 after `csm-fetch` on the `/csm/` manifest itself (falco): the scenario judges that request on
`jwt-recv`.

## The srtoken is not bound to the viewer IP (stream-router #127)
[srtoken-ip-binding.yaml](srtoken-ip-binding.yaml) plays m6web staging live with tokensConfig `strict` and a srtoken
minted for another address (`request.token_ip`; the viewer is 127.0.0.1): another /24, then the other address family.
BEFORE (main `a3a36ac`): 498, `token_result` `ip_mismatch`, then `ip_family_v6_to_v4`. AFTER (#127 `1238c50`): 302
and the manifest plays (200 on both edges), `token_result` `valid`.
```bash
# the two binaries: `fastly compute build` in each checkout, src/bin/main.wasm copied to
# .local/srtoken-ip-binding/before.wasm (main) and after.wasm (#127)
tiktok scenario run scenarios/srtoken-ip-binding.yaml --gif srtoken-ip-binding.gif
```
## Language v1

Required: `version: 1`, `name`, `steps`; optional: `variables`. Each step has one action.
Unknown actions/fields fail. No embedded shell or executable expressions.
Paths are relative to the YAML file; `${root}` means the tiktok repository, `${stream_router}` the
stream-router checkout (`$STREAM_ROUTER`, default `~/Documents/stream-router`), `${scenario}` its
containing directory. `--var NAME=VALUE` overrides a default. `${captured_name}` preserves
the captured type when it occupies the entire value.

| Action | Fields / effect |
|---|---|
| `start`, `restart` | `profile` (configured catalog ID) or `delivery_profile` (JSON file); optional `cf_function`, `vcl`, `wasm`, `sr_config`, `sr_overrides`, `secret_store`, `edge_snapshot`, `middle_snapshot`, `edge_overlay`, `middle_overlay`, `middle_origin` (`stub` default, or `real`: the simulated middle and its Lambda@Edge fetch the real origins). `sr_overrides` maps Stream Router config store keys (`cfg:vod`, `cfg:cdnHosts`, …) to mappings merged into them (null deletes); when it switches token security on for a profile without signing keys, keys are generated for the run, unless `secret_store` is set: those keys sign. Restart replaces configuration. Empty configuration uses legacy M6 fixtures. |
| `request` | `path`, optional `query` (string or mapping), `overrides` (`cloudfront: {key: value}` / `fastly: {table: {key: value}}`). Origins are always stubbed. |
| `replay` | Optional replacement `query`, simulated `delay` seconds, replacement `overrides`. Latest request in this session is viewer 1. |
| `assert` | `equals`, `contains`, `not_contains`: dot paths into the trace; `absent_hops` / `absent_steps`: edge → list of hop names / step titles. Missing fields fail. |
| `inspect` | Select `edge`, `hop`, `part`, optional exact `title` and zero-based `occurrence`. Ambiguity fails. `expect` checks selected-step dot paths; `contains` / `not_contains` check inclusions / exclusions; `capture` maps variable names to selected-step dot paths. `caption` and `duration` (0.1–30 seconds, default 3) control the GIF frame; `show_body: true` shows that frame's response body (tokens still masked, `report.json` still redacted). |

[cache-replay.yaml](cache-replay.yaml) captures `env.cache_key`, changes `reviewer=one`
to `reviewer=two`, and asserts the second key equals `${first_key}`:

```bash
tiktok scenario run scenarios/cache-replay.yaml --gif
```

## Reproduce stream-router #101 (proxylegacy)

From the repository root, with the usual M6 local fixtures already prepared:

```bash
git fetch origin refs/pull/101/head
python3 scenarios/prepare_proxy.py --candidate f2a51f1fc14b1a5793cb30c4e0a3ef1ce50e7421 --output .local/proxy-review-f2a51f1
tiktok scenario run scenarios/proxy-viewer-ip.yaml --gif proxy-viewer-ip.gif
```

The first two commands are one-time preparation; skip them when that artifact directory
already exists. This pins PR #101 to `f2a51f1` (verified October 16, 2026).
Preparation builds the merge-base and pinned candidate into a new ignored
`.local/proxy-review-f2a51f1` directory, records both commit IDs, and extracts the actual recv
snippets from their Terraform. It copies the existing local signing fixtures and adds a
dummy proxy secret. It never deploys, decrypts production secrets, or switches branches.
Use `--candidate REF --base REF --output DIR` to choose other revisions, then pass
`--var assets=/absolute/DIR` to the scenario runner. An existing output is never overwritten.

The recorded comparison uses the same viewer `192.0.2.10`, with a BFF token minted
for that viewer and a local proxy peer of `127.0.0.1`:

| Configuration | Expected Router result |
| --- | --- |
| Base proxy + base Router | 498; resolved IP is the proxy peer |
| PR proxy + base Router | 498; forwarding headers alone is insufficient |
| PR proxy + PR Router | 302; resolved IP is the viewer, despite forged incoming headers |
| Direct request with forged proxy token | 498; resolved IP stays the peer |
| PR proxy + PR Router, missing shared secret | 498; resolved IP falls back to the peer |

Assertions, not GIF captions, enforce these outcomes. The success criterion is Router
302 with the observed viewer IP, not the stub origin's 200. This covers the trust and
BFF IP-binding fix, not every PR claim (see simulator limits below).

`start.proxy_recv` selects a file containing **recv snippets**, not a whole VCL service.
The URL hostname selects the entry point from the delivery catalog. For example,
`http://proxylegacy-sr-m6web.live.staging.6cloud.fr/out/v1/...` uses the proxy;
`https://sr-m6web.live.staging.6cloud.fr/out/v1/...` goes directly to Compute.
Both paths stay visible in the graph; the unused path is dimmed, including before Run.
Bare paths default to direct. An explicit YAML `request.route` overrides URL inference.
`viewer_ip` supplies Falco's `client.ip`,
`token_ip` controls the minted BFF claim (defaults to the viewer), and `headers` is a mapping
for spoofing tests. Direct requests use the actual peer `127.0.0.1`; arbitrary direct peer
addresses are deliberately rejected. The proxy's Compute peer is also `127.0.0.1`.

For interactive use, select any tenant preset (or enter its URL/path), check
**Through proxylegacy**, then Run. Unchecked goes directly to Stream Router, regardless
of the URL hostname. Both use the local engines; the proxy request is HTTP.
Without an explicit `PROXY_RECV_FILE` or bundle `proxy_recv`, the tracer extracts the
recv logic from this checkout's `.cloud/terraform/35_legacy_vcl_proxy/main.tf`.
This is local source, not a deployed proxy snapshot. If that source requires a
`proxy_token`, it must exist in the active Stream Router secret store; the tracer
never invents one or replaces your WASM. Checking the proxy reveals a **Viewer IP**
field: `192.0.2.10` also binds the generated token to that IP when minting is enabled.
Direct requests always use loopback. Separate token IP and forged headers remain
YAML-only options. The checkbox and viewer IP are preserved in shared tracer links.
Use an isolated scenario for the pinned review above, independently of your selected tenant.

The proxy VCL runs in Falco. A loopback bridge captures Compute's real response because
Falco otherwise follows backend redirects; the tracer controls the subsequent CDN hop.
The resolved IP and authentication fields come from Compute's structured log, not a Python
reimplementation of the trust check. Missing observations stay missing and assertions fail.
Proxy secrets are not exported. Location/ASN use the existing geolocation fixture; changing
the viewer IP does not invent a GeoIP result. Concurrent request collapsing remains outside
this test: it needs a Fastly staging concurrency test.

Replay is the existing Tracer's **cold execution plus predicted cache reuse**, not a live
CDN cache or second browser. Use independent `request` steps to change viewer identity;
device/location selection beyond explicit headers is not implemented. Use `restart` to change code
or snapshots. Captured variables survive restart; request/cache context does not.

Omit `--gif` for assertions only (no browser needed). `--output DIR` selects a new private
output directory. Without `tiktok` installed, invoke `python3 cli.py scenario run ...`;
this also selects the managed runtime automatically.

Regression tests (same environment, from this directory's parent):

```bash
.local/scenario-venv/bin/python -m unittest discover -s . -p 'test_*.py'
.local/scenario-venv/bin/python -m unittest discover -s ui -p 'test_*.py'
node --test test_cf_engine.mjs
```
