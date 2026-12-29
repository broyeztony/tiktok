# Canary of the protected edges, videoland prod Live

> **Goal:** send a gradual share of the videoland prod Live traffic to the protected edges. First the edges do not check the SID, then they check it.
> Last, the SR checks the srtoken of each viewer (`strict`, phase 7): no SID without a valid srtoken, and the edges can ban an account or a device.
> The canary covers the normal devices (`sr.*`, pool `hosts`) and the legacy devices (`legacy-sr.*` and `proxylegacy-sr.*`, pool `legacyHosts`).
> Each phase ends with a pass criterion. The commands are in the Appendix.
> Written 2026-11-23, merged with the full French plan 2026-11-26 (old copy: cdn-video `.knowledge/archive/plan-canary-protected-edges-videoland-prod-fr.md`, local only).
> Updated 2026-11-26: the legacy edges are in scope (`protected-legacy-edge-cf`, `protected-legacy-edge-fastly`). Staging rehearsal: cdn-video `.knowledge/ROLLOUT/plan-canary-protected-edges-videoland-staging.md` (local only).
> Updated 2026-11-30: the prod `default` route now uses the query param set `srtoken`: it removes `?srtoken=` from the Location. The 2 test routes of phase 2 use it too (A.3).
> **Date:** phases 0 to 5 on Tuesday 2026-12-01, 09:00 to 18:00 (see "Tuesday schedule"). The maintenance schedule moved the start from Monday 2026-11-30. Phase 6 starts after 24 h of phase 5.
> Phase 7 has its own day: after 24 h of phase 6 at 100 %, and only when the BFF sends a srtoken to each player.
> Prerequisites: `60_cloudfront`, `60_fastly`, `61_edge`, `10_secrets` and `65_sync` are applied from #290. #336 is merged.
> **At the first failure: stop, then do the rollback of the phase.**

## Roadmap

![Roadmap of the canary: for each phase, the traffic, the SID, the check, the risk, what it proves and its rollback](roadmap-canary-videoland-prod.svg)

Each phase moves one control and proves one thing. The details are in "Phases"; the commands are in the Appendix ("Command glossary" explains each one).

## Open questions

1. **srtoken mode** (decided 2026-11-27: phase 7 sets `strict`, after phase 6). Phases 0 to 6 keep `tokensConfig.mode = disabled`: the prod BFF makes no srtoken yet (R2).
   The tiktok note `rollout-strict` (team, 2026-11-25) says the rollout is `strict`: the SR always gets a valid srtoken and checks it.
   **The pipeline is secure only in `strict`.** In `disabled` and in `optional`, a request with no srtoken gets a valid SID. Example: a script that replays a channel URL with no token gets `/<SID>/out/v1/…`, and the protected edge serves it.
   `tokensConfig` is one per service (note `sr-tokens-global`): the mode applies to 100 % of the viewers, not only to the 1 % on the protected edges.
   What the SR answers in each mode (`validateAuth`, `stream-router/src/streamrouter/auth.go`; each rejection is a 498, `handler.go`):

   | Request | `disabled` | `optional` | `strict` |
   |---|---|---|---|
   | Valid srtoken | 302 (SID only on a protected edge) | 302 (SID only on a protected edge) | 302 (SID only on a protected edge) |
   | Bad srtoken (expired, other subnet, other path, bad signature) | 302: the token is not read | **498**, on 100 % of the viewers | **498**, on 100 % of the viewers |
   | No srtoken | 302, valid SID on a protected edge | 302, valid SID on a protected edge | **498**, on 100 % of the viewers |

   `optional` is not a safe step between `disabled` and `strict`. A bad srtoken already gets the 498 of `strict`, and a missing srtoken still gets a valid SID: the risk of `strict`, with no protection.
   The only use of `optional` is a measurement: it shows the 498 rate on the srtokens the players send, before `strict` also refuses the players with no srtoken. Do it only if that measurement is necessary, and for a short time.
   `strict` is a change for 100 % of the viewers, so this canary (1 % of the edges) cannot test it. That is why it is a separate phase (7), after phase 6.
2. **No eligible key.** If a second key rotation starts before the `activateAt` of the first, no key is eligible. The SR then signs with `keyRefs[0]` = the new v1, which the edges do not hold yet (`selectSigningKeyRef`, `sid.go`).
   Example: tiktok matrix run 2026-11-25 17:56, Base 8, rotation `none_eligible`: 98 rows, `middle:200` expected, `403` observed on both edges.
   Team decision pending: sign with the highest synced key, or send no SID. Until then: no manual rotation during the canary (A.1 checks the schedule).
3. **Phase 7 prerequisites (answer before phase 7a).**
   - The BFF sends a valid srtoken to each player: web, apps, TV, and the legacy devices. A player with no srtoken gets a 498 in `strict`.
   - The `frontauth` entry of the SR secret store holds the HS512 key of the BFF, **base64-encoded**. The SR skips a key that does not decode (`resolveHMACKeys`, `auth.go:128`). Then each srtoken is refused: 498 on 100 % of the viewers.
   - The `proxy_token` of `proxylegacy-sr` is equal to the SR secret (checked 2026-11-30, see "Not verified"). Else the SR sees the proxy IP, the `geo.ip` subnet check fails, and each no-HTTPS legacy viewer gets a 498. Phase 7b tests it.
   - The team sets the 498 stop threshold (proposed below).

## Mental model

A viewer asks the Stream Router (SR) for a channel. The SR answers with a 302 to one edge.
If that edge is protected, the SR puts a SID in the path. The edge checks the SID or not, then it always removes the SID from the path before the middle.

```
normal device ──> sr.*              ──302──> protected-edge-{cf,fastly}         ──> middle ──> origin
legacy device ──> legacy-sr.*       ──302──> protected-legacy-edge-{cf,fastly}  ──> middle ──> origin
no HTTPS      ──> proxylegacy-sr.*  ──> legacy-sr.*  (Fastly VCL proxy)
                  │  /<SID>/out/v1/…   │
                  │                    └─ token_config.enabled = true  : checks the SID (no SID or bad SID -> 403), then removes it, serves
                  │                       token_config.enabled = false : removes the SID, serves
                  └─ weights of the pool default: hosts (sr.*) and legacyHosts (legacy-sr.*)
```

The rollout moves 4 independent controls, one at a time:

| Control | Where | Speed of a change |
|---|---|---|
| The SR sends a SID to the protected edges | SR config (`sidConfig`, `cdnHosts`) | slow: a change in Video Tools, then "Déployer sur Fastly" |
| The share of viewers on the protected edges | weights of the pool `default`: `hosts` **and** `legacyHosts` | slow: same path |
| The protected edges check the SID | `token_config.enabled`: 1 CloudFront KVS (shared by the 2 CloudFront edges) and 2 Fastly dictionaries | fast: minutes |
| The SR checks the srtoken (phase 7) | `tokensConfig.mode` in `cfg:live`: one per service, so 100 % of the viewers | slow: Video Tools, and no fast rollback |

