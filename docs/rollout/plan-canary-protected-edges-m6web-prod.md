# Canary of the protected edges, m6web prod Live

> **Goal:** send a gradual share of the m6web (rtlmutu, 6play) prod Live traffic to the protected edges. First the edges do not check the SID, then they check it.
> Last, the SR checks the srtoken of each viewer (`strict`, phase 7): no SID without a valid srtoken.
> The canary covers the normal devices (`sr-m6web`, pool list `hosts`) and the legacy devices (`legacy-sr-m6web` and `proxylegacy-sr-m6web`, pool list `legacyHosts`).
> Each phase ends with a pass criterion. The commands are in the Appendix.
> Written 2026-12-03, from the live state of that day. Model: `plan-canary-protected-edges-videoland-prod.md`.
> **At the first failure: stop, then do the rollback of the phase.**

## Mental model

A viewer asks the Stream Router (SR) for a channel. The SR answers with a 302 to one edge.
If that edge is protected, the SR puts a SID in the path. The edge checks the SID or not, then it always removes the SID from the path before the middle.

```
normal device ──> sr-m6web.*             ──302──> protected-edge-{cf,fastly}-m6web         ──> middle ──> origin
legacy device ──> legacy-sr-m6web.*      ──302──> protected-legacy-edge-{cf,fastly}-m6web  ──> middle ──> origin
no HTTPS      ──> proxylegacy-sr-m6web.* ──> legacy-sr-m6web.*  (Fastly VCL proxy)
                  │  /<SID>/out/v1/…   │
                  │                    └─ token_config.enabled = true  : checks the SID (no SID or bad SID -> 403), then removes it, serves
                  │                       token_config.enabled = false : removes the SID, serves
                  └─ weights of the pool default: hosts and legacyHosts
```

The rollout moves 4 independent controls, one at a time:

| Control | Where | Speed of a change |
|---|---|---|
| The SR sends a SID to the protected edges | SR config (`sidConfigs`, `cfg:cdnHosts`) | slow: a change in Video Tools, then "Déployer sur Fastly" |
| The share of viewers on the protected edges | weights of the pool `default`: `hosts` **and** `legacyHosts` | slow: same path |
| The protected edges check the SID | `token_config.enabled`: 1 CloudFront KVS (shared by the 2 CloudFront edges) and 2 Fastly dictionaries | fast: minutes |
| The SR checks the srtoken (phase 7) | `tokensConfig.mode` in `cfg:live`: one per service, so 100 % of the viewers | slow: Video Tools, and no fast rollback |

Example: in phase 4, 1 viewer in 100 goes to a protected edge and gets a SID, but the edge does not check it.
If the players fail on a path with a SID, the problem shows here, with no 403 risk.
In phase 5, only the edge switch changes. If the 403 rate goes up, set it to `false` again: back to phase 4 in minutes.

## State on 2026-12-03 (start of phase 0)

- The 4 protected edges exist and check the SID: `token_config.enabled=true`, `sid_key_bedrock_v1` and `v2` on each. A request with no SID gets 403.
- The SR secret store has `sid_key_bedrock_v1`, `sid_key_bedrock_v2` (each with `__meta`), `proxy_token` and `frontauth`.
- The SR config has no `sidConfigs`, no protected `cdnHost` and `tokensConfig: {"mode": "disabled", "sources": []}`. `queryParamSets` is `{"srtoken": {"srtoken": ""}}`.
- `default.hosts`: `edge-cf-m6web-live=50`, `edge-fastly-m6web-live=50`. `default.legacyHosts`: `legacy-edge-cf-m6web-live=100` (one normal legacy host).
- `routing:live`: `matchOrder` is `["default"]`, and the `default` route uses `queryParamSet: srtoken`.
- No Yospace: `cfg:urlFormats` has only `live_mpv2`, and the SR answers 400 to `/csm/…`. The SR never signs a Yospace SID, so the canary has no Yospace test.

## How it works (details)

- **Edge choice:** the SR uses a rendezvous hash on `client IP + path`. A viewer stays on the same edge for one channel. `?random_seed=true` gives a new seed per request (`sharetest` uses it).
- **Legacy devices:** if the host contains `legacy-`, the SR picks from `legacyHosts`. So each pool in this plan has both lists.
- **One normal legacy host.** `legacyHosts` has `legacy-edge-cf-m6web-live` only. `weights <pct>` gives it `2 × (100 - pct)`, so the protected share of each list is `pct`.
  Example, `weights 1`: `legacy-edge-cf-m6web-live=198`, `protected-legacy-edge-cf-m6web-live=1`, `protected-legacy-edge-fastly-m6web-live=1`.
