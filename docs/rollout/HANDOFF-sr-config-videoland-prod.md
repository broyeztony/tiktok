# HANDOFF: SR config of videoland prod Live, protected edges for `platform=android|ios` only

> **TL;DR:** the SR must send a viewer to the protected edges only when the start URL has `platform=android` or `platform=ios`.
> All the other viewers (web, TV, legacy devices, and the Yospace HLS fallback `yo.eb.fb`) stay on the normal edges.
> Reason: the fallback URL in `yo.eb.fb` has no srtoken and no `platform`. With this filter, the edge check covers only the mobile apps.
> Written 2026-12-08. Plan: `plan-canary-protected-edges-videoland-prod.md`. Each change is made by a human in Video Tools.

## State on 2026-12-08 17:30 (read with `srcfg`)

| Item | Value |
|---|---|
| stream-router#123, cdn-video#337, #338 | deployed (`runbook-videoland-prod-scope2-deploy.md`) |
| Edge check `token_config.enabled` | `false` on the 3 protected edges (1 CloudFront KVS, 2 Fastly dictionaries) |
| `tokensConfig` | `{"mode":"disabled","sources":[]}` |
| `sidConfigs` | `sid-protected`. The 4 protected `cdnHosts` have `sid=sid-protected` and `enabled=true` |
| Pool `default` | normal edges 100/100, protected edges 0/0 (`hosts` and `legacyHosts`) |
| Pools `test-protected-cf` / `test-protected-fastly` | weight **0**: the test routes `?platform=canary-*` give no edge today |
| `matchOrder` | `["canary-cf","canary-fastly","cloudflare-asn","default"]` |
| `platformMap` | `{"canary-cf":["canary-cf"],"canary-fastly":["canary-fastly"]}` |

## How the SR reads `platform`

- `parse_request.go:70-75`: the SR reads `?platform=`, then removes it from the Location. The edge never sees it.
- `matchpattern.go`: the match is exact and case-sensitive. `platform=Android` or `platform=iOS` goes to `default`.
- The SR reads `routing:live.matchOrder` only, not `ruleOrder` (note `sr-ruleorder-not-read`).
- Inside a pool, the edge is a rendezvous hash of client IP + path: one viewer stays on one edge for a channel.

## Shell setup

```bash
source ~/Documents/tiktok/docs/rollout/canary-videoland-prod.env
```

The SR rate limit is 30 requests/s for 60 s, then a penalty of 300 s. Keep each loop at 10 requests/s (`sleep 0.1`).

## Change 1: test routes back, `mobile` route at 0 % (Video Tools)

Edit rtlnl, prod, live. Change only these keys, then click "Déployer sur Fastly". Do not run a `20_stores` apply.
Keep `queryParamSets` as it is: `{"srtoken": {"srtoken": ""}}`. A route that names another set fails for all its viewers.

`cfg:live`, `cdnPools`: set the 2 test pools to weight 1, and add the pool `mobile`. Keep `default` as it is.
```json
"test-protected-cf": {
  "hosts":       [{ "cdnHost": "protected-edge-cf-live",        "weight": 1 }],
  "legacyHosts": [{ "cdnHost": "protected-legacy-edge-cf-live", "weight": 1 }]
},
"test-protected-fastly": {
  "hosts":       [{ "cdnHost": "protected-edge-fastly-live",        "weight": 1 }],
  "legacyHosts": [{ "cdnHost": "protected-legacy-edge-fastly-live", "weight": 1 }]
},
"mobile": {
  "hosts": [
    { "cdnHost": "edge-cf-live", "weight": 1 }, { "cdnHost": "edge-fastly-live", "weight": 1 },
    { "cdnHost": "protected-edge-cf-live", "weight": 0 }, { "cdnHost": "protected-edge-fastly-live", "weight": 0 }
  ],
  "legacyHosts": [
    { "cdnHost": "legacy-edge-cf-live", "weight": 1 }, { "cdnHost": "legacy-edge-fastly-live", "weight": 1 }
  ]
}
```
`mobile.legacyHosts` has the normal legacy edges only: the protected-legacy edges stay out of this canary.
Do not leave it empty: a `legacy-sr` request with `platform=android` then gets no edge.

`map:live`: add the group `mobile`.
```json
"platformMap": { "canary-cf": ["canary-cf"], "canary-fastly": ["canary-fastly"], "mobile": ["android", "ios"] }
```

`routing:live`: add the rule `mobile` before `default`.
```json
"mobile": { "platformMap": "mobile", "use": { "cdnPool": "mobile", "queryParamSet": "srtoken" } },
"ruleOrder":  ["canary-cf", "canary-fastly", "cloudflare-asn", "mobile"],
"matchOrder": ["canary-cf", "canary-fastly", "cloudflare-asn", "mobile", "default"]
```

