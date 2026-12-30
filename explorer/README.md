# tiktok explore

One request in, one verdict out: the status the player gets, the node of the stack that decided it, why, and
whether the player can then get the segments. It also serves the matrix
(`/matrix.html`) and canary (`/canary.html`) screens. It runs the Tracer engines (Stream Router under Viceroy,
falco, cf-simulate) on private ports, so it never touches a matrix run.

```
tiktok explore --start
```

Then open http://127.0.0.1:7690.

## Profiles: 20 bases, a What-If, custom profiles

- **A base profile is one deployment:** a tenant (m6web, rtlhu, rtlde, rtlb2b, rtlnl) × live/VoD × staging/prod.
  It holds all the infrastructure of that deployment: the Stream Router, the nominal, protected and legacy edges,
  the middle. Technically, the protected edges are a second bundle (`<base>-protected`). `tiktok autoconfig
  --profile <base>` fetches both bundles together, so they hold the same Stream Router config. When the SR picks
  a `protected-edge-*` host, the run continues on that bundle. If the two bundles hold different SR configs, the
  verdict shows a warning with the refresh command.
- **Three bases have no edge:** `rtlhu-staging-live`, `rtlb2b-prod-live` and `rtlb2b-prod-vod`. Their Stream Router
  is deployed, but no Fastly or CloudFront edge exists (the edge hostnames have no DNS record). The selector lists
  them, disabled, with this reason.
- **The What-If changes a base without a new profile.** It has these parts:
  - aspects, the matrix values: `sr_revision`, `pools`, `sr_mode`, `edge_switch`, `geo`, `rotation`;
  - the whole Stream Router config (stored as a JSON merge patch);
  - the Fastly tables and VCL, the CloudFront KVS and function;
  - the secrets, masked in the page, with an eye to show one;
  - git worktrees: stream-router (its WASM is built once per commit and diff), cdn-video (its edge function);
  - a Fastly version (a rollback);
  - the origin state: status, delay, `Cache-Control`.
- **A custom profile** is a base and its What-If, saved under a name in `.local/explorer/custom/`. The page
  opens it with "Open…". It never appears in the list of bases. Example: "m6web prod live · protected 100 %"
  is `m6web-prod-live` + `pools=protected`.

## The request

- **The srtoken.** By default the URL is used as given: a URL without `srtoken` reaches the SR without one, so
  a strict SR answers 498. Other choices mint a token now with the deployed bff-go: `fresh`, `unknown_key`,
  `tampered`, `expired`, `other_ip`, `other_path`, `absent`. A minted token replaces the URL's own.
- **The entry.** `sr`, `legacy-sr`, `proxylegacy-sr`, or `dns_failover`: the SR is down, Route 53 answers the SR
  hostname with the CloudFront edge, and no SID is issued.