- **Legacy traffic is small:** about 6 requests per hour on `legacy-edge-cf-m6web`. The metrics cannot judge the legacy edges. Judge them with `srtest`, `sidtest` and `soak` on `$LSR`.
- **Legacy client IP:** `proxylegacy-sr-m6web` sends the viewer IP in `X-SR-Client-IP`. The SR uses it only if `X-SR-Proxy-Token` is equal to its `proxy_token`.
- **SID per host:** the SR signs a SID only if the chosen `cdnHost` has `sid=<sidConfig>`. If this `sidConfig` is not in `sidConfigs`, the SR sends the 302 **with no SID and no error**.
- **One CloudFront switch, two Fastly switches:** the 2 CloudFront protected edges read the KVS `cdn-video-live-middle-6play-protected-edge-kvs-prod`. Each Fastly edge has its own `token_config` dictionary. `edgetoken true|false` does the 3 writes.
- **Check off:** if `token_config.enabled` is not `true`, the edges remove the SID from the path and serve. A request with or without a SID gets the same answer.
- **No "observe" mode:** with the check off, the edge does not log what it would refuse. Only phase 3b proves that the SIDs are valid.
- **Fallback:** an SR failure sends viewers to the **normal** edges. The failure stays open.
- **Routing rules not read:** `routing:live` has 5 rules (`m6_event`, `w9_event`, `m6_clear`, `w9_clear`, `ATEMEtoAWS`) in `ruleOrder`. The SR reads only `matchOrder`.
  So 100 % of the viewers use the pool `default`. If these rules go into `matchOrder`, m6 and w9 use the pool `m6webWC` and skip the canary.
- **srtoken, phases 0 to 6:** `tokensConfig.mode` stays `disabled`. The SID goes out with `"accountid": ""` and `"deviceid": ""`.
- **What `strict` adds (phase 7):** no SID without a valid srtoken. The SR checks its signature, `exp`, `r_hash` (= the path) and `geo.ip` (= the viewer /24 subnet).
  The SR copies `accountid` and `deviceid` from the srtoken into the SID. The edges use them only for the bans `bl_acct` and `bl_dev`.
- **`strict` with no source checks nothing:** if `tokensConfig.sources` is empty, the SR skips the check. Only a request with no srtoken that gets a 498 proves that `strict` is active.

## Phases

"The 4 edges" = `protected-edge-cf-m6web`, `protected-edge-fastly-m6web`, `protected-legacy-edge-cf-m6web`, `protected-legacy-edge-fastly-m6web`.

| Phase | What changes | Traffic on protected edges | SR sends a SID | Edges check the SID | Pass criterion |
|---|---|---|---|---|---|
| 0. Prerequisites | nothing (read only): sessions, locks, keys, rotation date, SR copy | 0 % | no | yes (current state) | all A.1 lines as expected |
| 1. Check off | `token_config.enabled=false` on the 4 edges | 0 % | no | **no** | the 4 edges serve a channel without SID (200) |
| 2. SR config, test routes | `sidConfigs` + 2 test routes `?platform=canary-cf` / `canary-fastly`, each pool with `hosts` and `legacyHosts` | 0 % (test only) | yes, to protected edges only | no | `default` unchanged; on the 3 SR entry points, the test routes give a SID |
| 3a. Test, check off | play HLS and DASH on web, apps and TV, and on 1 legacy device | 0 % | yes | no | all plays as on the normal edges |
| 3b. Test, check on | switch on, test the 4 edges, switch off again | 0 % | yes | yes, then no | valid SID 200, no SID 403, bad SID 403, `ttl=28800`, on the 4 edges |
| 4. Canary, check off | `weights 1` in `default.hosts` and `default.legacyHosts` | **1 %** | yes | no | 1 h: about 1 % share on `hosts`, same 4xx/5xx as the normal edges, 0 `sid_*` error |
| 5. Canary, check on | `token_config.enabled=true` on the 4 edges | 1 % | yes | **yes** | 1 h, then 24 h: 403 rate under the threshold, no support complaint |
| 6. Ramp-up | weights only, both lists: 5 → 25 → 50 → 100 % | 5 → 100 % | yes | yes | same as phase 5, 24 h per step |
| 7a. srtoken source | `tokensConfig.sources` gets the `bff` source; `mode` stays `disabled` | 100 % | yes | yes | `srcfg` shows the source; `srtest` gives the same answers as before |
| 7b. Measure (`optional`) | `mode=optional`, 1 h | 100 % | yes | yes | 498 rate under the threshold; with `SRTOKEN`, the 9 `srtest` lines give 302 |
| 7c. `strict` | `mode=strict` | 100 % | yes, with `accountid` and `deviceid` | yes | 1 h, then 24 h: 498 rate under the threshold; no srtoken = 498 |

Stop threshold: the 403 rate of a protected edge is more than 0.5 point above its normal edge for 15 min.
Measure this rate on the viewer requests only (`/out/v1/`). Scanners send `/.env`, `/mcp`, `/swagger…` to each new hostname, and the edge refuses them. The Canary screen uses the access logs for this rate, about 15 min late.
Compare `protected-edge-cf-m6web` with `edge-cf-m6web`, and `protected-edge-fastly-m6web` with `edge-fastly-m6web`.
Stop threshold of phase 7: more than 0.5 % of the SR requests get a 498 (New Relic, code `auth_rejected`) for 15 min. Set the threshold of 7c above the rate that 7b measures.