Example: in phase 4, 1 viewer in 100 goes to a protected edge and gets a SID, but the edge does not check it.
A legacy device gets the same 1 % on the protected-legacy edges.
If the players fail on a path with a SID, the problem shows here, with no 403 risk.
In phase 5, only the edge switch changes. If the 403 rate goes up, set it to `false` again: back to phase 4 in minutes.

## How it works (details)

- **Edge choice:** the SR uses a rendezvous hash on `client IP + path` (`generateSeed`, `stream-router/src/streamrouter/resolve.go`).
  A viewer stays on the same edge for one channel. `?random_seed=true` gives a new seed per request (A.5 uses it to measure the share).
- **Legacy devices:** `legacy-sr.*` is a hostname of the same SR. If the host contains `legacy-`, the SR picks from `legacyHosts` (`IsLegacyHost`, `parse_request.go:119`; `resolve.go:28`).
  Example: a pool with `legacyHosts: []` gives no edge to a legacy device. So each pool in this plan has both lists.
- **Legacy client IP:** devices with no HTTPS go through `proxylegacy-sr.*` (Fastly VCL `GeiGyYQxtiCqnqYAlcFyJM`, snippet `sr-client-ip`). It sends the viewer IP in `X-SR-Client-IP`.
  The SR uses that IP only if `X-SR-Proxy-Token` is equal to its `proxy_token` secret (`client_ip.go`). Else the hash sees the IP of the proxy.
- **SID per host:** the SR signs a SID only if the chosen `cdnHost` has `sid=<sidConfig>`.
  If this `sidConfig` is not in the same store, the SR sends the 302 **with no SID and no error** (`ToEntity`, `fastly_configstore.go`; `handleSid`, `sid.go`). This is the main trap of phase 2.
- **One CloudFront switch, two Fastly switches:** `protected-legacy-edge-cf` uses the function and the KVS of `protected-edge-cf` (`61_edge/protected-edge.tf`).
  So one `cftoken` write changes the 2 CloudFront edges. Each Fastly service has its own `token_config` dictionary: `fdictset $FS` and `fdictset $FL`.
  `edgetoken true|false` does the 3 writes in one command.
- **Check off:** if `token_config.enabled` is not `true`, the edges remove the SID from the path and serve (`edge-function-protected.js:136`, `jwt_recv.vcl:14-17`). A request with or without a SID gets the same answer.
- **No "observe" mode:** with the check off, the edge does not log what it would refuse (`DEBUG` is off for `/out/v1/`). Only the test of phase 3b proves that the SIDs are valid.
- **Fallback:** an SR failure (302 fallback, DNS switch of `sr.*`) sends viewers to the **normal** edges (`legacy-sr.*` to `legacy-edge-cf`). The failure stays open.
- **srtoken, phases 0 to 6:** `tokensConfig.mode` stays `disabled`. The SR does not read the srtoken (`validateAuth` returns at once, `auth.go:194`).
  The SID still goes out, with `"accountid": ""` and `"deviceid": ""`.
- **What `strict` adds (phase 7).** At the SR: no SID without a valid srtoken. The SR checks its signature, `exp`, `r_hash` (= the path) and `geo.ip` (= the viewer /24 subnet) (`auth_bff.go`).
  At the edges: the SR copies `accountid`, `deviceid` and `auth_method` from the srtoken into the SID (`handleSid`, `sid.go`). The edges use `accountid` and `deviceid` only for the bans `bl_acct` and `bl_dev` (`edge-function-protected.js:110-117`, `jwt_recv.vcl:88-117`).
  Example: in `disabled`, a ban of account `A` in `bl_acct` does nothing: the SID has no `accountid`, so the edge does not look it up.
  The other checks of the edges do not change: signature, `exp`, `bl_tok` and `scope`. No edge reads `ip` or `auth_method`.
- **`strict` with no source checks nothing:** if `tokensConfig.sources` is empty, the SR skips the check (`auth.go:198`). Only a request with no srtoken that gets a 498 proves that `strict` is active (A.9).

## Phases

"The 4 edges" = `protected-edge-cf`, `protected-edge-fastly`, `protected-legacy-edge-cf`, `protected-legacy-edge-fastly`.

| Phase | What changes | Traffic on protected edges | SR sends a SID | Edges check the SID | Pass criterion |
|---|---|---|---|---|---|
| 0. Prerequisites | nothing (read only): keys, locks, metrics, stop thresholds | 0 % | no | (current state) | keys on the 4 edges and in the SR store, thresholds written, Video Tools delay known |
| 1. Check off | `token_config.enabled=false` on the 4 edges (1 KVS + 2 dictionaries) | 0 % | no | **no** | the 4 edges serve a channel without SID (200) |
| 2. SR config, test route | `sidConfig` + 2 test routes `?platform=canary-cf` / `canary-fastly` (query param set `srtoken`, as `default`), each pool with `hosts` and `legacyHosts` | 0 % (test only) | yes, to protected edges only | no | `default` unchanged; on `sr`, `legacy-sr` and `proxylegacy-sr` the test routes give a SID |
| 3a. Test, check off | play HLS, DASH, Yospace, 3 device types, 1 legacy device | 0 % | yes | no | all plays as on the normal edges |
| 3b. Test, check on | switch on, test the 4 edges, switch off again | 0 % | yes | yes, then no | valid SID 200, no SID 403, bad SID 403, `exp - iat = 28800`, on the 4 edges |
| 4. Canary, check off | add the 2 protected hosts to `default.hosts` and to `default.legacyHosts` (weight 1); the normal hosts go to 99 | **1 %** | yes | no | 1 h: about 1 % share on each list, same 4xx/5xx as normal edges, 0 `sid_*` error |
| 5. Canary, check on | `token_config.enabled=true` on the 4 edges | 1 % | yes | **yes** | 1 h on Tuesday, then 24 h: 403 rate under the threshold, no support complaint |
| 6. Ramp-up | weights only, both lists: 5 → 25 → 50 → 100 % | 5 → 100 % | yes | yes | same as phase 5, 24 h per step |
| 7a. srtoken source | `tokensConfig.sources` gets the `bff` source; `mode` stays `disabled` | 100 % | yes | yes | `srcfg` shows the source; `srtest` gives the same answers as before |
| 7b. Measure (`optional`) | `mode=optional`, 1 h | 100 % | yes | yes | 498 rate under the threshold; with `SRTOKEN`, the 9 `srtest` lines give 302 (`proxylegacy-sr` included) |
| 7c. `strict` | `mode=strict` | 100 % | yes, with `accountid` and `deviceid` | yes | 1 h, then 24 h: 498 rate under the threshold; no srtoken = 498; `sidtest` shows the `accountid` and `deviceid` of the srtoken in the SID claims |

