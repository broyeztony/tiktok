# tiktok trace — design

A local web debugger for "what happens to a request" across the live delivery chain. You type a
manifest path. The tool runs the real chain on this machine and records a snapshot of the request
at every stage. You then scrub through the recording, forward and backward:

```
player → Stream Router → edge (Fastly | CloudFront) → middle CloudFront → origin shield / packager
```

This page is the step-by-step debugger of one engine. Launch it with `tiktok trace --start` (default
http://127.0.0.1:7691), stop it with `tiktok trace --stop`. The usual UI is the Explorer (`tiktok explore --start`, :7690).

## Decisions

| Topic | Decision |
|---|---|
| Purpose | Trace one request through the chain and show what is activated at each step (behavior, snippet, policy, cache key, store reads) and what happens to each query parameter. Topology is the backdrop. |
| Audience | The CDN / video infra team. |
| Scope | Live and VoD, CloudFront and Fastly, rtlmutu-staging first. Built so other tenants and envs can plug in later. |
| Engine | tiktok's: the BFF minter, Stream Router under Viceroy, `falco simulate` on the generated VCL, `cf-simulate.js` on both CloudFront distributions (one engine, `cf-engine.js`, two snapshots): behaviors, policies, origin groups, CloudFront Functions and Lambda@Edge on every event. |
| Deployed mode | Built from the API snapshots tiktok already pulls (active VCL, published function, KVS, edge and middle behaviors and policies, Lambda@Edge code), not from Terraform state. |
| Branch mode | The changed cdn-video VCL snippets (`vcl-candidate.py`), a local `edge-function.js` build, and the Lambda@Edge code. Behaviors and policies come from a plan JSON when you provide one. Slice 3. |
| Input | The manifest path, plus extra query parameters. The srtoken is minted by tiktok, and the viewer IP is the harness's client address. |
| Granularity | Hops, then stages: VCL subroutines, plus one stage per snippet through falco `@process` markers. Statement-level stepping is out of scope for now. |
| Recording | Run the whole chain once, record a snapshot per step, then scrub forward and backward. |
| Edge choice | Follow Stream Router's pick. The other edge is a ghost branch you can open ("what if"). |
| Origin | A stub by default (echoes what it received). The real staging origin is an option. |
| Cache | A trace is one viewer: CloudFront and the middle start cold, falco keeps its own cache for the TTL (a trace within it is noted). "Replay as a second viewer" compares a second trace's cache keys and TTLs with the first's, cache by cache. |
| Stores | The panel overrides the edge stores: CloudFront KVS (per request) and Fastly dictionaries (falco restarted on a rewritten VCL). Stream Router's config store keeps tiktok's `--overlay`. Key material is listed by key only. |
| Secrets | Removed when the trace is recorded: the SID and srtoken become placeholders, store reads list keys only, and key material never reaches the browser. |
| Stack | Python stdlib server next to tiktok, vanilla JS front end, no build step. |
| Layout | Left: an SVG graph whose active node and part light up, with a packet moving along the edges. Middle: the step track with query lanes aligned under it. Right: the environment box with diffs and source links. |

## How a trace is recorded

1. **Mint**: an srtoken bound to the path and client address (`e2e_test.mint_srtoken`).
2. **Stream Router**: `GET {path}?srtoken=…` against Viceroy. This gives the decision header, the 302 and the SID in the path.
3. **Fastly**: falco runs an *instrumented copy* of the generated VCL, with the same line numbers:
   - each `# Snippet NAME : prio` line becomes `# @process snippet:NAME`, so falco records a request
     snapshot at the start of every snippet;
   - each `set req.hash += X;` also appends `X` to `req.http.X-Tiktok-Hash`, so the exact cache key is visible;
   - in stub mode, backends point at the local stub origin, which records what the middle would receive.
4. **CloudFront, edge and middle**: one engine, `cf-engine.js` behind `cf-simulate.js`, runs each
   distribution from its snapshot in CloudFront's order: behavior match, viewer-request (function or
   Lambda@Edge, which may answer, rewrite or move the origin), cache key, origin request (cache and
   origin request policies, origin group, custom headers, Host), origin-request Lambda@Edge, origin
   fetch with group failover, origin-response, viewer-response. In stub mode the edge's origin is the
   middle simulator and the middle's is the stub, which answers realistic HLS and DASH manifests (and
   Yospace under `/csm/`), so a rewrite shows as a body diff. Each simulator keeps its full traces
   (`/__cf-simulate/traces`), which `recorder.distribution_steps()` turns into steps, the same way for
   both hops. In real mode the real middle answers and its steps are predicted by the middle
   simulator in trace mode. Secret custom headers never leave the snapshot: a redirected origin gets
   a placeholder. An overlay (`--edge-overlay`, `--middle-overlay`) patches a snapshot with what is
   not deployed yet.