## Schedule

Do phases 0 to 5 on one weekday (day 1). Go to the next phase only when the pass criterion is true.
The clock times suppose a Video Tools delay of 30 min at most. At 16:00 the deployment freeze starts: start no phase after 15:30.

| Phase | Minimum time | Planned start | Latest start |
|---|---|---|---|
| 0 | 15 min | 09:00 | |
| 1 | 10 min | 09:15 | |
| 2 | Video Tools delay + 15 min | 09:30 | 12:00 |
| 3a, 3b | 45 min | 10:15 | 13:00 |
| 4 | Video Tools delay + 1 h | 11:00 | 14:00 |
| 5 | 1 h, then until 18:00 | 14:00 | 15:30 |

If phase 5 cannot start by 15:30, stop at phase 4: it has no 403 risk. Then do phase 5 on the next working day, before 15:30.
At 18:00, phase 5 stays on. Watch it for 24 h, then start phase 6 (day 2, 14:00 at the earliest). Each step of phase 6 lasts 24 h.
Before 18:00, give A.2 (check off) to the on-call engineer: the evening peak comes after the team leaves.

Phase 7 has its own day: after 24 h of phase 6 at 100 %, on a weekday with no large live event. Start 7b before 11:00 and 7c before 14:00. 7a can be done on the day before.
Phase 7 starts only when the BFF sends a valid srtoken to each player (web, apps, TV, legacy devices). A player with no srtoken gets a 498 in `strict`.

## Rules

- **Apply freeze:** from phase 1 to the end of phase 7, no apply of these layers, from any branch:
  - stream-router `20_stores` (m6web prod live): it writes the 6 SR keys again from the Média Référence export, so it changes the weights, routes and `tokensConfig`.
  - stream-router `10_secrets` (m6web prod live): it writes `frontauth` and `proxy_token`. In phase 7, a changed `frontauth` gives a 498 to 100 % of the viewers.
  - cdn-video `10_secrets` and `65_sync` (`rtlmutu-prod`): they change the SID keys. If an edge does not have the signing key and the check is on, the viewers get a 403.
- After an apply of `60_cloudfront`, `60_fastly` or `61_edge` on `rtlmutu-prod`, run `kvscheck $WS`, `fastlycheck $FS $FL` and `pe`. The values must be those of the current phase.
  Example: on 2026-12-03, an apply of these layers left the videoland prod protected edges with no check.
- **SR config:** change it in Video Tools (m6web, prod, live; config store `zIjkucW3dNRSUahxztSyY1`), then click "Déployer sur Fastly". Change only the keys of the phase.
  Do not change `ruleOrder`, the pool `m6webWC` or the other pools.
- **Both pool lists:** each weight change in `default` goes to `hosts` and to `legacyHosts`. Use the output of `weights <pct>` as it is.
- **AWS roles:** the KVS write (`cftoken`, so `edgetoken`) needs `techleadvideo`. It uses `AWS_CONFIG_FILE=$CFCONF` (`~/.aws/config-techlead-6cloud`), where `6cloud-prod` assumes `techleadvideo` through `bastion-techlead`.
  All the other commands read with `techvideo` (`~/.aws/config`, profile `6cloud-prod`). Log in to both sessions before phase 1 (A.1, `mfa`).
- **No manual SID key rotation** during the canary. If `NextRotationDate` (A.1) is before the end of phase 6, start phase 1 after that date.

## Rollback

| Problem | Action | Delay |
|---|---|---|
| Too many 403 (phase 5, 6) | `edgetoken false`: check off on the 4 edges | minutes |
| Playback broken with check off (phase 4, 6) | write the A.1 copy of `default` again (`hosts` and `legacyHosts`) | Video Tools delay |
| Bad test route (phase 2) | set `matchOrder` to `["default"]` | Video Tools delay |
| Too many 498 (phase 7b, 7c) | `tokensConfig.mode=disabled` | Video Tools delay, for 100 % of the viewers |

## Terms

