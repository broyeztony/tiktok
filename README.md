# tiktok — local harness for the token securization chain

[![Watch the tiktok video on YouTube](https://img.youtube.com/vi/Al3kNUiCm1M/hqdefault.jpg)](https://youtu.be/Al3kNUiCm1M)

[Watch the video on YouTube](https://youtu.be/Al3kNUiCm1M).

One command runs the whole chain on this machine and asserts every step:

```
BFF minter (real StreamRouterTokenBuilder)  →  srtoken (HS512)
                     →  Stream Router (Viceroy)  →  302 + SID (HS256, path mode)
                                                      ├→ Fastly VCL  (falco simulate on the real generated VCL)
                                                      └→ CloudFront    (cf-simulate on the published function)
```

From this repository's root, `make` lists every target; the harness ones (`e2e`, `e2e-last`, `e2e-all`,
`e2e-matrix`, `e2e-plan`, `e2e-snapshot`, `e2e-follow`, `e2e-clean`) each call one `tiktok` command. `make install` symlinks the CLI into `~/.local/bin` (override with
`PREFIX=...`) so it can be run as `tiktok` from any directory; `make uninstall` removes it.

`tiktok` with no argument lists its commands; `tiktok help COMMAND` details one.

## Project layout

Application code lives in the `tiktok/` Python package, with dedicated `explorer/`,
`ui/`, `matrix/`, `inventory/`, and `material/` subpackages. Python and JavaScript
unit tests live in `tests/`. The Python scripts at their original paths are thin
compatibility launchers; `make install`, `python3 cli.py`, and existing scripts
continue to work. `python3 -m tiktok` also runs the CLI from the checkout.

See [Development](docs/development.md) for the directory map, imports, and test commands.

**For agents.** `--json` on `status`, `inventory show`, `autoconfig --list`, `trace --start`, `matrix
run|replay|diff|gap|rules` prints one `{ok, result, warnings, guardrails}` object on stdout (the prose stays on
stderr; `inventory show` gives JSON whenever stdout is not a terminal). Key values found in the bundles are
redacted from it. `tiktok status [--deployed]` says how old each bundle, the inventory and the last run are, and
with `--deployed` whether the deployed Fastly version or CloudFront distribution moved since the fetch.
Every Fastly, AWS and Terraform command the harness runs goes through `guardrails.check`: anything but a read
(`list`/`describe`/`get`, `terraform plan|show`) is refused.

**Notes.** What to know before a command lives in [knowledge/notes.yaml](knowledge/notes.yaml), one short note per
fact (`must`, `gotcha`, `how`, `why`), each for some commands, in a scope, optionally when a state holds:
`tiktok notes --for="terraform init" --cwd=<layer dir>` lists them, `tiktok notes show ID` details one, and every
`--json` answer carries in `notes` those its state triggered. The `.claude/settings.json` hooks of stream-router and
cdn-video add `status --deployed` and `guide` at session start, and the must/gotcha notes before each Bash command
(a guardrail breach is denied). Checks: `python3 -m unittest tests.test_notes`.
The `guide`, `notes`, and hook commands work without the companion checkouts, so the repository's guidance can be
consulted immediately after cloning. Other harness commands may require the checkouts and tools listed below.

## First-time Tracer setup

For repeatable debugger walkthroughs, assertions and animated GIF exports, see
[YAML scenarios](scenarios/README.md): `tiktok scenario run FILE.yaml --gif`.

Install Python 3, Node.js, Go/TinyGo, Fastly CLI (with Viceroy), falco, AWS CLI and netcat (`nc`).
Clone this repository and run `make install` to expose `tiktok` (or invoke
`python3 cli.py` from the repo root). tiktok reads a stream-router checkout (`src/`, the VCL
Terraform, `integration-tests/fixtures`) at `$STREAM_ROUTER` (default `~/Documents/stream-router`)
and a cdn-video one at `$CDN_VIDEO` (default `~/Documents/cdn-video`). Setup reports missing tools;
it does not install packages or collect credentials.

Authenticate AWS profiles `6cloud-staging` and `rtlde-staging`, and the Fastly CLI with read access
to the catalog's services/config stores. AWS needs distribution, policy and associated
function/KVS/Lambda read access. If credentials are missing, expired or rejected, setup names
the required profile/account and prompts you to log in in another terminal, then press Enter
to retry once (or type `s` to skip that profile and continue). For example, M6 requests
`6cloud-staging`, account `311275790335`. Use your usual login tool; AWS SSO users can run
`aws sso login --profile 6cloud-staging`. Noninteractive runs print the same guidance without
waiting for input and return a failure status. Permission denials without an authentication
failure remain errors: logging in does not grant missing permissions. Valid cached bundles
need no login until refreshed.
Then:

```bash
tiktok autoconfig --list
tiktok autoconfig                        # prepare every catalog entry, no selection prompt
tiktok explore --start                  # the Explorer, http://127.0.0.1:7690

tiktok reconfig                         # refresh every catalog entry; restarts the Explorer engines
```

The standalone Tracer (`tiktok trace --start`, port 7691) is the step debugger the Explorer runs inside its engines.

`trace --start` always restarts: a running Tracer is stopped first. Its ports are reserved for it: whatever
holds one (an engine a previous Tracer left, or any other process) is stopped, and `trace.log` names it.
Move a port with `UI_*_PORT` to keep a process on it.

`autoconfig` checks tools, builds Stream Router when missing/stale, and fetches and validates
**all catalog profiles**, including in noninteractive shells. Repeating it reuses valid cached bundles.
Batch setup preserves your selected profile; a fresh install selects the first successful entry
(M6 live when accessible). A failed profile does not prevent the others from being prepared;
the command reports each failure and exits nonzero if any failed.
`autoconfig --profile ID` or `reconfig --profile ID` optionally prepares/selects only that entry.
`tiktok trace --start --profile ID` selects an already configured bundle for that run.
Explicit `--delivery-profile FILE` remains supported and overrides the saved selection.

The bundled [delivery-catalog.json](delivery-catalog.json) contains only public identifiers,
hostnames and URL presets—not credentials or snapshot key material. It includes **M6 web staging
live** (6ter HLS/DASH and W9 HLS presets), **RTL DE staging VoD** (DASH, HLS) and **RTL DE B2B staging
VoD** (the RTL DE DASH manifest through the RTL B2B edges, which route `/rtlde/` to the RTL DE middle).
For example, after one `tiktok autoconfig`, start M6 with
`tiktok trace --start --no-real --profile m6web-staging-live`, or RTL DE with
`tiktok trace --start --no-real --profile rtlde-staging-vod` (it replaces the running Tracer).
M6's BFF/SID signing keys come from its downloaded CloudFront KVS snapshot, into a private
per-bundle secret store. The adapter rejects unsupported token configurations or missing keys;
it never disables authentication to make a replay pass. RTL DE needs no signing keys.
Both use isolated local runtime configuration; existing legacy signing-key fixtures are not overwritten.
No BFF checkout is required: the bundled Python minter is the fallback.

Snapshots live in private, gitignored `.local/delivery-bundles/<generation>/` folders.
Each includes `manifest.json` with fetch time, source IDs, Fastly version and artifact SHA-256s;
CloudFront snapshots include distribution metadata, policies and deployed function/Lambda versions.
Each bundle is registered atomically only after validation. Failed downloads do not replace that
profile's working bundle. Old generations remain on disk and running tracers keep theirs until restarted.
These commands do not deploy, change cloud configuration or restart an existing Tracer.
The older `tiktok refresh` still refreshes the original live test harness; it is not `reconfig`.

```bash
tiktok                       # the command list
tiktok run                   # interactive: settings, case picker, result table
tiktok run cf                # every CloudFront case, no prompts
tiktok run expired --proxy   # every case about expiry, against the real origins
tiktok last                  # repeat the previous selection and settings
tiktok all                   # every case with the saved settings
tiktok cases rotation        # list the declared cases matching a word
tiktok coverage              # the coverage matrix of the cases
tiktok refresh               # re-fetch the VCL and the CloudFront snapshot
tiktok token --check         # mint one srtoken for this machine's public IP and send it to staging
tiktok token --token-only | tiktok sid --check   # ... exchange it for a SID, then fetch the manifest
tiktok stop                  # stop servers a kept-alive run left behind
tiktok inventory show --prod --tenant=hu         # cdn-video deployed inventory in ftv (refresh [--prod]: re-collect)
tiktok manifests --type=vod --check              # test manifest URLs of the catalogue, fetched now (sweep: live, MediaPackage)
tiktok manifests refresh --type=vod --write      # replace the ones that no longer play (live: MediaPackage, VoD: CloudFront logs)
tiktok run cf --cf-function <cdn-video>/packages/edge-function/dist/edge-function.min.js
                             # CloudFront cases against a local build instead of the published function
tiktok run cf --kvs-set 'token_config={"enabled":false,"tokens":[]}'
                             # ... or with a store entry overridden (repeatable)
tiktok run fastly --snippet jwt-recv=<cdn-video>/.cloud/terraform/60_fastly/vcl/jwt_recv.vcl
                             # Fastly cases against the VCL a cdn-video change would deploy
tiktok falco --snippet jwt-recv=<…>/jwt_recv.vcl --table token_config.enabled=false --port 3130
                             # ... or one falco on it, for manual curls
```

`--snippet NAME=FILE` swaps a cdn-video snippet template (rendered like Terraform's `templatefile`,
`jwt_key_names` defaulting to the keys the active snippet reads) into the fetched active VCL;
`--snippet NAME:TYPE:PRIO=FILE` places the snippet in `vcl_TYPE` at priority `PRIO` instead, for a
snippet the change adds or re-prioritises (e.g. `recv-geoblock:recv:5`, `jwt-recv:recv:6`).
`--table DICT.KEY=VALUE` sets a dictionary item, declaring the dictionary if the VCL has none.
`vcl-candidate.py` does the assembly and can be used on its own. When the VCL reads the
`token_config` switch, `run.sh` also starts a second falco (`:3126`) with
`token_config.enabled=false`, which the `validation off` Fastly cases use; on a VCL without the
switch they are skipped. Likewise a VCL reading `geo_config` gets two more falcos with geo-blocking
on. falco reports every client's country as `unknown`, so the third (`:3127`, whitelist FR) leaves
the viewer outside (`geo-blocked country`: a valid SID refused), and the fourth (`:3128`, whitelist
`unknown`) puts it inside (`geo-allowed country`: a valid SID served, no SID still refused).

When `tiktok autoconfig` has prepared the `rtlde-staging-vod` bundle, `run.sh` also replays the
VoD edges from it: cf-simulate on its CloudFront edge snapshot (`:3135`) and falco on its Fastly VCL
(`:3136`). The `CloudFrontVod` and `FastlyVod` cases (`tiktok run vod`) hold them to what the live
edges guarantee (SID matched, validated, moved to `?token=` and out of the cache key; geo-blocking
before the SID, bans, CORS on the edge's own 403). They fail until the VoD tier gets the live
controls (cdn-video `.knowledge/token-security-prod-readiness.md`, V rows). The VoD stores define no
sidConfig yet, so their SIDs are signed by hand; without the bundle they are skipped. `VOD_PROFILE`
selects another bundle, e.g. `VOD_PROFILE=rtlde-rtlb2b-staging-vod tiktok run vod` once
`tiktok autoconfig --profile rtlde-rtlb2b-staging-vod` has prepared it. A VoD VCL with the geo snippet gets a second falco (`:3137`, whitelist FR).

`tiktok run vod --vod-candidate ~/Documents/cdn-video` replays what a cdn-video checkout would deploy
on those VoD edges, before it is deployed (`vod-candidate.py`): the checkout's VoD main VCL
(`vod/cache_option.vcl`) and the VoD Fastly snippets of `fastly-vod.tf` in the bundle's VCL (signed
with the harness SID key, validation on), and a cf-simulate overlay putting the uncached manifest
behaviors, `*/<customer>/*`, the live cache and origin request policies and the checkout's
`packages/edge-function/dist/edge-function.min.js` (`pnpm build:edge-function`) on the VoD CloudFront
edge. It also writes the middle's overlay, the checkout's `vod-manifest-rewriter`
(`pnpm --filter lambda-vod-manifest-rewriter build`), which the Tracer's `--vod-candidate` uses.

`--cf-function` and `--kvs-set` change what cf-simulate runs, never staging, and are deliberately
not saved: `tiktok last` goes back to the published function and the real store. Both appear in the
result header. A single request can also override store entries with the
`x-cf-simulate-kvs: {"key": value}` header, which is how the `validation off` cases switch
`token_config` off for themselves without affecting the rest of the run.

`tiktok token` exists because of a trap worth knowing: `--client-ip 195.88.195.146` is *emulated*
with a loopback alias, so locally the request really does come from that address, while a request
to staging leaves from this machine's public address. A token minted for the alias is refused by
staging with `token:bff-jwt:invalid` — the same reason a genuinely foreign token gets. The command
mints for the address the target will actually see (`--local` for the harness's own server), prints
a ready-to-paste curl, and with `--check` sends it and reports the decision header. `tiktok sid`
continues the chain: it hands an srtoken (argument or stdin) to Stream Router, prints the SID from
the 302 — issued by Stream Router, not minted here — and with `--check` follows the redirect to the
edge and reports what came back. It warns up front when the srtoken's `r_hash` does not match the
path, which is otherwise a puzzling `token:bff-jwt:invalid`.

## The request debugger

### A matching delivery profile

Use `tiktok trace --start --no-real --delivery-profile /absolute/path/profile.json` to select
Stream Router, Fastly VCL, edge/middle CloudFront snapshots and hostnames together. Stop the
running Tracer first. Profile paths resolve relative to the JSON file; fetched artifacts stay local.
The profile is checked for matching AWS accounts, CDN aliases, Stream Router hosts and middle targets.
Missing artifacts or mismatches fail startup instead of falling back to live snapshots.

For the downloaded RTL DE staging VoD bundle, use
`--delivery-profile ~/Documents/tiktok/.local/rtlde-staging-vod/profile.json`.
Paste either `/rtlde/output/.../static/...mpd` or the full
`https://sr.vod.staging.rtlde.bedrock.tech/rtlde/output/.../static/...mpd` URL. Queries are preserved.
A production hostname or live path is rejected while this staging VoD profile is selected.
Stub-mode 200 responses demonstrate the local chain, not availability of the real asset or DRM playback.

Profile JSON requires `name`, `account`, `service`, `token_mode`, `request_hosts`,
`hosts` (`fastly`, `cloudfront`, `middle`), `sr_config`, `vcl`, `edge_snapshot`, and `middle_snapshot`.
Optional `presets` contains `{ "label": "...", "path": "..." }` entries.
This first profile implementation supports `token_mode: "none"` only, verified against a snapshot
with disabled token validation and no SID configuration. The existing default live workflow still
mints tokens. Authenticated tenant profiles, automatic profile discovery/switching and fetching
missing snapshots are not implemented yet; adding arbitrary URLs does not infer a configuration.

### Stream Router-only override

For a Stream Router-only investigation, `SR_CONFIG_STORE=/absolute/path/store.json tiktok trace --start --no-real`
loads a complete flat config-store snapshot instead of building the default live fixtures.
Stop an existing Tracer first. Snapshot values must be JSON strings, with `cfg`, `cfg:urlFormats`,
`cfg:cdnHosts`, and `cfg:<service>`, `map:<service>`, `routing:<service>` for every URL service type.
Keep fetched snapshots under the ignored `.local/` directory.
For example, the RTL DE staging VoD store `Gl1Y7r4L8XVnYIV6bg7to2` accepts `/rtlde/output/.../static/...mpd`
and currently redirects to `edge-cf.vod.staging.rtlde.bedrock.tech` without issuing a SID.
This option does **not** switch CDN snapshots or minter keys: downstream responses are not evidence
about the selected tenant. Restart without `SR_CONFIG_STORE` to restore the default live fixtures.

`tiktok trace --start --open` (or `make e2e-ui`) starts it in the background (`tiktok trace --stop` stops it) and opens a local page that traces one request through the chain
and records every stage: Stream Router, each Fastly subroutine and snippet, the CloudFront
behavior, function, cache key and origin request, what the middle receives, and the response.
You scrub through the recording with ← →. The graph lights the node and part each step belongs
to, one lane per query parameter shows what happens to it, and the environment box shows the
request as each step left it, with links into the cdn-video templates.

It runs the same engines on ports of its own (7677, 3184–3190), so a `tiktok run` can go on next
to it. The origin is a local stub unless you switch to `real`. falco runs an instrumented copy of
the generated VCL with the same line numbers (one `@process` mark per snippet, the cache key and
the TTL mirrored into headers).

Both CloudFront distributions, the edge and the middle, run on the same engine (`cf-simulate.js`),
each on its own snapshot, chained edge → middle → stub: behavior, CloudFront Functions and
Lambda@Edge on every event (viewer-request, origin-request, origin-response, viewer-response),
cache key, origin request (policies, origin groups, custom headers, `cf.updateRequestOrigin`). The
middle's rewritten manifest shows as a diff. `tiktok refresh` snapshots the middle into
`fixtures/cloudfront-middle/` (gitignored: it holds the MediaPackage CDN identifier).

To trace a change that is not deployed (a new behavior, policy or function), pass an overlay:
`tiktok trace --start --middle-overlay FILE` (or `--edge-overlay`). The format is at the top of `cf-engine.js`:
behaviors, origins and policies patch the snapshot, `functions` maps a function name to local code.
Under `/csm/` the stub plays Yospace (Edge Balancer 302, Edge 302 with `;jsessionid=`, session MPD).

### A cdn-video VoD change, before and after

`--middle-origin real` points the simulated middle at the real origins instead of the stub, so its
manifest rewriter works on the real manifests; the page shows what it changed as a diff.
`--vod-candidate <cdn-video>` replays what a cdn-video checkout would deploy on a VoD profile (its VCL,
both CloudFront hops, its edge function and `vod-manifest-rewriter`, built first), validation off as
deployed. Same request, twice:

```bash
tiktok trace --start --no-real --profile rtlde-staging-vod --middle-origin real --open      # as deployed
tiktok trace --stop
tiktok trace --start --no-real --profile rtlde-staging-vod --middle-origin real \
    --vod-candidate ~/Documents/cdn-video --open                                              # with the change
```

Paste the "RTL DE VoD — HLS master" preset with the query `jwt=<any JWT>` (validation off, the
CloudFront edge moves it to `?token=` unchecked, as it would a SID) and compare both traces: the page
diffs what the middle's Lambda@Edge changed in the manifest.

- **replay** (`r`): a second viewer, some seconds later and optionally with another query. Each
  cache says HIT, MISS, EXPIRED or PASS and why; viewer 2's timeline stops at the cache that serves
  it, and a hit for another query is flagged as wrong content.
- **stores** (`s`): override CloudFront KVS entries and Fastly dictionary items (change, add,
  delete) for the next traces. Key material is listed by key only.

Design and next slices are in `ui/DESIGN.md`; `make e2e-ui-test` runs the recorder's and the
CloudFront engine's unit tests.

`run.sh` is the engine underneath and stays usable directly:

```bash
./run.sh                 # everything, offline validators
./run.sh --proxy-origin  # + falco forwards accepted requests to the staging origin
./run.sh --refresh-vcl   # re-fetch the active VCL of the m6web edge service
./run.sh --build         # force a wasm rebuild (automatic when the Go sources change)
./run.sh -k expired      # only tests matching a pattern
./run.sh --keep-running  # leave stream-router (:7676) and falco (:3124) up for manual curls
./run.sh --refresh-only  # fetch both edge artifacts and stop
```

## The combinatorial matrix

`tiktok matrix run` sends Combinations of the pipeline's degrees of freedom (`tiktok/matrix/axes.py`) through the
running Tracer and judges each one with the Oracle (`tiktok/matrix/oracle.py`, written from intent; `tiktok matrix
rules` prints it). A Combination is a vector of frozen Value indices in four blocks: the base (one of the 20
deployments, tenant x env x type, e.g. `m6web-prod-live`), the config aspects (`sr_revision`, `pools`,
`config_from`, `sr_mode`, `edge_switch`, `geo`, `rotation`), the request (entry, manifest, srtoken and SID
faults) and the edge. `tiktok matrix replay 0.0.1.0.0.0.0.0.0.6` replays one. Results go to
`.local/matrix/run-<date>.tsv`. By default a run takes the full plan: every configured base with `material`,
deployed; its canary sides (`pools=protected`, `pools=twins_unused`) where a protected twin is configured;
`config_from=staging` on prod; `sr_revision=main` on staging (`--base=ID,…`, `--aspects=k=v` narrow it). It
selects each bundle in the Tracer in turn and restores yours afterwards: `tiktok autoconfig` first. Prod Fastly
reads need `FASTLY_API_KEY_PROD`. A Combination the Stream Router sends to a protected edge
(m6web staging live: 100 % to `protected-edge-*`) is traced again on the base's protected twin bundle and judged
there. A base without an edge (rtlb2b prod, rtlhu staging live: Stream Router only)
is not run. `tiktok matrix diff` lists the Verdicts that moved between the last two runs (or `A.tsv B.tsv`,
or two bases with `--base=ID,ID`). In the Explorer, **matrix** (http://127.0.0.1:7690/matrix.html) shows every run:
Verdicts per profile, violations grouped, and *Open in Explorer* to replay one with its Verdict.
Design: `docs/matrix-plan.md`, ADR 0001, `GLOSSARY.md`.

**Legacy edges.** When Stream Router redirects to a legacy host (the pool's `legacyHosts`), the Tracer runs the
legacy Fastly and CloudFront edges of the profile from their own deployed config (`legacy-edge.vcl`,
`cloudfront-legacy-edge/` in the bundle; prod chains legacy Fastly -> legacy CloudFront -> middle, staging legacy
Fastly -> middle). The trace says `tier: legacy`, both lanes show the legacy hosts, and the matrix judges
`legacy-sr` on the legacy pair's tables, KVS, function and keys. A bundle fetched before that (`tiktok status`)
still shows the legacy host dashed and judges `pass (SR only)`: `tiktok reconfig` fetches the legacy edges.

## What runs

| Step | Tool | Where it comes from |
|---|---|---|
| Mint `srtoken` | `fixtures/bff-minter/mint_bff_token.php` | the BFF's own `StreamRouterTokenBuilder`, autoloaded from a `service-bedrock-bff` checkout (`BFF_DIR`), signed with `frontauth` from `fixtures/secret_store.json` |
| Mint `srtoken` (fallback) | `fixtures/mint_bff_token.py` | stdlib reimplementation, used when the real builder is not installed, and asserted byte-identical to it by `test_bff_srtoken_valid` |
| Stream Router | `fastly compute serve --env test` | `src/fastly.test.toml` wires the config store, secret store and geolocation fixtures |
| Fastly edge | `falco simulate` | active VCL of service `C0E7JgTGJQN2wi7JCPJ9m2`, fetched with `fastly service vcl describe` into `.local/` |
| CloudFront edge | `cf-simulate.js` | snapshot of distribution `E2L0J5VXW8OOLB`: cache behaviors, the `LIVE` function code and its key-value stores, fetched with `fixtures/fetch_cloudfront.py` into `fixtures/cloudfront/` |

The suite is `tiktok/e2e_test.py` (stdlib `unittest`). `run.sh` only prepares fixtures, starts and stops the servers,
and exports the environment; the suite can be pointed at already-running servers with the same variables.
`tiktok/cli.py` is a prompt-driven front over `run.sh`: it asks for the client address (plain 127.0.0.1 or a
sudo loopback alias), the path, the Fastly and CloudFront options, then lists every case with its
`proves` sentence so you pick by number, group or "all". The menus hold no list of tests: they are
derived from the declarations in `tiktok/cases.py`, as are `--matrix` and `TEST_PLAN.md`. Settings are remembered in `.local/cli-settings.json`. Servers a kept-alive run leaves behind are recorded in `.local/servers.json`: the CLI stops them when you quit (however you quit), and offers to stop any it finds left over from an earlier session.
Each run also writes `.local/last-run.json` (one record per test: the case it declares, status, message,
duration, and the run settings) which the CLI renders as a table and which any other front, such as a web
page, can consume. The settings are chosen once per run and held constant — client address, path and
channel, falco trace or proxy, config overlay, whether the CloudFront check runs — and are printed in the
result header: a pass in trace mode and a pass in proxy mode are different claims.

## Adding a case

Cases are declared as metadata next to the test, in `tiktok/cases.py`, which is the only place the taxonomy
lives. `TEST_PLAN.md` is generated from it (`make e2e-plan`) and cannot drift.

```python
@case(token=SRTOKEN, fault=EXPIRED, validator=STREAM_ROUTER, origin=MINTED,
      expect=reject(reason='token:bff-jwt:invalid'),
      proves='an srtoken past its exp is refused before any SID is issued')
def test_sr_srtoken_expired(self):
    ...
```

- **Name it from the triple**: `test_<validator-short>_<token>_<fault>`, with the validator short forms
  `sr`, `fastly`, `cf`, `chain`, and a suffix when the case is a variant of one already there. The
  whole-chain case is the one exception: it cuts no single arrow, so it is named for what it walks
  (`test_chain_bff_to_manifest`).
- **`proves`** is one present-tense sentence stating what the test proves, not what it does. It replaces
  the docstring and is what the menu, the matrix and the plan render.
- **`origin`** says where the token comes from, which is what makes a step test's shape a declared
  property rather than an accident. `minted` is driven from the real minter and is the default to reach
  for; `forged` is built by hand and has to justify itself in `note` — most faults qualify, because
  Stream Router always signs correctly and the SID TTL is eight hours, so a bad signature or an expired
  SID cannot be obtained from the real thing. A *misuse* of a legitimate token (replaying a SID minted
  for another channel) needs no forging and is minted. `omitted` means there is no token.
- **`status`** is `covered` by default. `finding` marks a test that asserts what the system does *not*
  enforce: passing means "still true, still a finding", and a failure means someone tightened something
  and you want to hear about it. `planned` entries live in the `REGISTRY` in `tiktok/cases.py`, carry no test,
  and write `proves` as the assertion they would make; the CLI lists them and explains them instead of
  running them.
- `cases.py --check` enforces all of this (naming, duplicates, unjustified forgeries, tests with no
  declaration) and runs as part of `make e2e-plan`.

## Assertions

`make e2e-matrix` prints the whole space, token × fault × validator, with the gaps and the findings in
it; `TEST_PLAN.md` is the same thing with one line per case. The prose below is the summary.

`FullChain` walks one request the whole way: mint an srtoken, follow the 302 to whichever edge the
rendezvous hash picked, and require a manifest back (through falco in proxy mode, otherwise straight to
the staging edge). It is the test to run for a yes/no on the pipeline. The groups below are step checks:
they share the real SID from a live redirect for the happy case and forge tokens for the rejections, so a
failure points at one validator instead of "something in the chain".


Stream Router inbound (`StreamRouterInbound`):
valid token → 302 whose SID is HS256-signed with `sid_key_bedrock_v1` and carries `iss`, `sub` = contentId,
`scope` = path, `ip` = client, `exp` ≤ now + ttl, and the srtoken's `accountid`/`deviceid`/`auth_method`;
a token minted for another IP of the same /24 is accepted; missing token, tampered signature, unknown key,
expired, wrong `r_hash` (other path) and other /24 (`geo.ip`) are rejected with the matching
`X-StreamRouter-Decision` reason.

Fastly VCL (`FastlyVCL`): the Stream Router SID passes (`vcl_error` never runs, the token is stripped before
the origin fetch); tampered signature, unknown key, expired, `alg: none` and token-less manifest get 403.
With `--proxy-origin` the accepted request must come back as a manifest (`#EXTM3U` / `<MPD`).

CloudFront edge (`CloudFrontEdge`): the same SID replayed against the published function, with the real
key-value store behind it; tampered signature, unknown key, expired, `alg: none`, token-less manifest and a
SID minted for another channel (`sub` mismatch) are refused. `CloudFrontBehaviors` asserts the layer around
the function, which no test that calls the function directly can see: that a token-prefixed manifest path
matches the `*/out/v1/6play/6play-*/*` behavior and is sent to the middle-CDN origin, that a valid SID on a
path outside that pattern is *accepted by the function* yet falls to the default behavior and its empty
catch-all origin — a failure that looks like a token rejection and is not — and that every key listed in
the store's `token_config` is accepted, which is what makes a key rotation survivable.

Two tests assert what the system does *not* enforce, and are tagged `finding` rather than `covered`:
Stream Router accepts an HS256 srtoken although the source declares `algo: HS512` (the declared algorithm
is logged, not enforced), and the VCL accepts a SID minted for another channel (it reads neither `sub` nor
`scope`, while the CloudFront Function does compare `sub`, so resource binding at the edge is asymmetric).
If one of them starts failing, someone has tightened an edge — that is the notification, not a regression.

Neither edge reads the SID's `ip` claim, and that one is deliberate: a viewer on a train or moving between
mobile cells changes address mid-stream, and playback has to survive it. The claim is there for analytics
and forensics. Client binding is enforced on the way in instead, where the srtoken is checked against the
client's /24. Both edges are tested for the tolerance (`test_fastly_sid_wrong_client`,
`test_cf_sid_wrong_client`), so tightening either one breaks a test on purpose.

Both edge validators run whatever host the redirect picked: both edges validate the same SID key.

## Requirements

`fastly` (authenticated: `fastly whoami`), `falco`, `python3`, `jq`, `nc`; `src/bin/main.wasm` (built with
rebuilt automatically when its sources change); `fixtures/secret_store.json` (real staging keys, gitignored); `php` and `composer` for the real
srtoken minter (`make e2e-minter`, then a `service-bedrock-bff` checkout at `BFF_DIR`); `node` and an
authenticated AWS CLI for the CloudFront snapshot (`saml2aws login`, profile `6cloud-staging`, account
311275790335). No cdn-video checkout is needed: the function code comes from the distribution itself.

Defaults are environment variables read by `run.sh`: `E2E_PATH`, `CLIENT_IP`, `SR_PORT`, `FASTLY_SERVICE_ID`,
`EDGE_HOST`, `VCL_FILE`, `CONFIG_OVERLAY` (a `fixtures/configs.*` overlay directory), `CF_DISTRIBUTION_ID`,
`CF_SNAPSHOT`, `CF_EDGE_HOST`, `CF_PORT`, `AWS_PROFILE`.

## Where the srtoken comes from

The srtoken is the input the whole chain hangs on, and it is the one component with no deployed
artifact to fetch: the BFF runs its PHP in ECS, so there is nothing to download the way the VCL and
the CloudFront function are downloaded. The harness therefore runs the real class out of a checkout.
`fixtures/bff-minter/mint_bff_token.php` autoloads `StreamRouterTokenBuilder` from `$BFF_DIR/src`,
supplies the auth-provider JWT the builder copies its claims from, and prints the token — so claim
order, `geo` filtering, key normalisation and HS512 are the production ones, not our reading of them.
Only the third-party packages are installed here (`make e2e-minter`); the builder always comes from
the checkout, and `run.sh` logs the commit it was at.

`fixtures/mint_bff_token.py` remains as a zero-dependency fallback for when the checkout or PHP is
missing, and `test_bff_srtoken_valid` builds the same claims both ways and requires the two tokens
to be byte-identical — borrowing only the clock, so a change of claim set, claim order, `geo` shape
or serialization fails there instead of surfacing as a mysterious rejection downstream. Which minter
a run used is recorded in the settings fingerprint: a pass with the fallback is a weaker claim.

`tiktok falco` runs the simulator on a VCL file and port you choose, which is how a candidate VCL
gets compared against the deployed one: start both, replay the same SID at each, and read the two
answers. `falco simulate` has no port flag, so the command writes a `.falco.yaml` in a per-port
working directory under `.local/`; instances are tracked there and `tiktok stop` takes them down
with everything else.

```bash
tiktok falco .local/m6web-generated.vcl --port 3131   # as deployed
tiktok falco .local/candidate.vcl       --port 3130   # with a change
# same SID at both -> 200 on 3131, 403 on 3130
tiktok falco --stop
```

## The two edge simulators

Both edges are replayed from what is *deployed*, never from a repo checkout, so neither simulation can
drift from staging without a refresh showing it:

| | Fastly | CloudFront |
|---|---|---|
| simulator | `falco simulate` (third-party) | `cf-simulate.js` on `cf-engine.js` (here) |
| code under test | active VCL of service `C0E7JgTGJQN2wi7JCPJ9m2` | `LIVE` function of distribution `E2L0J5VXW8OOLB` |
| refreshed by | `--refresh-vcl` | `--refresh-cf` |
| config | edge dictionaries, inside the fetched VCL | key-value stores, fetched alongside |
| routing | the VCL is the whole edge | cache behaviors pick the origin *before* the function runs |
| trace mode | JSON trace, no origin contacted | JSON trace, no origin contacted |
| `--proxy-origin` | falco fetches the real origin | cf-simulate fetches the behavior's origin |

`cf-simulate.js` rewrites the published function's `import cf from "cloudfront"` to `cf-runtime.js`, which
implements the key-value store handle against the snapshot; everything else the function uses (`crypto`,
`Buffer`, `console`) is Node's own. The function's `cf.kvs()` call happens once at import, as at the edge,
so requests are served one at a time. The engine (`cf-engine.js`) runs any distribution: behaviors,
cache and origin request policies, origin groups with failover, CloudFront Functions and Lambda@Edge
on every event, `cf.updateRequestOrigin` and `cf.selectRequestOriginById`. `--origin URL` sends every
origin fetch to a local server instead (Host stays the real origin's, secret custom headers become
placeholders), `--overlay FILE` patches the snapshot, and `GET /__cf-simulate/traces` returns the full
traces. What is *not* simulated: the cache itself (tiktok trace compares TTLs across two traces instead),
origin shield, request collapsing, and the viewer's geolocation — `cloudfront-viewer-country` and `-asn`
come from `--viewer-country`/`--viewer-asn` (or from the request headers), not from a geo database. In a
viewer-response event the request is the one the viewer-request code left.

`--kvs-set key=value` overrides a store entry for the run, which is how a ban-table or feature-flag case
can be exercised without touching the staging store.

## Client IP

By default requests come from `127.0.0.1` and the srtoken is minted with `geo.ip = 127.0.0.1`, so no privilege
is needed. `--client-ip 195.88.195.1` reproduces a real public address: `run.sh` adds a loopback alias
(`sudo ifconfig lo0 alias`), binds Stream Router on it and removes the alias afterwards. Only `127.0.0.1` has
a `fixtures/geolocation.json` entry, so geo-based routing rules see no country for other addresses.

## Secrets

Nothing under `.local/` may leave this machine: the generated VCL embeds the real edge dictionary
(`jwt_keys`), `sid_fixture.json` holds the SID signing key, and the logs echo tokens. The directory is
gitignored here, and so is `fixtures/cloudfront/` — the key-value store snapshot holds the real SID and
frontauth keys, and the function snapshot is the deployed code. Do not edit the generated VCL to quiet
falco's lint remarks (for instance around `beresp.backend.ip`): lint reports 0 errors and the simulator runs it as is.