6. **Second viewer**: each trace lists the caches it met (Fastly or CloudFront edge, then the middle)
   with key, digest and TTL: falco's `beresp.ttl` (mirrored into a header at each `vcl_fetch`
   return), CloudFront's from the policy TTLs and the upstream `Cache-Control`. A replay traces viewer
   2 and walks the caches: the first fresh entry under the same key serves it. A hit for another
   query is flagged: viewer 2 gets viewer 1's response.
7. **Normalise**: `recorder.py` turns the raw outputs into hops → steps → environment snapshots. That
   module is unit-tested and has no I/O.

## Proposed next priority: viewer context for incident investigation

Help engineers reproduce a specific failing request. Example: playback fails on an iPhone over
Orange mobile in France but works on a laptop. An editable **Viewer** panel should let the engineer
describe the request context, save it as a preset and compare traces after changing one input.

| Context | Inputs |
|---|---|
| Network | Viewer IP, country and ASN. |
| Client | User-Agent and relevant request headers; device presets populate these editable fields. |
| Session | Account/device claims used when issuing the session tokens. |

Apply the selected context consistently to the minter, Stream Router and both simulated CDNs.
For example, selecting France must not leave CloudFront seeing `FR` while Fastly sees `unknown`.
Show the effective values at each hop, distinguish supplied values from inferred ones, and flag
unsupported simulator inputs rather than silently claiming to reproduce them. Use simulator
controls for trusted client metadata; a viewer-supplied header is not equivalent to CDN geolocation.

Changing the viewer issues a **fresh session by default**. An explicit **reuse original SID** option
keeps the same SID while changing the request context, for investigating token replay or a network
change during playback. Label the selected mode in the trace. For example, replay the same SID after
switching from home Wi-Fi to mobile data and inspect which checks use the new IP.

Include viewer context, session mode and preset values in trace export/import, with tokens and
credentials redacted and explicit handling of sensitive IP/account/device identifiers. A shared
trace should disclose any redaction that prevents exact reproduction.

An iPhone preset reproduces request characteristics, not Safari, DRM, player behaviour or the
device's networking stack. Results remain simulation evidence: “this context reproduces a 403
locally” does not establish the production incident's cause. This workflow requires no AI;
explanations should point to the recorded rule, input and outcome.

## Slices

1. **v1** (done): deployed mode, stub or real origin, cold cache, edge hops plus what the middle receives.
2. **Middle CloudFront** (done): behaviors and policies from a middle snapshot, with the Lambda@Edge rewriter run in Node. Also the store override panel and "replay as a second viewer".
   Both CloudFront hops now run the same engine, with every event and snapshot overlays.
3. **Branch overlay**: detected from a cdn-video checkout, with each part toggleable.
4. **Real-origin probe**: predicted and observed responses side by side.
5. **Trace export and import.**
6. **Stream Router stage trace**: test env only, in a Go PR of its own.
7. **VoD and other tenants**: v1 traces live rtlmutu-staging only (that is the chain tiktok
   replays). VoD needs its own snapshots (VoD Fastly service, `/<customer>/*` CloudFront behavior).