| Term | Meaning |
|---|---|
| SR (Stream Router) | Fastly Compute service `0PUkpk2a1U9zYfozH2EbM8`. It picks the edge and answers a 302. `https://sr-m6web.live.6cloud.fr` |
| `legacy-sr-m6web` / `proxylegacy-sr-m6web` | the same SR for TLS 1.0+ devices (uses `legacyHosts`), and the Fastly VCL `gV8et1dxtTlrnrMWY4RytG` for plain HTTP (backend `legacy-sr-m6web`) |
| normal edges | `edge-cf-m6web` (`E1UDF3MXDU2Y4K`), `edge-fastly-m6web` (`1aewl6avHaVcsxZ4wNH5fm`), `legacy-edge-cf-m6web` (`E2OVVP9QA9G6ZN`). `legacy-edge-fastly-m6web` (`DyoaiZlUheWDgHSYrGqr71`) gets no SR traffic. |
| protected edges | `protected-edge-cf-m6web` (`E3TXT5KXSRBAVC`), `protected-edge-fastly-m6web` (`evFtQsUe9bjjG28O08cLgG`), `protected-legacy-edge-cf-m6web` (`E2L67FYIPQT3S9`), `protected-legacy-edge-fastly-m6web` (`MP08wCi2pJqA3LtiEsI9D5`) |
| SID | JWT (HS256) that the SR signs and puts in the path: `/<SID>/out/v1/…`. TTL 8 h (`ttl: 28800`). |
| `sidConfig` | SR config of the SID: format, algo, `keyRefs`, TTL. Here `sid-protected`. |
| `keyRefs` | `sid_key_bedrock_v1` (newest), `sid_key_bedrock_v2` (previous). The SR signs with v1 once it is synced and active, else with v2. |
| `cdnHost` | one edge in the SR config. With `sid: "sid-protected"`, the SR signs a SID for it. Names: `<edge>-m6web-live`. |
| 1 % | 1 % of the (IP, channel) pairs, not of the requests. |
| `token_config.enabled` | the edge switch. Not `true` = no check. |
| KVS | `cdn-video-live-middle-6play-protected-edge-kvs-prod`, shared by the 2 CloudFront protected edges. A write needs `techleadvideo`. |
| `?platform=` | `canary-cf` / `canary-fastly` force the matching protected edge (protected-legacy edge on `legacy-sr-m6web`). Public, but it leads to the strictest path. |
| query param set `srtoken` | `{"srtoken": ""}`: removes `?srtoken=` from the Location. The SR reads the srtoken before this change. A route that names a set that is not in `cfg:live` fails (`invalid_query_param_set`). |
| Video Tools | the UI over Média Référence, the source of the SR config. "Déployer sur Fastly" writes the 6 SR keys to the config store `zIjkucW3dNRSUahxztSyY1`. |
| srtoken | JWT (HS512) that the BFF gives to the player, for one path and one viewer subnet. The player sends it as `?srtoken=`. Read by the SR from phase 7. |
| 498 | the SR answer to a refused srtoken (code `auth_rejected`). |

## Appendix: commands

- All the helpers are in `canary-helpers.sh`. A.0 loads them with the m6web values.
- Run the commands from `~/Documents/cdn-video`: `kvscheck` and `kvssid` read `60_cloudfront/vars/$WS.tfvars` there.
- The Fastly key stays in `FASTLY_API_KEY_PROD`, never on argv.
- Only `edgetoken`, `fdictset` and `cftoken` write. The other commands only read. The signing keys are never printed.
- From phase 7b, run `srtokenset <srtoken>` first: `srtest`, `sidtest`, `sharetest` and `soak` then send it.

### Command glossary