Proposed stop threshold (team to confirm): the 403 rate of a protected edge is more than 0.5 point above its normal edge for 15 min.
Measure this rate on the viewer requests only (`/out/v1/` and `/csm/`). Scanners send `/.env`, `/mcp`, `/swagger…` to each new hostname, and the edge refuses them.
Example: on 2026-11-30 (phase 4, 1 %), CloudWatch gave 63 % 4xx on `protected-edge-cf`, from 260 requests. The access logs showed 0 viewer error. The Canary screen uses the access logs for this rate, about 15 min late (note `canary-scanner-noise`).
Compare each pair: `protected-edge-*` with `edge-*`, and `protected-legacy-edge-*` with `legacy-edge-*`.
The legacy traffic is small. Example: 2 × 403 on 100 requests is 2 %, but it is not a signal. Judge a legacy pair on 1 h of data.
Proposed stop threshold of phase 7 (team to confirm): more than 0.5 % of the SR requests get a 498 (New Relic, code `auth_rejected`) for 15 min.
The 7b measurement gives the normal rate of bad srtokens. Set the threshold of 7c above it.

## Tuesday schedule (2026-12-01)

Before Tuesday (Monday 2026-11-30 at the latest):
- Merge #336.
- Get the answer to Open question 2: it blocks phase 2. Open question 3 blocks phase 7a, not Tuesday.
- Do phases 1 to 5 on `rtlnl-staging` (`plan-canary-protected-edges-videoland-staging.md`). In staging, S0 first creates the protected-legacy edges: they do not exist yet.
  No SR routes to a videoland protected edge yet, staging included (rtlde and m6web do).
- Measure the real delay of a Video Tools change (staging S.3 measures it). It is the delay of phase 2, phase 4 and of a rollback by weights.
- Tell the team about the apply freeze (see Rules).

On Tuesday, do the phases in this order. Go to the next phase only when the pass criterion is true.
The clock times suppose a Video Tools delay of 30 min at most.
At 16:00 the deployment freeze starts, until the next day: start no phase after 15:30.

| Phase | Minimum time | Planned start | Latest start |
|---|---|---|---|
| 0 | 15 min | 09:00 | |
| 1 | 10 min | 09:15 | |
| 2 | Video Tools delay + 15 min | 09:30 | 12:00 |
| 3a, 3b | 45 min | 10:15 | 13:00 |
| 4 | Video Tools delay + 1 h | 11:00 | 14:00 |
| 5 | 1 h, then until 18:00 | 14:00 | 15:30 |

If phase 5 cannot start by 15:30, stop at phase 4: it has no 403 risk. Then do phase 5 on the next working day, before 15:30.
Example: phase 2 fails at 10:00 and the fix takes until 12:30. Then phase 2 misses its latest start: stay at phase 1 (no traffic change) for the day.
At 18:00, phase 5 stays on. Watch it for 24 h (A.5), then start phase 6 (Wednesday 2026-12-02, 14:00 at the earliest).
Before 18:00, give A.2 (check off) to the on-call engineer: the evening peak comes after the team leaves.

### Phase 7 day

Do phase 7 on a weekday with no large live event, after 24 h of phase 6 at 100 %.
Start 7b before 11:00 and 7c before 14:00. The rollback of `strict` is a Video Tools change for 100 % of the viewers: each minute of a bad `strict` is a 498 for each player with no valid srtoken.
7a can be done on the day before: it changes nothing for the viewers.

### Phase notes

- **Phase 2:** `?platform=` is public. The risk is low: this parameter leads to the strictest path, not to a bypass.
- **Phase 3a:** test one legacy device (TLS 1.0, or plain HTTP through `proxylegacy-sr`) with `?platform=canary-cf` and `?platform=canary-fastly`.
- **Phase 4** proves that the SID goes out, that the edge removes it, and that the players accept a path with a SID.
  It does not prove that the SIDs are valid (no observe mode): phase 3b does.
  A day without the evening peak gives fewer viewers. Example: 20 000 viewers give about 200 on the protected edges. The 24 h watch of phase 5 covers the peak.
- **Phase 5:** watch the 403 rate during the first hour, then for 24 h at least. If possible, include one session of more than 8 h (the SID TTL).
- **Phase 7:** do 7b, even if it is short. It is the only test of the `frontauth` key and of the `proxylegacy-sr` subnet before `strict`.
  In 7b, a bad srtoken already gets a 498, but a player with no srtoken still plays. Example: if `frontauth` is not base64, 7b shows a high 498 rate. Set `mode=disabled` again before 7c.
