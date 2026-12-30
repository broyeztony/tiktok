# tiktok matrix — plan

Design settled on 2026-11-04 (vocabulary: [GLOSSARY.md](../GLOSSARY.md); decision: [ADR 0001](adr/0001-scenario-matrix.md);
system map: cdn-video `.knowledge/pipeline-degrees-of-freedom.md`).

## Axes (indices are frozen, lists only grow)

Restarted on 2026-12-04 (no translation of older vectors). A vector has four blocks: base · config aspects ·
request · edge. The base is a deployment, the aspects are what a What-If changes on it (the Explorer's custom
profile is a base plus aspect values plus free overrides), the request is what the player sends.

"Deployed" runs the Stream Router commit Fastly runs: `tiktok autoconfig` reads the 30_compute `src_hash`
(checked against the active package's `files_hash`), the engine finds the local commit with that `src_hash`, and
`secrets.json` gets the `proxy_token` the deployed proxy sends. Unidentified: a profile limit, the Tracer's own build.

| # | Block | Axis | Values (index) |
|---|---|---|---|
| A0 | base | Base | the 20 deployments, tenant (m6web, rtlhu, rtlde, rtlb2b, rtlnl) × env (staging, prod) × type (live, vod): 0 m6web-staging-live · 1 m6web-staging-vod · 2 m6web-prod-live · … · 19 rtlnl-prod-vod (`tiktok/matrix/axes.py`). rtlb2b prod and rtlhu staging live have a Stream Router and no edge: not applicable |
| A1 | aspect | Stream Router revision | 0 deployed · 1 origin/main |
| A2 | aspect | Pools | 0 deployed · 1 protected (canary config, every pool on the protected twins: the 1 %) · 2 twins_unused (canary config, twins declared, pools unmoved: the 99 %) |
| A3 | aspect | SR token mode | 0 deployed · 1 strict · 2 optional · 3 disabled |
| A4 | aspect | Edge switch | 0 deployed · 1 on · 2 off · 3 absent |
| A5 | aspect | Geo | 0 deployed · 1 off · 2 viewer allowed · 3 viewer blocked (403) · 4 viewer blocked (redirect) |
| A6 | aspect | SID key rotation | 0 steady · 1 sr_first · 2 edges_first · 3 synced_waiting · 4 active · 5 none_eligible |
| A7 | request | Entry point | 0 `sr.` · 1 `legacy-sr.` · 2 `proxylegacy-sr.` · 3 DNS failover (Stream Router bypassed) |
| A8 | request | Manifest kind | 0 DASH static · 1 DASH from USP · 2 HLS static master · 3 HLS variant · 4 MSS · 5 segment · 6 DASH live · 7 HLS live master · 8 HLS live variant |
| A9 | request | Viewer IP family | 0 IPv4 · 1 IPv6 |
| A10 | request | srtoken (one fault) | 0 valid · 1 absent · 2 unknown_key · 3 tampered · 4 expired · 5 no_exp · 6 other_path · 7 no_r_hash · 8 other_subnet · 9 no_geo_ip |
| A11 | request | SID placement | 0 as issued · 1 `?jwt=` · 2 absent |
| A12 | request | SID fault (one fault) | 0 none · 1 unknown_key · 2 tampered · 3 expired · 4 sibling directory · 5 `%2e%2e` segment |
| A13 | output | Edge | 0 fastly · 1 cloudfront (one trace runs both edges: this Axis picks the Verdict) |

Restarted on 2026-12-08 (older vectors do not parse):
- `config_from` is removed: it put the staging security config on the nominal prod edges, a state that never ships
  (only the protected edges get the security config, 2026-12-07). The protected side is `pools=protected`.
- `path` is removed: `percent-encoded` was never traced, and the `dot_segment` SID fault already sends `%2e%2e`.
- The five srtoken Axes and the SID signature, exp and scope Axes become one fault Axis per token: one fault at a
  time. Two faults give the same refusal, and each check runs on its own (edge function: signature, then exp, then
  the bans), so their combinations add no case. `sid_placement=path` is removed: the SR issues the SID in the path,
  so it was `as_issued`. `tiktok/matrix/axes.py FAULTS` expands each Value into the token fields the Oracle reads.
- Last run before the change (2026-12-04): 326,272 traces, 40 % n.a., 88 distinct causes of failure.

Material (base × manifest kind) comes from a frozen catalogue (`find-test-manifests` /
`find-live-test-manifests`; prod manifests allowed: rtlhu, MSS live); a missing cell is *not applicable*.

The default run (`matrix.engine.plan()`): every configured base with material, deployed; plus pools=protected
and pools=twins_unused where its protected twin is configured; plus
sr_revision=main on staging bases. A base covers its whole infra: when the Stream Router of a base (its own
bundle) picks an edge that only its protected twin's bundle simulates, the Combination is traced again on that
bundle (after the base's other Combinations, one profile switch) and judged there; `pass (SR only)` stays only
for a host no configured bundle simulates, named in the observed column.

The progress notes below are older than the restart and cite the old Bases: Base 0 and 1 = a base deployed,
Base 5 and 7 = stream-router #101 and #116 (merged: sr_revision=main), Base 6 = config_from=staging,
Base 8 = pools=protected, Base 9 = pools=twins_unused. Their Axis numbers (A1 tenant … A21) are the old ones too.

## Cases (from the rule rows, `ruletable.cases()`)

Each rule row of the rules page gives one witness: the Axis Values inside the row with the fewest faults. Each
witness gets its neighbours: one read Axis moved, just outside the row. A case id names its target, for example
`R-SR-2#3~sr_mode=disabled`. The manifests take the cases in turn; IPv6 is a neighbour behind proxylegacy-sr; the
rotation phases are neighbours of the all-valid case `R-SR-4#0`. One base: 394 Combinations (before: 4 224).
A row that needs only a base Fact (`edge_equipped` false) has no witness: the nominal edges give it.

## Architecture

engine (vector → session config + trace request) → groups by session config → N Tracer sessions in
parallel (4 by default) → one `POST /api/trace` per Combination → Oracle → Verdict. The srtoken is minted
by the bff-go `TokenBuilder` built at the commit of the Base's last successful deployment (GitHub
Deployments of `Replay/bff-go`), faults injected through its real inputs. Every run records the revisions
it ran (bff-go, stream-router, cdn-video) and its Tracer timings.

## Commands

`tiktok matrix run [--rule=R-ED-4] [--base=ID,…] [--aspects=k=v,…]` · `replay VECTOR` · `diff [A.tsv [B.tsv]]
[--base=ID,ID]` · `gap` · `rules`. Planned, not built: `show`, `export VECTOR` (YAML Scenario). The current `tiktok matrix`
(coverage grid of the `@case` tests) becomes `tiktok coverage`.

## UI (Explorer, http://127.0.0.1:7690/matrix.html)

A **Matrix** screen next to the Explorer screen:
- overview: the Axes and their Values, the Oracle rules (formula + id), the last runs (Base, date,
  revisions, counts per Verdict);
- run: summary per family and per Invariant (refused wrongly / served wrongly / accepted bypass / n.a.),
  the violations, filterable per Axis, each row showing its vector, rule and observed vs expected;
- **Open in Explorer** on any row: the Explorer opens with that vector (`/?vector=…`, `POST /api/vector`) and
  replays it on a private engine, judged by the Oracle.

## Slices

1. ✅ Engine + Oracle on Base 0, m6web live (Tracer `legacy` profile), entry `sr.`/`proxylegacy-sr.`, DASH and
   HLS live master, srtoken faults (`/api/trace` `srtoken`), edge switch.
2. Tracer capabilities, one per Axis: ✅ SR mode (`overrides.stream_router`, a JSON merge patch; viceroy
   restarts once per mode), ✅ SID substitution (`/api/trace` `sid`), ✅ geo (the viewer stays 127.0.0.1 /
   FR / AS 3215 on all three hops; the edges' country lists move around it), ✅ `legacy-sr.` (Host header;
   judged on Stream Router only, verdict `pass (SR only)`, until the Tracer has the legacy edges' snapshots),
   ✅ DNS failover (route `dns_failover`: SR skipped, CloudFront edge with `Host: sr-…`), ✅ rotation
   (Axis `rotation`, family `chain`, 2026-11-25: the phases of the real rotation, `engine.ROTATION`; NUL-free
   test keys in the v1/v2 slots of both edges and of Stream Router, with their `__meta`
   (`overrides.stream_router_secrets`). Stream Router picks the key itself (`selectSigningKeyRef`): the interlock
   is under test, and a SID as issued must pass in every phase (R-ED-5). The obsolete `signer_key` × `edge_keys`
   forced SR's key and left the state unjudged, R-ROT-1). Phase `none_eligible` (2026-11-25): a second rotation before
  `activateAt` (rotate.ts checks `synced`, not `activateAt`), SR store written before the edges: no key is eligible and
  `selectSigningKeyRef` falls back to `keyRefs[0]` (team decision pending: which key, or no SID). Where no edge
  validates (prod nominal), the phases set SR's slots only (`engine.SLOTS`). A SID signed with a key the harness
  generated (`generated_keys`) is `n.a.`. The canary signs with `keyRefs [v1, v2]` (team, 2026-11-25: SR signs with
  v1 once eligible, the edges try v1 then v2); `[v2]` alone signed with the slot the next rotation drops and failed
  `edges_first`. Measured on Base 8 (m6web, rtlhu, rtlnl): `[v1, v2]` passes every phase but `none_eligible`
  (Cause `sid-fallback-unsynced-key`); Stream Router restarts once per phase), ✅ srtoken via bff-go (`fixtures/bff-go-minter/main.go` built with `go build -overlay` into a
   `git archive` of the commit of the last successful deployment to `rtlmutu-staging`, `tiktok/matrix/bffgo.py`;
   `/api/trace` `bff_go`; a missing `exp`/`r_hash`, which bff-go never omits, stays on the Python minter);
   ✅ viewer IP and #101: behind `proxylegacy-sr.` the viewer is 192.0.2.10 / 2001:db8::10 (falco `client.ip`),
   distinct from the proxy's 127.0.0.1; direct entries stay 127.0.0.1 (IPv6 n.a.: a sudo loopback alias).
   Base 5 runs the head of stream-router #101 (`tiktok/matrix/revisions.py`: `git archive` + `fastly compute build`,
   `overrides.stream_router_wasm`, its proxy VCL through `proxy_recv_source`, a test `proxy_token` on both
   sides). Each run writes `run-<date>.json` next to the TSV: revisions and counts.
   Speed: one persistent falco per proxylegacy viewer, Combinations grouped by session config
   (`engine.SESSION`): ~5 ms per trace refused by SR, ~100 ms through the chain.

Decisions (team, 2026-11-04):
- Violation kept on purpose: percent-encoded path refused by SR. (A srtoken without `exp` was kept too, until
  stream-router #113 refuses it, 2026-11-09.)
- DNS failover: the accepted bypass is the SID only; geo still applies at the edge (R-E-1 is an edge rule,
  after R-ED-1/R-ED-2).
- ~~The SID is valid in the path only: `?jwt=` is an alteration (R-ED-3).~~ Annulled 2026-11-10: a SID in
  `?jwt=` is checked like the path SID on both edges (R-ED-3/4, cdn-video #326; #325 closed).

Decision (team, 2026-11-09):
- Every edge, nominal or legacy, validates the SID like the nominal one: which edge Stream Router routes to is only
  configuration (`cfg:cdnHosts`). An edge with no validation deployed (Fastly VCL without `token_config`,
  CloudFront edge without function) serving protected content is a *forbidden state (deployed)*, R-ED-0
  (Cause `edge-without-validation`), whatever `edge_switch` asks: there is no switch to move there. Behind a
  legacy edge the Tracer runs that edge as deployed (the nominal table overrides it lacks are dropped); before,
  it stopped on `no Fastly table token_config in the legacy VCL`. Example: m6web staging legacy Fastly, geo
  snippet only. Prod (no function, no `jwt-recv`) and rtlde live go red on R-ED-0 too.

Decision (team, 2026-11-25): no Verdict is left unjudged (the *forbidden state* Verdicts are removed).
- The prod nominal edges (and their legacy pair) are destroyed once every pool is on the protected edges: they never
  validate and let protected content through, an accepted bypass (R-ED-0, `Facts.edge_retiring`, `Base.retiring`).
  Any other edge without validation must validate: a missing or forged SID it serves is *served wrongly*
  (R-ED-3/4, Cause `edge-without-validation`).
  - Replaced 2026-12-07: only the protected edges (4 per customer: protected-{,legacy-}edge-{cf,fastly}) get the
    SID configs, so the edge rules are judged on them only. On a nominal prod Base (`Base.retiring`), a row checks
    the Stream Router hop only (`pass (SR only)`); R-ED-0 and `Facts.edge_retiring` are removed. Example: prod
    m6web legacy with the staging SR config: the nominal legacy edge forwards `/<SID>/out/v1/…` (it removes the
    SID only when it validates) and the middle answers 403; that 403 is no longer judged. The DNS failover, which
    lands on the nominal CloudFront edge only, is still judged there (R-E-1).
- A state that only the code prevents is reached through the code's inputs, never forced (Axis `rotation`).
- A state that only the rollout order prevents (validation on before Stream Router issues the SID) is not traced
  when an Axis forces it (`n.a.`); the deployed rows and a plan's Base (`tiktok check`) check that order, a
  validating edge without SID there is *refused wrongly* (Cause `validation-before-sid`).
- The rollout runs in strict mode, not optional: Stream Router always receives a valid srtoken and validates it,
  for the protected and the nominal edges alike (a bad srtoken gets 498 on both Bases). The `sr_mode` Axis keeps
  optional and disabled as explored states only.
3. Material catalogue for every tenant (staging + prod), prod Bases and rollout stages.
   ✅ every staging tenant x type is a profile of `delivery-catalog.json` (9; rtlhu live has no staging edge),
   fetched by `tiktok autoconfig`: any Stream Router token config loads (`delivery.signing_plan`); keys from the
   CloudFront KVS, then the Fastly `jwt_keys` table, else generated (no edge accepts what is signed with them,
   as deployed); what the Tracer cannot reproduce is a profile limit (`run-<date>.json` lists them) and the
   Combinations it touches are `n.a.`: an edge the Stream Router never routes to, a srtoken source other than
   `bff-jwt ?srtoken=`, rotation on edges without key slots, a missing kind of material.
   A Base runs profile by profile (`--profile=…`, default every profile with `material`), each with the bff-go
   of its tenant's environment. The chosen cdnHost comes from the pool of `X-StreamRouter-Decision` (m6web live
   has two cdnHosts for edge-cf, with and without SID).
   Staging findings: rtlhu VoD SR names `edge-fastly.rtlhu.vod…` (real: `edge-fastly-rtlhu.vod…`); m6web VoD
   declares `bff-jwt` HS256 while bff-go signs HS512 (harmless: SR accepts both, `algo` is not enforced); rtlde VoD SID `test` signs with `frontauth`, held by no edge;
   videoland live `sid_key_bedrock_v2` differs between Fastly and CloudFront.
   `protected` is intent: every material is content, so a validating edge must refuse it without a SID. It is not
   read from the edges: rtlhu VoD protects `/rtlhu/` on Fastly (`protected_path`) and CloudFront (`*rtlhu/*`) while
   its content is `/rtl.hu/` (CloudFront 404s it; Fastly would serve its media without SID). Fastly's
   `token_config` without `enabled` is off, as on CloudFront (cdn-video #290 5cb83d7).
   ✅ Base 1 (prod deployed): 4 prod live profiles (`env: prod`: m6web, rtlhu, rtlde, rtlnl; their Fastly reads use
   `fastly_token_env` = `FASTLY_API_KEY_PROD`), material from the prod MediaPackage v2 channel groups (200 through the
   prod CloudFront edge). Bases 1–4 run on the `env: prod` profiles, 0 and 5 on staging. Prod as fetched 2026-11-05:
   no token anywhere (Stream Router `mode: disabled`, no sidConfigs; no CloudFront function on the live edges; no
   `jwt-recv` on Fastly). Prod VoD has no profile: `sr.vod.*` is an alias of the CloudFront edge (Stream Router is not
   in the VoD path) and rtlb2b has no prod edge.
   ⏳ Bases 2–4 (prod + #290 …): overlays of #290's Fastly snippets, edge function and KVS, and of the Stream Router
   config prod would get (team decision pending, see below).
   ✅ Base 6 (prod + staging config, `tiktok/matrix/transplant.py`): the prod bundle with every `tiktok matrix gap` item of
   a reference applied (Stream Router tokensConfig, sidConfigs and the SID per edge role; Fastly
   snippets by subroutine and priority, tables and ACLs; CloudFront function associations, path patterns, function
   code and KVS), registered as `<prod>+<reference>` in the Tracer. Kept from prod: hosts, pools, backends, origins,
   Lambda@Edge builds. Reference: m6web staging live (the only staging profile secured end to end), path customer
   swapped (6play -> rtlde). `tiktok matrix diff RUN0 RUN6 --base=0,6 --tenant=m6web,rtlde` then lists what prod
   configured like staging still does differently: an item the gap misses, or a prod particularity.
   ✅ Bases 8 and 9 (`tiktok/matrix/protected.py`): the canary Stream Router config
   (`docs/rollout/plan-canary-protected-edges-videoland-prod.md`, the BFF minting srtokens) on both sides of the
   split. Config: a protected twin with SID `sid-protected` (HS256, `sid_key_bedrock_v1`/`v2`, 8 h) per nominal and
   legacy cdnHost; `tokensConfig` strict, one `bff-jwt ?srtoken` source (HS512, `front_auth_raw`). Base 8 (the
   1 %): the `<tenant>-prod-<type>-protected` profiles (protected-edge-* and protected-legacy-edge-* pairs,
   `tiktok/catalog.py`), every `hosts` and `legacyHosts` member on its twin. Base 9 (the 99 %): the nominal profiles, twins
   declared, pools unmoved. The rendezvous hash puts a viewer fully on one side: any weight is a mix of the two.
   The SR signs SIDs with the key the protected edges hold and srtokens with a test key (its secret store cannot be
   read back). `edge_switch` on/off = plan phases 5/4; `sr_mode` the srtoken mode.
4. ✅ `tiktok matrix diff [A.tsv [B.tsv]] [--base=X,Y]`: Verdict moves between two runs, or two Bases of one run,
   matched on the vector without its Base (`tiktok/matrix/diff.py`).
5. ✅ Matrix screen (`tiktok/explorer/static/matrix.html`, `tiktok/ui/matrix_api.py`): runs, Verdicts per profile, violation clusters;
   *Open in Tracer* (`/#vector=…`, `POST /api/matrix/trace`) selects the profile, replays the Combination with its
   faults and store overrides, and shows its Verdict in the notes.