| Command | What it does | How to read the output |
|---|---|---|
| `mfa [profile]…` | Shows the AWS account of each profile, then checks the techlead session of `$CFCONF`. | An account number = valid. `(techlead) ok` = `cftoken` can write. `techlead session expired` = run the `saml2aws login` command it prints. |
| `locks` | Lists the Terraform locks on the prod states. | No output = OK. One line = an apply runs: wait. |
| `kvssid $WS` | For each edge KVS of the account, the names of the `sid_key_*` keys. | Each line must show `sid_key_bedrock_v1 sid_key_bedrock_v2`. |
| `fsecrets $STORE` | The entry names of the SR secret store. | It must list `frontauth`, `proxy_token` and the 2 SID keys with their `__meta`. |
| `fastlycheck $FS $FL` | For each Fastly protected edge: active version, `token_config.enabled`, geo filter, count of `jwt_keys`. | `evFt… v3 enabled=true geo_filter_enabled=false jwt_keys=2 clés`. `enabled` must be the value of the phase. |
| `kvscheck $WS` | `token_config.enabled` in each protected KVS of the account: the 6play one and the rtlhu one. | `KVS : OK` = both `true`. In phases 1 to 4 the 6play line is `false`, so `KVS : ÉCHEC : STOP` is normal. |
| `kvsarn` | Sets `ARN` to `$KVS`. | `ARN=arn:aws:cloudfront::283504130005:key-value-store/72f57fd7-…`. |
| `weights <pct>` | Prints `hosts` and `legacyHosts` of `default` for `pct` %. It does not write: paste it in Video Tools. | 2 JSON arrays: 4 hosts, then 3 hosts. |
| `weightcheck [pct]` | Reads `default` in `cfg:live` and prints the protected share of each list. With `pct`, it compares with `weights <pct>`. | `hosts at 1 %: OK` and `legacyHosts at 1 %: OK` = live. `WRONG, expected {…}` = not deployed yet, or a typo. |
| `srcfg <key>` | One key of the SR config store as JSON. | Compare it with the A.1 copy (`diff`). |
| `edgetoken true\|false` | **Write.** `token_config.enabled` on the 4 edges: `fdictset $FS`, `fdictset $FL`, `cftoken`. It checks the techlead session first; expired = nothing written. | 2 `enabled=…` lines, `cftoken …: items=N`, then `edgestate`. `items=` with no number = the KVS write failed: run `cftoken <value>` again. |
| `edgestate` | `token_config` of the 4 edges from the APIs. | `{"enabled":false,…}` and 2 `enabled=false` lines (phase 1). The POPs can serve the old value for about 1 min. |
| `pe` | A GET with no SID on the 4 edges, plus `protected-legacy-edge-cf-m6web` over plain HTTP. | `403` = check on. `200 #EXTM3U` = check off. `000` = DNS or TLS failure. |
| `srtest` | 9 requests: `sr-m6web`, `legacy-sr-m6web`, `proxylegacy-sr-m6web`, each with no `?platform=`, then `canary-cf`, then `canary-fastly`. | Columns: request, code, Location host, `SID` / `no SID`. |
| `sidtest` | For each protected edge: the code with a valid SID, no SID and a bad SID, and the SID TTL. The next line has the SID claims. | `valid=200 none=403 bad=403 ttl=28800` = OK. `valid=403` = the edge does not have the signing key. `none=200` = check off. |
| `sharetest [n] [sr]` | `n` requests with `?random_seed=true`, 10 per second, then the count of 302 per edge host. | At 1 % on `$SR`: about 495 `edge-cf-m6web`, 495 `edge-fastly-m6web`, 2 to 20 on the 2 protected edges together. |
| `soak <url> [s] [max%]` | A GET each 0.2 s for `s` seconds (default 60), following the redirects, then a verdict. One `soak` at a time (SR rate limit). | `VERDICT: OK`, or `VERDICT: PROBLEM` and `ACTION:` the rollback to do. |
| `canarystats [h]` | For each edge, the last `h` hours: CloudFront requests, 4xx %, 5xx %, and Fastly requests, 403, 5xx. | Compare each protected edge with its normal edge. `legacy` Fastly is near 0: it gets no SR traffic. |
| `srtokenset [srtoken]` / `jwtd [jwt]` | Set `SRTOKEN` / decode a JWT (no signature check). | `expires_in_min` > 0 = usable. |

### Canary screen

```bash
tiktok trace --start
tiktok canary --watch=60
```
Open `http://127.0.0.1:7690/canary.html`. It shows `m6web-prod-live`: the phase read from the 3 controls, the traffic per edge and the STOP alerts.
The "Smoke test" button sends the requests of the next section. The legacy rows show "not judged" (fewer than 200 requests).

### Smoke test with plain curl

Use these after each step. They need only A.0. From phase 7, add `&srtoken=$SRTOKEN` to each SR URL (`?srtoken=$SRTOKEN` if it has no `?`).
```bash
# the viewer path; expected: 200 and the edge URL
curl -sS -L -o /dev/null -w '%{http_code} %{url_effective}\n' "$SR$P"
# a test route (phase 2 and after); expected: 200 https://protected-edge-cf-m6web.live.6cloud.fr/<SID>/out/v1/…
curl -sS -L -o /dev/null -w '%{http_code} %{url_effective}\n' "$SR$P?platform=canary-cf"
# the legacy pool; expected: 200 https://protected-legacy-edge-fastly-m6web.live.6cloud.fr/<SID>/out/v1/…
curl -sS -L -o /dev/null -w '%{http_code} %{url_effective}\n' "$LSR$P?platform=canary-fastly"
# a protected edge with no SID; expected: 403 when the check is on, 200 when it is off
curl -sS -o /dev/null -w '%{http_code}\n' "https://protected-edge-cf-m6web.$DOM$P"
```
A 403 on a line with a SID is a stop: run `edgetoken false` (A.8).
Do not run the last curl in a loop: each request is a 403 in the metrics of the protected edge.

### A.0 Shell setup (each new shell)

```bash
cd ~/Documents/cdn-video
source ~/Documents/tiktok/docs/rollout/canary-m6web-prod.env
# expected: ARN=arn:aws:cloudfront::283504130005:key-value-store/72f57fd7-cd00-40b7-9ce6-7dd888fabb4b
kvsarn
```

### A.1 Phase 0: prerequisites (read only)

If the techlead session has expired, log in first:
```bash
saml2aws login --role arn:aws:iam::794815120048:role/OktaRoleForTechLeadVideo --profile bastion-techlead
```