- **After phase 7** (out of this plan): the VoD (#318), then the removal of the normal and legacy edges (blue-green).

## Rules

- **Apply freeze:** from phase 1 to the end of phase 7, no apply of these videoland prod layers, from any branch:
  - `20_stores` (stream-router): it writes the 6 SR keys again from the Média Référence export, and so it changes the canary weights, routes and `tokensConfig`.
  - `10_secrets` (stream-router): it writes `frontauth` and `proxy_token`. In phase 7, a changed `frontauth` gives a 498 to 100 % of the viewers.
  - `10_secrets` and `65_sync` (cdn-video): they change the SID keys. If an edge does not have the signing key and the check is on, the viewers get a 403.
  The other layers (`60_cloudfront`, `60_fastly`, `61_edge`, …) can be applied: an apply no longer writes `token_config`.
  #336 seeds the CloudFront KVS once (`enabled: false`), and the Fastly dictionary has `manage_items = false` (`modules/fastly-service/services.tf:264`).
  After an apply of `60_cloudfront` or `60_fastly`, run `kvscheck $WS` and `fastlycheck $FS $FL`. The values must be those of the current phase.
- **SR config:** change it in Video Tools, then "Déployer sur Fastly". This path is slow. The fast rollback is on the edge side: `token_config.enabled`.
  Phase 7 has no fast rollback: `tokensConfig.mode` is in the SR config.
- **Both pool lists:** each weight change in `default` goes to `hosts` and to `legacyHosts`, with the same numbers.
- **KVS writes** need `techleadvideo`: `techvideo` has no `cloudfront-keyvaluestore:PutKey`. `cftoken` (so `edgetoken`) uses `AWS_CONFIG_FILE=$CFCONF` (`~/.aws/config-techlead`) for its own calls only.
- **No manual SID key rotation** during the canary (Open question 2).

## Rollback

| Problem | Action | Delay |
|---|---|---|
| Too many 403 (phase 5, 6) | `token_config.enabled=false` on the 4 edges | minutes |
| Playback broken with check off (phase 4) | weight of the 4 protected hosts to 0 (`hosts` and `legacyHosts`) | Video Tools delay |
| Bad test route (phase 2) | remove the `canary-*` rules from `matchOrder` | Video Tools delay |
| Too many 498 (phase 7b, 7c) | `tokensConfig.mode=disabled` | Video Tools delay, for 100 % of the viewers |

## Terms

| Term | Meaning |
|---|---|
| SR (Stream Router) | Fastly Compute service. It picks the edge and answers a 302. `https://sr.live.videoland.bedrock.tech` |
| `legacy-sr` / `proxylegacy-sr` | `legacy-sr.live.videoland.bedrock.tech`: same SR, TLS 1.0+, uses `legacyHosts`. `proxylegacy-sr.live.videoland.bedrock.tech`: Fastly VCL for plain HTTP, backend `legacy-sr`. |
| edge (normal) | `edge-cf` / `edge-fastly`: serves without SID check. Removed after the canary (blue-green). |
| legacy edge (normal) | `legacy-edge-cf` / `legacy-edge-fastly`: the normal edges for legacy devices (TLS 1.0, HTTP). Removed after the canary. |
| protected edge | `protected-edge-cf` (CloudFront `EY2OTYIDH470V`) and `protected-edge-fastly` (Fastly `hnWkqnneV00uPFACz5OMz4`): can check the SID. |
| protected-legacy edge | `protected-legacy-edge-cf` (CloudFront `E70483T8RODWM`, same function and KVS as `protected-edge-cf`) and `protected-legacy-edge-fastly` (Fastly `Fbb3tSkijebQm5kT6wFNCa`, own dictionaries). |
| SID | JWT (HS256) that the SR signs and puts in the path: `/<SID>/out/v1/…`. TTL 8 h (`ttl: 28800`). |
| `sidConfig` | SR config of the SID: format, algo, `keyRefs`, TTL. Here `sid-protected`. |
| `keyRefs` | the SR keys that can sign: `sid_key_bedrock_v1` (newest), `sid_key_bedrock_v2` (previous). The SR signs with v1 once it is synced and active, else with v2. |
| `cdnHost` | one edge in the SR config. With `sid: "sid-protected"`, the SR signs a SID for it. Without `sid`, no SID. |
| `cdnPool` / weight | a set of `cdnHosts` with weights: `hosts` for `sr.*`, `legacyHosts` for `legacy-sr.*`. The SR picks one host by a rendezvous hash on (client IP, path). |
| 1 % | 1 % of the (IP, channel) pairs, not of the requests: one viewer stays on the same edge for one channel. |
| `token_config.enabled` | the edge switch. CloudFront: key in the KVS (one for the 2 CloudFront edges). Fastly: item of the `token_config` dictionary (one per service). Not `true` = no check. |
| KVS | CloudFront KeyValueStore `cdn-video-live-middle-videoland-protected-edge-kvs-prod`. A write needs `techleadvideo` (`techvideo` cannot): `cftoken` uses `$CFCONF`. |
| `?platform=` | query parameter. `canary-cf` / `canary-fastly` force the matching protected edge (protected-legacy edge on `legacy-sr`). Public, but it leads to the strictest path. |
| query param set | an entry of `cfg:live.queryParamSets`, named by a route (`"queryParamSet": "<name>"`). It changes the query of the Location only: an empty value removes the parameter (`resolveQueryParamSet`, `resolve.go:151`). Here `srtoken`: `{"srtoken": ""}`. The SR reads the srtoken from the viewer request, before this change (`auth.go:39`). A route that names a set that is not in `cfg:live` fails (`invalid_query_param_set`). |
| `matchOrder` | order of the SR routing rules. The `canary-*` rules come before `default`. |
| Video Tools / Média Référence | Video Tools is the UI over Média Référence, the source of the SR config. Its button "Déployer sur Fastly" writes the 6 SR keys (`cfg`, `cfg:live`, `cfg:cdnHosts`, `cfg:urlFormats`, `map:live`, `routing:live`) to the config store `stream_router_rtlnl_prod_live_config` (`3SrYGTFza8ir2vySpXNnL1`). Slow: a human change. |
| `20_stores` | stream-router Terraform layer. It creates the config stores. It is not a step of this plan. Its apply also writes the 6 keys again from the Média Référence export (`manage_entries = true`). |
| apply freeze | no apply of `20_stores` and `10_secrets` (stream-router), or of `10_secrets` and `65_sync` (cdn-video), from any branch, from phase 1 to the end of phase 7. See Rules. |
| fallback | if the SR fails (302 fallback, DNS switch of `sr.*`), viewers go to the normal edges. The failure stays open. |
| srtoken | JWT (HS512) that the BFF gives to the player, for one path and one viewer subnet. The player sends it to the SR as `?srtoken=`. Read by the SR from phase 7. |
| `tokensConfig` | SR config of the srtoken check, in `cfg:live`: `mode` (`disabled`, `optional`, `strict`) and `sources`. One per service: it applies to 100 % of the viewers. |
| 498 | the SR answer to a refused srtoken (`statusFrontAuthRejected`, `handler.go`). Logged with the code `auth_rejected`. |
| Yospace / `csm` | ad insertion. Its paths `/<SID>/csm/*` must also pass (#309, merged). |
| out of scope | VoD. |

## Not verified when written

- Video Tools accepts these keys as they are for rtlnl prod. The SR code reads them.
- The logs of the protected edges in prod (CloudFront standard logs, Fastly logging).
- The `proxy_token` of `proxylegacy-sr` is equal to the one in the SR secret store. A.1 checks only that the name exists.
  Checked 2026-11-30 (phase 2 `srtest`): the SID through `proxylegacy-sr` has the `ip` claim of the viewer, not of a Fastly POP, and it is the same as the `legacy-sr` SID. So the SR trusts the proxy: the tokens are equal. Phase 7b still tests it with a srtoken.
  If they are not equal, the legacy hash uses the proxy IP: the share stays near 1 %, but all viewers behind one proxy POP move together.
- A real legacy device plays a path with a SID (phase 3a tests it).
- The `frontauth` entry is the base64 form of the BFF key (Open question 3). No command can check it without the value: phase 7b tests it.

Checked 2026-11-25 on the live store: the `cdnHosts` `edge-cf-live`, `edge-fastly-live`, `legacy-edge-cf-live` and `legacy-edge-fastly-live` exist.
`default.legacyHosts` has `legacy-edge-cf-live` and `legacy-edge-fastly-live` at weight 1. `platformMap`, `sidConfigs` and `queryParamSets` are `{}`.
`routing:live` is `{"matchOrder":["default"],"routings":{"default":{"cdnPool":"default"}}}`.
Checked 2026-11-30 on the live store, after the change of that day: `queryParamSets` is `{"srtoken":{"srtoken":""}}`.
`routing:live` is `{"routings":{"default":{"cdnPool":"default","queryParamSet":"srtoken"}},"ruleOrder":[],"matchOrder":["default"]}`. The other values of 2026-11-25 did not change.
Public GET 2026-11-30: `sr…/hls-short-sd.m3u8?srtoken=x&foo=1` gives the Location `edge-fastly…/hls-short-sd.m3u8?foo=1`.
Checked 2026-11-26 (public GET): `sr`, `legacy-sr` and `proxylegacy-sr` give a 302 with no SID to a normal edge (`legacy-edge-*` for the 2 legacy names).
The 4 edges give 403 (check on, no SID), also `http://protected-legacy-edge-cf`. tiktok inventory 2026-11-26: the 2 Fastly edges have `enabled=true` and the 2 keys.

## Appendix: commands

Rules for this appendix:
- All the helpers are in `canary-helpers.sh`, next to this plan (`edgetoken`, `edgestate`, `soak`, `pe`, `srtest`, `sidtest`, `jwtd`, `canarystats`, …).
  A.0 loads it. It needs nothing from `~/.zshrc`. It replaces cdn-video `.knowledge/prod-helpers.sh` for this plan.
- Run the commands from `~/Documents/cdn-video`. `kvscheck` and `kvssid` read `60_cloudfront/vars/$WS.tfvars` there.
- The Fastly key goes in the environment, never on argv. The helpers take it from `$WS`: `FASTLY_API_KEY_PROD` on `*-prod`.
- "Write" marks a prod write. The KVS write (`cftoken`) runs as `techleadvideo` through `$CFCONF`, with no step of yours.
- From phase 7b, the SR checks the srtoken. Run `srtokenset <srtoken>` first: `srtest`, `sidtest`, `sharetest` and `soak` then send it.

### Command glossary

Only `edgetoken`, `fdictset` and `cftoken` write. The other commands only read. The tokens (srtoken, SID) and their claims are printed in full; the signing keys are never printed.

| Command | What it does | How to read the output |
|---|---|---|
| `mfa [profile]…` | Shows the AWS account of each profile. With no profile, it checks the 3 prod accounts and the state bucket. A last line checks the techlead session of `cftoken` (`$CFCONF`, profile `bastion-techlead`). | An account number = the session is valid. An error text = log in again. `(techlead) ok` = `cftoken` can write. `techlead session expired` = run the `saml2aws login` command it prints. |
| `locks` | Lists the Terraform locks on the prod states. | No output = OK. One line = someone is doing an apply: wait. |
| `kvssid $WS` | For each edge KVS, lists the names of the `sid_key_*` keys. | Each line must show `sid_key_bedrock_v1 sid_key_bedrock_v2`. A missing key = 403 when the check is on. |
| `fsecrets $STORE` | Lists the entry names of the SR secret store. | It must list `proxy_token` and the 2 SID keys, each with its `__meta`. |
| `fastlycheck $FS $FL` | For each Fastly edge: active version, `token_config.enabled`, geo filter, count of `jwt_keys`. | `hnWk… v12 enabled=false … jwt_keys=2 clés`. `enabled` must be the value of the phase. |
| `kvscheck $WS` | Reads `token_config.enabled` in each protected KVS. | `KVS : OK` = all `true`. `KVS : ÉCHEC : STOP` = one is not `true`. This is normal in phases 1 to 4. |
| `kvsarn` | Sets `ARN` to the shared KVS of the 2 CloudFront protected edges. | `ARN=arn:aws:cloudfront::…`. `no KVS …: STOP` = wrong profile or no session. |
| `weights [--env=prod\|staging] <pct>` | Prints `hosts` and `legacyHosts` of `cdnPools.default` for `pct` % on the protected edges: normal `100-pct`, protected `pct`. `--env=staging` uses the staging names of the normal hosts. It does not write: paste it in Video Tools. | 2 JSON arrays of 4 hosts. `usage: weights <0-100>` = bad argument. |
| `weightcheck [--env=prod\|staging] [pct]` | Reads `cfg:live` and prints the weights of `cdnPools.default` and the protected share of each list. With `pct`, it also compares them with `weights <pct>`. `--env` picks the SR config store; with no `--env`, it uses the loaded env file. | `hosts: edge-cf-live=99 … (protected 1 %)`. With `pct`: `hosts at 1 %: OK` and `legacyHosts at 1 %: OK` = live. `WRONG, expected {…}` = not deployed yet, or a typo in Video Tools. |
| `srcfg <key>` | Prints one key of the SR config store as JSON (`cfg:live`, `routing:live`, …). | Compare it with the A.1 copy (`diff`). |
| `fdictset $FS token_config enabled <v>` | **Write.** Sets the item in the dictionary of the active version. It makes no new version. | `hnWk… enabled=false` = the new value. `pas de dictionnaire …: STOP` = nothing changed. |
| `cftoken true\|false` | **Write.** Sets `enabled` in the shared KVS (the 2 CloudFront edges). It keeps the other fields. It runs as `techleadvideo` (`$CFCONF`). | A number (the item count) = written. An error = nothing written (`AccessDenied` = the role cannot write: call an `adminsys`). The ETag check refuses a write on a value that changed meanwhile. |
| `edgetoken true\|false` | **Write.** Sets `token_config.enabled` on the 4 protected edges: `fdictset $FS`, `fdictset $FL`, `cftoken`. First it checks the techlead session: if it has expired, it writes nothing. Then it does the 3 writes even if one fails, and runs `edgestate`. | `hnWk… enabled=false`, `Fbb3… enabled=false`, `cftoken false: items=N`, then the `edgestate` lines. `techlead session expired` = nothing written: log in, then run it again. `items=` with no number = the KVS write failed: run `cftoken false` again. |
| `edgestate` | Reads `token_config` of the 4 protected edges from the APIs. | `cf … {"enabled":false,…}` and 2 `fastly … enabled=false` lines. The POPs can serve the old value for about 1 min: `pe` shows what they serve. |
| `probe <url>…` | Sends a GET with no SID. It resolves the host with 8.8.8.8, not with the local DNS cache. | `host code start-of-body`. |
| `pe` | Runs `probe` on the 4 protected edges, plus `protected-legacy-edge-cf` over plain HTTP. | `403` = the check is on. `200 #EXTM3U` = the check is off. `000` = DNS or TLS failure. |
| `srtokenset [srtoken]` | Sets `SRTOKEN` (from the argument, else from a prompt), then prints it with `jwtd`. Take it from a player on your network, for the channel `$P`: the SR binds it to the path and to your /24 subnet. | The header, the claims and `expires_in_min`. `not a valid srtoken, or expired` = take a new one. |
| `jwtd [jwt]` | Decodes a JWT (default: `$SRTOKEN`): header, claims, minutes to expiry. It does not check the signature. | `{"header":{"alg":"HS512"…},"claims":{…},"expires_in_min":9}`. A negative `expires_in_min` = expired. |
| `srtest` | Sends 9 requests: `sr`, `legacy-sr` and `proxylegacy-sr`, each with no `?platform=`, then `canary-cf`, then `canary-fastly`. It adds `SRTOKEN` if it is set. | `sr.…?platform=canary-cf 302 protected-edge-cf.… SID`. Columns: code, Location host, `SID` / `no SID`. `?` = no `/out/v1/` path in the Location. |
| `sidtest` | For each protected edge: the code with a valid SID, with no SID and with a bad SID, and the SID TTL. The next line has the SID claims. | `valid=200 none=403 bad=403 ttl=28800` = OK. The claims have `"accountid":"","deviceid":""` before phase 7, and the values of the srtoken from 7c. `valid=403` = the edge does not have the signing key. `none=200` = the check is off. |
| `sharetest [n] [sr]` | Sends `n` requests with `?random_seed=true`, 10 per second, then counts the 302s per edge host. It adds `SRTOKEN` if it is set. | At 1 %: `495 edge-cf…`, `495 edge-fastly…`, `2 to 20` on the protected edges together. 0 on a protected edge = the weights are not live yet. |
| `soak <url> [s] [max%]` | Sends a GET each 0.2 s for `s` seconds (default 60) and follows the redirects: an SR URL tests the SR, then the edge. Then a verdict. One `soak` at a time (SR rate limit). | The count of each non-2xx code per host, `VERDICT: OK` if the non-2xx are `max%` (default 1) or less, else `VERDICT: PROBLEM` and `ACTION:` the rollback to do. Exit code 0 = OK, 2 = problem. |
| `canarystats [h]` | For each edge, the last `h` hours: CloudFront requests, 4xx % and 5xx %, and Fastly requests, 403 and 5xx. | Compare each protected edge with its normal edge. CloudFront `4xx%` counts all 4xx, not only 403. |

### Smoke test with plain curl

Use these after each step, before the helpers if you want to see each request. They need only A.0 (`$SR`, `$LSR`, `$DOM`, `$P`).
The Canary screen (`/canary.html`, "Smoke test") sends the same requests and copies each curl, with the SID of the edge.
From phase 7, add `&srtoken=$SRTOKEN` to each SR URL (`?srtoken=$SRTOKEN` if it has no `?`).

```bash
# the viewer path: the SR, then the edge it picks for your IP; expected: 200 and the edge URL
curl -sS -L -o /dev/null -w '%{http_code} %{url_effective}\n' "$SR$P"
# a test route (phase 2 and after); expected: 200 https://protected-edge-cf.live.videoland.bedrock.tech/<SID>/out/v1/…
curl -sS -L -o /dev/null -w '%{http_code} %{url_effective}\n' "$SR$P?platform=canary-cf"
# the same for the legacy pool; expected: 200 https://protected-legacy-edge-fastly.live.videoland.bedrock.tech/<SID>/out/v1/…
curl -sS -L -o /dev/null -w '%{http_code} %{url_effective}\n' "$LSR$P?platform=canary-fastly"
# a protected edge with no SID; expected: 403 when the check is on, 200 when it is off
curl -sS -o /dev/null -w '%{http_code}\n' "https://protected-edge-cf.$DOM$P"
```
A 403 on a line with a SID is a stop: the edge refuses the SID of the SR (A.8, `edgetoken false`).
Do not run the last curl in a loop: each request is a 403 in the metrics of the protected edge, and it moves its 4xx rate.

### A.0 Shell setup (each new shell)

`canary-videoland-prod.env`, next to this plan, sets all the variables (IDs, hosts, the channel `P`) and loads `canary-helpers.sh`.
It holds no secret. To see a value, run `echo $FS` (or read the file).
```bash
cd ~/Documents/cdn-video
source ~/Documents/tiktok/docs/rollout/canary-videoland-prod.env
```

Set `ARN` (the KVS) once per shell. It needs a valid `videoland-prod` session:
```bash
# expected: ARN=arn:aws:cloudfront::…:key-value-store/…
kvsarn
```

### A.1 Phase 0: prerequisites (read only)

```bash
mfa videoland-prod bedrock-video-staging
# expected: nothing
locks
# expected: sid_key_bedrock_v1 sid_key_bedrock_v2 on each line, the line of $KVS included
kvssid $WS
# expected x2 ($FS, $FL): enabled=true, jwt_keys=2 clés
fastlycheck $FS $FL
# expected: frontauth proxy_token sid_key_bedrock_v1 sid_key_bedrock_v1__meta sid_key_bedrock_v2 sid_key_bedrock_v2__meta
fsecrets $STORE
# expected x5: 403 (check on, no SID)
pe
# expected: Next after the end of phase 7 (no rotation during the canary); no value is printed
AWS_PAGER= aws --profile $AWSP --region eu-west-1 secretsmanager describe-secret --secret-id cdn-video/sid-key-videoland-videoland-prod --query '{Last:LastRotatedDate,Next:NextRotationDate}'
```

Save the current SR config. It is the copy for the rollback of phases 2, 4, 6 and 7:
```bash
D=.knowledge/snapshots/sr-rtlnl-prod-live-$(date +%F)
mkdir -p $D
for k in cfg cfg:live cfg:cdnHosts cfg:urlFormats map:live routing:live; do srcfg $k > "$D/$k.json"; done
# expected: the 2 lists of the current default pool, weight 1 each
jq -c '.cdnPools.default' "$D/cfg:live.json"
```

### A.2 Phase 1: check off (write)

```bash
# expected: 2 lines enabled=false, "cftoken false: items=N", then edgestate: enabled false on the 4 edges
edgetoken false
# after 1 min; expected x5: 200 and the start of the manifest (#EXTM3U)
pe
```
A `cftoken` write takes up to about 1 min to reach all CloudFront POPs. If a CloudFront line of `pe` shows the old code, wait 1 min, then run `pe` again (seen in staging 2026-11-26: 403 on one edge, 200 on the other, same KVS).

### A.3 Phase 2: SR config and test routes (Video Tools)

Edit rtlnl, prod, live in Video Tools. Then click "Déployer sur Fastly". Do not run a `20_stores` apply.

> **Warning:** keep `queryParamSets` as it is: `{"srtoken": {"srtoken": ""}}`. The name is `srtoken`, with no `_`.
> A route that names a set that is not in `cfg:live` fails with `invalid_query_param_set` (`routing.go:234`). On `default`, all viewers go to the fallback.
> Example: `"queryParamSet": "sr_token"` on `default` gives this failure. Use only the name `srtoken`, on the 3 routes.

`cfg:live`: add a `sidConfig` and 2 pools. Each new pool has `hosts` and `legacyHosts`. Keep the pool `default` and `queryParamSets` as they are.
```json
"sidConfigs": {
  "sid-protected": { "format": "jwt", "mode": "path", "algo": "HS256", "keyRefs": ["sid_key_bedrock_v1", "sid_key_bedrock_v2"], "ttl": 28800 }
},
"cdnPools": {
  "default": "unchanged",
  "test-protected-cf": {
    "hosts":       [{ "cdnHost": "protected-edge-cf-live",        "weight": 1 }],
    "legacyHosts": [{ "cdnHost": "protected-legacy-edge-cf-live", "weight": 1 }]
  },
  "test-protected-fastly": {
    "hosts":       [{ "cdnHost": "protected-edge-fastly-live",        "weight": 1 }],
    "legacyHosts": [{ "cdnHost": "protected-legacy-edge-fastly-live", "weight": 1 }]
  }
}
```
The 2 `test-*` pools serve only the test routes `?platform=canary-cf` / `canary-fastly`: viewers never reach them.
Weight 1 = the only host of the pool. Weight 0 gives no host (`no values to choose from`, `weightedvalues.go:92`), and the test route fails.
The viewer share is set in `default`, in phase 4 (A.5).

`cfg:cdnHosts`: add the 4 protected hosts. Keep the 4 normal hosts without `sid`.
```json
"protected-edge-cf-live":            { "host": "protected-edge-cf.live.videoland.bedrock.tech",            "enabled": true, "sid": "sid-protected" },
"protected-edge-fastly-live":        { "host": "protected-edge-fastly.live.videoland.bedrock.tech",        "enabled": true, "sid": "sid-protected" },
"protected-legacy-edge-cf-live":     { "host": "protected-legacy-edge-cf.live.videoland.bedrock.tech",     "enabled": true, "sid": "sid-protected" },
"protected-legacy-edge-fastly-live": { "host": "protected-legacy-edge-fastly.live.videoland.bedrock.tech", "enabled": true, "sid": "sid-protected" }
```

`map:live`: fill `platformMap` (now `{}`).
```json
"platformMap": { "canary-cf": ["canary-cf"], "canary-fastly": ["canary-fastly"] }
```

`routing:live`: add 2 rules before `default`. Each rule names the set `srtoken`, as `default` does. Keep `default` as it is.
```json
"routings": {
  "canary-cf":     { "platformMap": "canary-cf",     "use": { "cdnPool": "test-protected-cf",     "queryParamSet": "srtoken" } },
  "canary-fastly": { "platformMap": "canary-fastly", "use": { "cdnPool": "test-protected-fastly", "queryParamSet": "srtoken" } },
  "default": { "cdnPool": "default", "queryParamSet": "srtoken" }
},
"ruleOrder": [],
"matchOrder": ["canary-cf", "canary-fastly", "default"]
```
Without the set, a test route keeps `?srtoken=` in the Location, and phase 3 does not test what a viewer gets.

Make sure that only these keys changed. Then test the routes:
```bash
# expected: ["sid-protected"] (a key of sidConfigs, not a sidConfigs inside sidConfigs: staging 2026-11-26)
srcfg cfg:live | jq -c '.sidConfigs | keys'
# expected: ["canary-cf","canary-fastly","default"]
srcfg routing:live | jq -c .matchOrder
# expected: {"srtoken":{"srtoken":""}}
srcfg cfg:live | jq -c .queryParamSets
# expected x3: "srtoken"
srcfg routing:live | jq -c '.routings[] | (.use // .) | .queryParamSet'
for k in cfg:live cfg:cdnHosts map:live routing:live; do diff <(jq -S . "$D/$k.json") <(srcfg $k | jq -S .); done
srtest
# expected x6: 302 and a Location with no "srtoken="
for s in "$SR" "$LSR" "$PLSR"; do for q in "" "&platform=canary-cf"; do curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' "$s$P?srtoken=x$q"; done; done
```
Expected `srtest` output (a header and 9 lines, code 302 on each):

| Request | Edge in the Location | SID |
|---|---|---|
| `sr…` | `edge-cf` or `edge-fastly` (as before) | no SID |
| `sr…?platform=canary-cf` / `canary-fastly` | `protected-edge-cf` / `protected-edge-fastly` | SID |
| `legacy-sr…` | `legacy-edge-cf` or `legacy-edge-fastly` (as before) | no SID |
| `legacy-sr…?platform=canary-cf` / `canary-fastly` | `protected-legacy-edge-cf` / `protected-legacy-edge-fastly` | SID |
| `proxylegacy-sr…` (3 lines) | the same as the 3 `legacy-sr` lines | same |

`srcfg` reads the Fastly API: it shows the change at once. The SR reads the config store on each POP, which gets the change later. If `srtest` still shows the old routing, wait 1 min and run it again (staging 2026-11-26: `matchOrder` correct in `srcfg`, old routing in `srtest` for a few minutes).
If a `canary-*` line has no SID, the `sidConfig` or the `sid` of the host is not in the store. Stop.
If a `proxylegacy-sr` line is not the same as its `legacy-sr` line, the proxy changes the request. Stop.
If a Location still has `srtoken=`, the route does not name the set `srtoken`. Stop.

### A.4 Phase 3: tests by `?platform=`

3a has no command: play the channels in real players (HLS, DASH, Yospace `/<SID>/csm/*`, 3 device types).
Also play on one legacy device through `legacy-sr` (or `proxylegacy-sr` with no HTTPS), with `?platform=canary-cf`, then `?platform=canary-fastly`.

3b. Set the check on (`edgetoken true`). Then test the 4 edges:
```bash
sidtest
```
Expected: 4 lines, one per edge (`protected-edge-cf`, `protected-edge-fastly`, `protected-legacy-edge-cf`, `protected-legacy-edge-fastly`), each with `valid=200 none=403 bad=403 ttl=28800`, and a claims line with `"accountid":"","deviceid":""`.
`sidtest` changes the first character of the signature. A change of the last character can leave the decoded bytes the same, and then the edge accepts the SID.

Then set the check off again (`edgetoken false`), and run `pe` (expected x5: 200).

### A.5 Phase 4: canary at 1 % (Video Tools)

In `cfg:live`, replace the 2 lists `default.hosts` and `default.legacyHosts` with the output of `weights 1`. Change nothing else. Then click "Déployer sur Fastly".
Before phase 4, each list of `default` has only its 2 normal hosts (weight 1). Phase 4 adds the 2 protected hosts of the list (weight 1), and sets the normal hosts to 99.
Example: `hosts` goes from `edge-cf-live=1 edge-fastly-live=1` to `edge-cf-live=99 edge-fastly-live=99 protected-edge-cf-live=1 protected-edge-fastly-live=1`.
The 4 protected hosts are in `cfg:cdnHosts` since phase 2. The SR skips a `cdnHost` that is not in `cfg:cdnHosts`, with no error (`ToEntity`, `fastly_configstore.go:365`).
Example: a typo `protected-edge-cf-lve` gives 0 % on that edge, and `sharetest` shows 0 for it. So use the output of `weights 1` as it is.
`weights 1` prints this block, ready to paste:
```json
"hosts": [
  { "cdnHost": "edge-cf-live", "weight": 99 }, { "cdnHost": "edge-fastly-live", "weight": 99 },
  { "cdnHost": "protected-edge-cf-live", "weight": 1 }, { "cdnHost": "protected-edge-fastly-live", "weight": 1 }
],
"legacyHosts": [
  { "cdnHost": "legacy-edge-cf-live", "weight": 99 }, { "cdnHost": "legacy-edge-fastly-live", "weight": 99 },
  { "cdnHost": "protected-legacy-edge-cf-live", "weight": 1 }, { "cdnHost": "protected-legacy-edge-fastly-live", "weight": 1 }
]
```

Make sure of the weights, then measure the share at once (1000 requests each, 10 requests/s, about 2 min):
```bash
# expected: the weights, then 2 lines OK
weightcheck 1
# expected: about 495 edge-cf, 495 edge-fastly, and 2 to 20 on protected-edge-cf + protected-edge-fastly together
sharetest 1000 $SR
# expected: the same with legacy-edge-* and protected-legacy-edge-*
sharetest 1000 $LSR
```
0 on the protected edges means the weights are not live yet. Wait for the Video Tools delay, then run it again.

Measure the share and the errors of the real traffic. Run these commands each hour on Tuesday, then each day and during the evening peak:
```bash
# last hour; for 24 h: canarystats 24
canarystats 1
```
Expected: for each pair, the requests of the protected edge are about 1 % of the requests of its normal edge.
The 4xx and 5xx of the protected edge are near those of its normal edge. CloudFront `4xxErrorRate` counts all 4xx, not only 403.
The SR `sid_*` errors are in New Relic. There is no command for them here.

### A.6 Phase 5: check on at 1 % (write)

```bash
# expected: 2 lines enabled=true, "cftoken true: items=N", then edgestate: enabled true on the 4 edges
edgetoken true
# expected: KVS : OK
kvscheck $WS
# after 1 min; expected x5: 403 (no SID)
pe
# expected x4: VERDICT: OK (a real SID from the SR, then the protected edge, for 60 s each)
for u in "$SR$P?platform=canary-cf" "$SR$P?platform=canary-fastly" "$LSR$P?platform=canary-cf" "$LSR$P?platform=canary-fastly"; do soak "$u"; done
```
A `cftoken` write takes up to about 1 min to reach all CloudFront POPs. If a CloudFront line of `pe` shows the old code, wait 1 min, then run `pe` again (seen in staging 2026-11-26: 403 on one edge, 200 on the other, same KVS).
Then use `canarystats` (A.5). If the stop threshold is reached, run A.2 at once.

### A.7 Phase 6: ramp-up (Video Tools)

For each step, paste the output of `weights <pct>` in `default.hosts` and `default.legacyHosts`, then click "Déployer sur Fastly".
After the deploy, run `weightcheck <pct>` (2 lines OK), then `sharetest 1000 $SR` and `sharetest 1000 $LSR`. Use `canarystats 24` for 24 h.

| Step (`weights <pct>`) | `edge-cf-live` / `edge-fastly-live` and `legacy-edge-cf-live` / `legacy-edge-fastly-live` | `protected-edge-cf-live` / `protected-edge-fastly-live` and `protected-legacy-edge-cf-live` / `protected-legacy-edge-fastly-live` |
|---|---|---|
| 5 % | 95 / 95 | 5 / 5 |
| 25 % | 75 / 75 | 25 / 25 |
| 50 % | 50 / 50 | 50 / 50 |
| 100 % | 0 / 0 | 100 / 100 |

### A.8 Rollback

| Problem | Commands |
|---|---|
| Too many 403 | `edgetoken false` (A.2: check off on the 4 edges). |
| Playback broken with check off | In Video Tools, paste the output of `weights 0` (protected hosts at 0) in `default.hosts` and `default.legacyHosts`, then deploy. Make sure with `weightcheck 0` and `sharetest 1000 $SR`. |
| Bad test route | In Video Tools, set `matchOrder` to `["default"]`, then deploy. Make sure with `srcfg routing:live \| jq -c .matchOrder` and `srtest`. |
| Too many 498 | In Video Tools, set `tokensConfig.mode` to `disabled`, then deploy. Make sure with `srcfg cfg:live \| jq -r .tokensConfig.mode` and `(unset SRTOKEN; srtest)`: 302 on the 9 lines. |
| Any SR key is wrong | Compare with the copy of A.1: `diff <(jq -S . "$D/cfg:live.json") <(srcfg cfg:live \| jq -S .)`. Write the copy again in Video Tools. |

### A.9 Phase 7: srtoken `strict` (Video Tools)

Do each step in Video Tools (rtlnl, prod, live), then click "Déployer sur Fastly". Change only `tokensConfig` in `cfg:live`.
Do not change `queryParamSets` or the `queryParamSet` of the routes (warning of A.3). The source reads `?srtoken=` from the viewer request (`auth.go:39`). The set `srtoken` removes it from the Location only, after the check.

**7a. Add the source, `mode` stays `disabled`** (no effect on the viewers):
```json
"tokensConfig": {
  "mode": "disabled",
  "sources": [
    { "id": "bff", "enabled": true, "format": "bff-jwt", "algo": "HS512",
      "extract": { "from": "query", "name": "srtoken" }, "keyRefs": ["frontauth"] }
  ]
}
```
```bash
# expected: frontauth in the list (A.1)
fsecrets $STORE
# expected: {"mode":"disabled","sources":[{"id":"bff",…,"keyRefs":["frontauth"]}]}
srcfg cfg:live | jq -c .tokensConfig
# expected: the same 9 lines as before 7a (302)
srtest
```

**7b. Measure, `mode=optional`, 1 h.** Set `"mode": "optional"`, deploy, then:
```bash
# expected: optional
srcfg cfg:live | jq -r .tokensConfig.mode
# expected: the srtoken header and claims, expires_in_min > 0
srtokenset '<srtoken>'
# expected: 9 lines, 302 on each: the srtoken is valid, also through proxylegacy-sr (proxy_token and subnet OK)
srtest
# expected: 9 lines, 302 on each: in optional, a request with no srtoken still passes
(unset SRTOKEN; srtest)
```
If a line with `SRTOKEN` gives 498 on `sr` and `legacy-sr`: `frontauth` is wrong, or the srtoken is for another path or subnet. Take a new srtoken for `$P`, then run `srtest` again.
If only the 3 `proxylegacy-sr` lines give 498: the SR does not trust the proxy (`proxy_token`). Do not go to 7c.
Watch the 498 rate (New Relic, code `auth_rejected`) for 1 h. If it is above the threshold, do the rollback (A.8).

**7c. `strict`.** Set `"mode": "strict"`, deploy, then:
```bash
# expected: strict
srcfg cfg:live | jq -r .tokensConfig.mode
# expected: 9 lines, 498 on each (no srtoken). A 302 here = strict is not active (no source, or old config on the POP)
(unset SRTOKEN; srtest)
# expected: 9 lines, 302 on each
srtest
# expected: 4 lines valid=200 none=403 bad=403 ttl=28800, and claims with the accountid and deviceid of the srtoken
sidtest
# expected: VERDICT: OK (5 min; the srtoken must not expire before the end)
soak "$SR$P" 300
```
`"accountid":""` with a valid srtoken = the BFF does not put these claims in the srtoken: the edge bans of accounts and devices still do nothing.
Watch the 498 rate for 1 h, then for 24 h, as in phase 5. If it is above the threshold, do the rollback (A.8) at once: its delay is the Video Tools delay.