Checks (`srcfg` shows the change at once; the POPs can take a few minutes):
```bash
# expected: ["canary-cf","canary-fastly","cloudflare-asn","mobile","default"]
srcfg routing:live | jq -c .matchOrder
# expected: ["android","ios"]
srcfg map:live | jq -c .platformMap.mobile
# expected: {"srtoken":{"srtoken":""}}
srcfg cfg:live | jq -c .queryParamSets
# expected: 9 lines, 302; the canary-* lines go to a protected edge with a SID; the others to a normal edge, no SID
srtest
# expected: only edge-cf and edge-fastly (mobile at 0 %)
for i in $(seq 200); do curl -s -o /dev/null -w '%{redirect_url}\n' "$SR$P?platform=android&random_seed=true"; sleep 0.1; done | cut -d/ -f3 | sort | uniq -c
```
If a `canary-*` line has no SID, stop. If a Location has `srtoken=`, stop.

## Phase 3 again (check off, then on, then off)

The SID tests of phase 3b ran before #338. Run them again:
```bash
edgetoken true
# expected: 4 lines valid=200 none=403 bad=403 ttl=28800
sidtest
edgetoken false
# after 1 min; expected x5: 200
pe
```
Also play the Yospace DASH stream with `&platform=canary-cf`, check on, for 2 min at least.
Expected: the `/<SID>/csm/analytics;jsessionid=…` beacons get 200 (#338), the segments `/<SID>/out/v1/…` get 200 (scope2).
`https://sr.live.videoland.bedrock.tech/csm/extlive/rtlnlprd01,videoland-rtl4-dash-mpv2-proxy.mpd?yo.br=false&yo.av=3&yo.t.jt=1000&yo.lpa=dur&yo.d.upi=true&yo.up=https%3A%2F%2Fph.com%2Fout%2Fv1%2Fvideoland%2Fvideoland-rtl4%2Fcmaf_cenc00_scte%2F&platform=canary-cf`

## Change 2: `mobile` at 1 % (Video Tools)

In `cfg:live`, replace `mobile.hosts` only. Keep `mobile.legacyHosts` and `default` as they are.
```json
"hosts": [
  { "cdnHost": "edge-cf-live", "weight": 99 }, { "cdnHost": "edge-fastly-live", "weight": 99 },
  { "cdnHost": "protected-edge-cf-live", "weight": 1 }, { "cdnHost": "protected-edge-fastly-live", "weight": 1 }
]
```
`weights <pct>` prints the same `hosts` block for any step. Do not use `weightcheck`: it reads the pool `default`.

Checks:
```bash
# expected: about 495 + 495 on edge-*, 2 to 20 on protected-edge-* (1000 requests, about 2 min)
for i in $(seq 1000); do curl -s -o /dev/null -w '%{redirect_url}\n' "$SR$P?platform=ios&random_seed=true"; sleep 0.1; done | cut -d/ -f3 | sort | uniq -c
# expected: 0 on protected-edge-* (no platform, then the wrong case)
for q in "" "&platform=Android"; do for i in $(seq 200); do curl -s -o /dev/null -w '%{redirect_url}\n' "$SR$P?random_seed=true$q"; sleep 0.1; done | cut -d/ -f3 | sort | uniq -c; done
```
Then follow phase 4 of the plan (`canarystats 1` each hour), phase 5 (`edgetoken true`), and phase 6.
For phase 6, change only `mobile.hosts`: 5 → 25 → 50 → 100 %.

## Rollback

| Problem | Action | Delay |
|---|---|---|
| 403 rate above the stop threshold | `edgetoken false` | minutes |
| Mobile viewers fail on the protected edges | `mobile.hosts`: protected weights to 0 | Video Tools delay |
| The `mobile` route is wrong | remove `"mobile"` from `matchOrder` | Video Tools delay |

## Open questions

1. **What `platform` do the apps send?** The match needs exactly `android` and `ios`. Ask the app teams before change 2.
   If the apps send no `platform` today, the `mobile` route gets no traffic, and the canary measures nothing.
2. **`cloudflare-asn`** (ASN 13335 → `test-protected-cf`) comes before `mobile` in `matchOrder`. Nobody has said why it is there.
   With change 1, the viewers on ASN 13335 (Cloudflare WARP, 1.1.1.1) go to `protected-edge-cf` at 100 %, whatever their device and `platform`.
   If nobody needs this route, remove `"cloudflare-asn"` from `matchOrder` in change 1.
3. **Phase 7 (`strict`) is not covered by this filter.** `tokensConfig` applies to the whole service.
   Example: an iOS app that starts from the HLS URL with `yo.eb.fb` falls back to `sr…/out/v1/…/hls-long-sd.m3u8`. The fallback has no `platform`, so it goes to a normal edge: OK now.
   In `strict`, the SR refuses the same fallback with a 498 because it has no srtoken.