```bash
# expected: an account number on each line (6cloud-prod: 283504130005), then "6cloud-prod (techlead) ok"
mfa 6cloud-prod bedrock-video-staging
# expected: nothing
locks
# expected: sid_key_bedrock_v1 sid_key_bedrock_v2 on each line, cdn-video-live-middle-6play-edge-kvs-prod included
kvssid $WS
# expected x2: v3 enabled=true geo_filter_enabled=false jwt_keys=2 clés
fastlycheck $FS $FL
# expected: front_auth_raw front_auth_raw__meta frontauth proxy_token routing_salt sid_key_bedrock_v1 sid_key_bedrock_v1__meta sid_key_bedrock_v2 sid_key_bedrock_v2__meta
fsecrets $STORE
# expected: 2 lines token_config.enabled=true, then KVS : OK
kvscheck $WS
# expected x5: 403 (check on, no SID)
pe
# expected: Next after the end of phase 6 (Rules); no value is printed
AWS_PAGER= aws --profile $AWSP --region eu-west-1 secretsmanager describe-secret --secret-id cdn-video/sid-key-rtlmutu-6play-prod --query '{Last:LastRotatedDate,Next:NextRotationDate}'
```

Save the current SR config. It is the copy for the rollback of phases 2, 4, 6 and 7:
```bash
D=.knowledge/snapshots/sr-m6web-prod-live-$(date +%F)
mkdir -p $D
for k in cfg cfg:live cfg:cdnHosts cfg:urlFormats map:live routing:live; do srcfg $k > "$D/$k.json"; done
# expected: {"hosts":[{"weight":50,"cdnHost":"edge-cf-m6web-live"},{"weight":50,"cdnHost":"edge-fastly-m6web-live"}],"legacyHosts":[{"weight":100,"cdnHost":"legacy-edge-cf-m6web-live"}]}
jq -c '.cdnPools.default' "$D/cfg:live.json"
# expected: ["default"]
jq -c .matchOrder "$D/routing:live.json"
```

### A.2 Phase 1: check off (write)

```bash
# expected: 2 lines enabled=false, "cftoken false: items=N", then edgestate: enabled false on the 4 edges
edgetoken false
# after 1 min; expected x5: 200 and the start of the manifest (#EXTM3U)
pe
```
A `cftoken` write takes up to about 1 min to reach all CloudFront POPs. If a CloudFront line of `pe` shows the old code, wait 1 min, then run `pe` again.

### A.3 Phase 2: SR config and test routes (Video Tools)

Edit m6web, prod, live in Video Tools. Then click "Déployer sur Fastly". Do not run a `20_stores` apply.

> **Warning:** keep `queryParamSets` as it is: `{"srtoken": {"srtoken": ""}}`. The name is `srtoken`, with no `_`.
> A route that names a set that is not in `cfg:live` fails with `invalid_query_param_set`. On `default`, all viewers go to the fallback.

`cfg:live`: set `sidConfigs` (now `{}`) and add 2 pools. Keep `default`, `m6webWC`, the other pools and `queryParamSets` as they are.
```json
"sidConfigs": {
  "sid-protected": { "format": "jwt", "mode": "path", "algo": "HS256", "keyRefs": ["sid_key_bedrock_v1", "sid_key_bedrock_v2"], "ttl": 28800 }
},
"cdnPools": {
  "default": "unchanged",
  "m6webWC": "unchanged",
  "test-protected-cf": {
    "hosts":       [{ "cdnHost": "protected-edge-cf-m6web-live",        "weight": 1 }],
    "legacyHosts": [{ "cdnHost": "protected-legacy-edge-cf-m6web-live", "weight": 1 }]
  },
  "test-protected-fastly": {
    "hosts":       [{ "cdnHost": "protected-edge-fastly-m6web-live",        "weight": 1 }],
    "legacyHosts": [{ "cdnHost": "protected-legacy-edge-fastly-m6web-live", "weight": 1 }]
  }
}
```
The 2 `test-*` pools serve only the test routes: viewers never reach them. Weight 1 = the only host of the pool. Weight 0 gives no host, and the test route fails.

`cfg:cdnHosts`: add the 4 protected hosts. Keep the 6 current hosts without `sid`.
```json
"protected-edge-cf-m6web-live":            { "host": "protected-edge-cf-m6web.live.6cloud.fr",            "enabled": true, "sid": "sid-protected" },
"protected-edge-fastly-m6web-live":        { "host": "protected-edge-fastly-m6web.live.6cloud.fr",        "enabled": true, "sid": "sid-protected" },
"protected-legacy-edge-cf-m6web-live":     { "host": "protected-legacy-edge-cf-m6web.live.6cloud.fr",     "enabled": true, "sid": "sid-protected" },
"protected-legacy-edge-fastly-m6web-live": { "host": "protected-legacy-edge-fastly-m6web.live.6cloud.fr", "enabled": true, "sid": "sid-protected" }
```

`map:live`: add `platformMap`. Keep `subnetMap` and `contentMap` as they are.
```json
"platformMap": { "canary-cf": ["canary-cf"], "canary-fastly": ["canary-fastly"] }
```