- **Viewer 2.** A run can be replayed by a second viewer, `delay` seconds later, from its own address
  (`127.0.2.2`, a loopback alias in another /24) and with another query. Each cache layer then shows HIT or MISS
  and the key parts that differ. This finds three things: a leak (viewer 2 gets viewer 1's manifest and SID), a
  fragmented key (every viewer misses), and a TTL that is too long or too short.

## What it shows

- **The topology, read from the bundle.** The skeleton is fixed: player → Stream Router → edges → middle → origin.
  The variable parts come from the files. A tenant name is never used.
- **The verdict:** the status, the reason, the deciding step with its source, the SID scope and the SR decision.
- **Fidelity flags:** `substituted` (an edge ran in place of another), `warning`, `what-if` (values that are not
  deployed), `info` (the stub origin).
- **The inspector.** Click a node, or use ← →, to read each step: the request, the decision, the token claims,
  the cache key and TTL, what goes to the origin, the response.
- **The playback tree:** the renditions of a master, then the init, first and last segment of each.
- **Compare.** The same request on A and B, each a base or a custom profile. The page marks what changes.

## The Oracle page

http://127.0.0.1:7690/rules.html (the "rules" link of the header) explains the matrix Oracle, top to bottom:

- **How it decides:** hop by hop, exactly one rule holds; the first rule that is not a pass gives the answer.
- **The rules:** each one with its meaning, its formula over the facts and predicates, and the expectation.
  Example: R-SR-1 holds when `sr_mode = strict ∧ ¬srtoken_present` ⇒ refused, 498. Under each rule, the
  exact condition lists, value by value, every case where it holds.
- **The predicates, the post-conditions, the facts** (meaning, values, which Axis or base config sets each one).
- **The Axes:** definition, the Values with their meaning, and how the Oracle reads each one.
- **How a run executes today:** the sessions, the cached artefacts, one Tracer, the restarts.

The data is computed from the Oracle code (`tiktok/matrix/ruletable.py`, `/api/rules`). Two tests keep the text true: each
formula, translated to Python, must give the same answer as its rule's code on random facts; the exact conditions
must match the code too.

## The command (agents: add `--json`)

```
tiktok explore https://sr-m6web.live.staging.6cloud.fr/out/v1/6play/6play-6ter/cmaf_q2hyb21h/dash-short-hd.mpd --json
tiktok explore /out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8 --profile m6web-staging-live --token fresh --expect 200
tiktok explore /out/v1/6play/6play-fast9/cmaf_cenc00/dash-short-hd.mpd --profile m6web-prod-live --aspect pools=protected --save "m6web prod live · protected 100 %"
tiktok explore /out/v1/6play/6play-fast9/cmaf_cenc00/dash-short-hd.mpd --custom "m6web prod live · protected 100 %" --compare --with m6web-prod-live
```

| Option | Effect |
|---|---|
| `--profile BASE` | The base. By default, the base whose hosts include the URL host. A URL of another deployment is refused. |
| `--custom NAME` | A saved custom profile. `--save NAME` saves the base and the What-If of this command. |
| `--token RECIPE` | `asis` (default), `fresh`, `unknown_key`, `tampered`, `expired`, `other_ip`, `other_path`, `absent`. |
| `--entry E` | `sr`, `legacy-sr`, `proxylegacy-sr`, `dns_failover`. By default, the URL host decides. |
| `--aspect K=V` | A matrix aspect (repeatable). `--edge on\|off` and `--sr-mode M` are shortcuts. |
| `--overrides JSON` | Store values: `stream_router`, `fastly`, `cloudfront`, `stream_router_secrets`. |
| `--vcl F`, `--cf-function F`, `--wasm F` | Whole files that replace the deployed ones (`--wasm`: a file under `.local/`). |
| `--sr-worktree DIR`, `--cdn-worktree DIR` | Git worktrees: the SR is built from DIR, the edge function is read from DIR. |
| `--fastly-version N` | The nominal Fastly edge runs version N (Fastly read only). |
| `--origin-fault 503[:MS]` | The stub origin answers this status, after MS milliseconds. |
| `--expect CODE` | A check: `proven` or `refuted`, exit code 0 or 1. |
| `--lane fastly\|cloudfront`, `--origin real`, `--segment PATH` | As before. |
| `--compare [--with BASE\|custom:NAME]` | A is `--with` (default: the base without What-If), B is this setup. |

The Yospace family, before and after stream-router #123. First save the canary side as a custom profile (A),
then run the same setup with the fixed artifacts (B) against it:

```
A=.local/yospace-scope2
U='/csm/extlive/rtlnlprd01,videoland-rtl7-dash-mpv2-proxy.mpd?yo.br=false&yo.av=3&yo.up=https%3A%2F%2Fph.com%2Fout%2Fv1%2Fvideoland%2Fvideoland-rtl7%2Fcmaf_cenc00_scte%2F'
tiktok explore "$U" --profile rtlnl-prod-live --aspect pools=protected --edge on --token fresh --save "rtlnl canary"
tiktok explore "$U" --profile rtlnl-prod-live --aspect pools=protected --edge on --token fresh --lane cloudfront \
  --wasm $A/after.wasm --vcl $A/candidate.vcl --cf-function $A/edge-function.js --compare --with "custom:rtlnl canary"
```

Expected result: the manifest is 302 on both sides, and the probe `yo.up · videoland-rtl7` changes from 403 to 200.

## Limits

- **A child carries its path only.** The Tracer's `segment` input is a bare path, so a child URL's query is not
  replayed, and the tree says so. This is why a Yospace session is probed through `yo.up`.
- **Origin Shield is not modelled.** It is drawn from the snapshots.
- **The S3 behind USP is inferred.** No snapshot shows it.
- **One SID per run.** Each child is traced again from the Stream Router, under a fresh SID with the same claims.
- **The clock is the real one.** Viceroy, falco and cf-simulate use the system time. Only the tokens tiktok mints
  can be shifted (`--token expired`, the `sid_exp` fault).
- **The viewer is in FR, AS 3215.** Its country and ASN come from a fixture. To test a geo rule, move the edge
  lists around the viewer (the `geo` aspect).
- **A Lambda@Edge version and a CloudFront function stage** cannot be rolled back. Only a Fastly version can.

## Tests

```
.local/scenario-venv/bin/python -m unittest tests.explorer.test_explorer
```

## Files

| File (under `tiktok/explorer/`) | Role |
|---|---|
| `topology.py` | Builds the graph of a profile from its bundle. |
| `static/rules.*` | The Oracle rules page; its data is `tiktok/matrix/ruletable.py`. |
| `verdict.py` | Reads a trace: the status, the deciding step, the path and the fidelity flags. |
| `playback.py` | Picks the children worth tracing from a manifest body. |
| `engines.py` | Runs private Tracer engines, one per configuration (`scenario.Session`). |
| `core.py` | Runs a request on a setup, compares two setups, replays viewer 2 and matrix vectors. |
| `whatif.py` | Turns a setup into engine artifacts and Tracer overrides; the srtoken recipes; the base config for the editor. |
| `setups.py` | The custom profiles (`.local/explorer/custom/`). |
| `server.py` | The HTTP server for the UI. |
| `cli.py` | `tiktok explore`. |
| `static/` | The UI: vanilla JS, no build step. |