`routing:live`: add 2 rules to `routings`, and put them before `default` in `matchOrder`. Keep the 6 current rules and `ruleOrder` as they are.
```json
"routings": {
  "canary-cf":     { "platformMap": "canary-cf",     "use": { "cdnPool": "test-protected-cf",     "queryParamSet": "srtoken" } },
  "canary-fastly": { "platformMap": "canary-fastly", "use": { "cdnPool": "test-protected-fastly", "queryParamSet": "srtoken" } },
  "default": { "cdnPool": "default", "queryParamSet": "srtoken" },
  "…": "the 5 other rules, unchanged"
},
"matchOrder": ["canary-cf", "canary-fastly", "default"]
```

Make sure that only these keys changed. Then test the routes:
```bash
# expected: ["sid-protected"]
srcfg cfg:live | jq -c '.sidConfigs | keys'
# expected: ["canary-cf","canary-fastly","default"]
srcfg routing:live | jq -c .matchOrder
# expected: {"srtoken":{"srtoken":""}}
srcfg cfg:live | jq -c .queryParamSets
# expected: only the lines of the changes above
for k in cfg:live cfg:cdnHosts map:live routing:live; do diff <(jq -S . "$D/$k.json") <(srcfg $k | jq -S .); done
srtest
# expected x6: 302 and a Location with no "srtoken="
for s in "$SR" "$LSR" "$PLSR"; do for q in "" "&platform=canary-cf"; do curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' "$s$P?srtoken=x$q"; done; done
```
Expected `srtest` output (a header and 9 lines, code 302 on each):

| Request | Edge in the Location | SID |
|---|---|---|
| `sr-m6web…` | `edge-cf-m6web` or `edge-fastly-m6web` (as before) | no SID |
| `sr-m6web…?platform=canary-cf` / `canary-fastly` | `protected-edge-cf-m6web` / `protected-edge-fastly-m6web` | SID |
| `legacy-sr-m6web…` | `legacy-edge-cf-m6web` (as before) | no SID |
| `legacy-sr-m6web…?platform=canary-cf` / `canary-fastly` | `protected-legacy-edge-cf-m6web` / `protected-legacy-edge-fastly-m6web` | SID |
| `proxylegacy-sr-m6web…` (3 lines) | the same as the 3 `legacy-sr-m6web` lines | same |

`srcfg` shows the change at once. The POPs get it later: if `srtest` still shows the old routing, wait 1 min and run it again.
If a `canary-*` line has no SID, the `sidConfig` or the `sid` of the host is not in the store. Stop.
If a `proxylegacy-sr-m6web` line is not the same as its `legacy-sr-m6web` line, the proxy changes the request. Stop.
If a Location still has `srtoken=`, the route does not name the set `srtoken`. Stop.

### A.4 Phase 3: tests by `?platform=`

3a has no command: play HLS and DASH on web, apps and TV through `$SR$P?platform=canary-cf`, then `?platform=canary-fastly`.
Also play on one legacy device through `legacy-sr-m6web` (or `proxylegacy-sr-m6web` with no HTTPS), with each of the 2 routes.

3b. Set the check on, test the 4 edges, then set it off again:
```bash
edgetoken true
# expected: 4 lines valid=200 none=403 bad=403 ttl=28800, each with a claims line with "accountid":"","deviceid":""
sidtest
edgetoken false
# after 1 min; expected x5: 200
pe
```

### A.5 Phase 4: canary at 1 % (Video Tools)

In `cfg:live`, replace `default.hosts` and `default.legacyHosts` with the output of `weights 1`. Change nothing else, then click "Déployer sur Fastly".
`weights 1` prints this block, ready to paste:
```json
"hosts": [
  {"cdnHost":"edge-cf-m6web-live","weight":99}, {"cdnHost":"edge-fastly-m6web-live","weight":99},
  {"cdnHost":"protected-edge-cf-m6web-live","weight":1}, {"cdnHost":"protected-edge-fastly-m6web-live","weight":1}
],
"legacyHosts": [
  {"cdnHost":"legacy-edge-cf-m6web-live","weight":198},
  {"cdnHost":"protected-legacy-edge-cf-m6web-live","weight":1}, {"cdnHost":"protected-legacy-edge-fastly-m6web-live","weight":1}
]
```
The SR skips a `cdnHost` that is not in `cfg:cdnHosts`, with no error. A typo gives 0 % on that edge. So use the output of `weights 1` as it is.

```bash
# expected: the weights, then 2 lines OK
weightcheck 1
# expected: about 495 edge-cf-m6web, 495 edge-fastly-m6web, and 2 to 20 on the 2 protected edges together
sharetest 1000 $SR
# expected: about 990 legacy-edge-cf-m6web, and 2 to 20 on the 2 protected-legacy edges together
sharetest 1000 $LSR
```
0 on the protected edges means the weights are not live yet. Wait for the Video Tools delay, then run it again.

Watch the real traffic each hour on day 1, then each day and during the evening peak:
```bash
# last hour; for 24 h: canarystats 24
canarystats 1
```
Expected: the requests of each protected edge are about 1 % of those of its normal edge. The 4xx and 5xx are near those of the normal edge.
The SR `sid_*` errors are in New Relic.

### A.6 Phase 5: check on at 1 % (write)

```bash
# expected: 2 lines enabled=true, "cftoken true: items=N", then edgestate: enabled true on the 4 edges
edgetoken true
# expected: KVS : OK
kvscheck $WS
# after 1 min; expected x5: 403 (no SID)
pe
# expected x4: VERDICT: OK
for u in "$SR$P?platform=canary-cf" "$SR$P?platform=canary-fastly" "$LSR$P?platform=canary-cf" "$LSR$P?platform=canary-fastly"; do soak "$u"; done
```
Then watch the Canary screen and `canarystats`. If the stop threshold is reached, run A.2 at once.

### A.7 Phase 6: ramp-up (Video Tools)

For each step, paste the output of `weights <pct>` in `default.hosts` and `default.legacyHosts`, then click "Déployer sur Fastly".
After the deploy, run `weightcheck <pct>` (2 lines OK), then `sharetest 1000 $SR`. Use `canarystats 24` for 24 h.

| Step (`weights <pct>`) | `hosts`: `edge-cf-m6web-live` / `edge-fastly-m6web-live` | `hosts`: the 2 protected | `legacyHosts`: `legacy-edge-cf-m6web-live` | `legacyHosts`: the 2 protected-legacy |
|---|---|---|---|---|
| 5 % | 95 / 95 | 5 / 5 | 190 | 5 / 5 |
| 25 % | 75 / 75 | 25 / 25 | 150 | 25 / 25 |
| 50 % | 50 / 50 | 50 / 50 | 100 | 50 / 50 |
| 100 % | 0 / 0 | 100 / 100 | 0 | 100 / 100 |

### A.8 Rollback

| Problem | Commands |
|---|---|
| Too many 403 | `edgetoken false` (A.2). |
| Playback broken with check off | In Video Tools, write `default` of the A.1 copy again (`jq -c '.cdnPools.default' "$D/cfg:live.json"`), then deploy. Make sure with `weightcheck` (`protected 0 %` on the 2 lists) and `sharetest 1000 $SR`. |
| Bad test route | In Video Tools, set `matchOrder` to `["default"]`, then deploy. Make sure with `srcfg routing:live \| jq -c .matchOrder` and `srtest`. |
| Too many 498 | In Video Tools, set `tokensConfig.mode` to `disabled`, then deploy. Make sure with `srcfg cfg:live \| jq -r .tokensConfig.mode` and `(unset SRTOKEN; srtest)`: 302 on the 9 lines. |
| Any SR key is wrong | `diff <(jq -S . "$D/cfg:live.json") <(srcfg cfg:live \| jq -S .)`. Write the copy again in Video Tools. |

### A.9 Phase 7: srtoken `strict` (Video Tools)

Do each step in Video Tools (m6web, prod, live), then click "Déployer sur Fastly". Change only `tokensConfig` in `cfg:live`.
The source uses the key `frontauth` (the HS512 key of the BFF, base64), as videoland. 7b proves that the SR accepts a real srtoken with it.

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
# expected: {"mode":"disabled","sources":[{"id":"bff",…,"keyRefs":["frontauth"]}]}
srcfg cfg:live | jq -c .tokensConfig
# expected: the same 9 lines as before 7a (302)
srtest
```

**7b. Measure, `mode=optional`, 1 h.** Set `"mode": "optional"`, deploy, then:
```bash
# expected: optional
srcfg cfg:live | jq -r .tokensConfig.mode
# take a srtoken from a player on your network, for the channel $P; expected: its claims, expires_in_min > 0
srtokenset '<srtoken>'
# expected: 9 lines, 302 on each (proxylegacy-sr-m6web included: proxy_token and subnet OK)
srtest
# expected: 9 lines, 302 on each: in optional, a request with no srtoken still passes
(unset SRTOKEN; srtest)
```
If the lines with `SRTOKEN` give 498 on `sr-m6web` and `legacy-sr-m6web`, take a new srtoken for `$P` and run `srtest` again. If it is still 498, `frontauth` is wrong: set `mode=disabled` (A.8) and stop.
If only the 3 `proxylegacy-sr-m6web` lines give 498, the SR does not trust the proxy (`proxy_token`). Do not go to 7c.
Watch the 498 rate (New Relic, code `auth_rejected`) for 1 h. If it is above the threshold, do the rollback (A.8).

**7c. `strict`.** Set `"mode": "strict"`, deploy, then:
```bash
# expected: strict
srcfg cfg:live | jq -r .tokensConfig.mode
# expected: 9 lines, 498 on each (no srtoken)
(unset SRTOKEN; srtest)
# expected: 9 lines, 302 on each
srtest
# expected: 4 lines valid=200 none=403 bad=403 ttl=28800, and claims with the accountid and deviceid of the srtoken
sidtest
# expected: VERDICT: OK (5 min; the srtoken must not expire before the end)
soak "$SR$P" 300
```
Watch the 498 rate for 1 h, then for 24 h. If it is above the threshold, do the rollback (A.8) at once.
