# HANDOFF: videoland prod Live, ramp-up of the `mobile` route to the protected edges

> **TL;DR:** the `mobile` route (`platform=android|ios`) is live at 1 % on the protected edges, edge check off.
> Next: ramp up `mobile.hosts` 2 → 3 → 5 → 8 → 13 → 21 %, with the checks below at each step.
> Written 2026-12-10 15:00 CET. It continues `HANDOFF-sr-config-videoland-prod.md` (Change 1 and Change 2 done).
> Plan: `plan-canary-protected-edges-videoland-prod.md`. Each SR change is made by a human in Video Tools.

## State on 2026-12-10 15:00 CET (read with `srcfg`, `edgestate`)

| Item | Value |
|---|---|
| `matchOrder` | `["canary-cf","canary-fastly","mobile","default"]`. `cloudflare-asn` was removed (it sent ASN 13335, WARP, to `protected-edge-cf` at 100 %). It stays in `routings` and `ruleOrder`, with no effect |
| `platformMap.mobile` | `["android","ios"]` (exact, case-sensitive) |
| `mobile.hosts` | `edge-cf=99, edge-fastly=99, protected-edge-cf=1, protected-edge-fastly=1` |
| `mobile.legacyHosts` | `legacy-edge-cf=1, legacy-edge-fastly=1`: normal legacy edges only, on purpose |
| Pools `default` | no change: protected edges at 0 |
| Pools `test-protected-cf` / `-fastly` | weight 1: `?platform=canary-*` gives a protected edge with a SID |
| Edge check `token_config.enabled` | `false` on the CloudFront KVS and the 2 Fastly dictionaries (v7) |
| `queryParamSets` | `{"srtoken":{"srtoken":""}}`, no change |

## Back-office (BOv4) assets with `platform`

The source is `videoland_bov4_prod.json` (RTL 8 only, channel id 4). Rule: add `platform` only to an asset with no `yo.eb.fb`.
`yo.eb.fb` is the Yospace fallback URL: it has no srtoken and no `platform`.

| Platform | Assets | `platform` |
|---|---|---|
| `m6group_androidmob` | 37, 96 (delta DASH), 727, 728 (Yospace DASH) | **done**: `android` |
| `m6group_androidtab` | 38, 97, 729, 730 | not done (candidate: `android`) |
| `m6group_iphone` / `m6group_ipad` | 42, 100 / 41, 99 (delta HLS only) | not done (candidate: `ios`) |
| iPhone/iPad/web/smarttv/Apple TV Yospace | 731, 732, 735–744 | **never**: they have `yo.eb.fb` |

Separator: `?platform=` on a delta URL (no query), `&platform=` at the very end of a Yospace URL (after `yo.up=…`).
The other channels (RTL 4, 5, 7, Z) have no `platform` yet: only RTL 8 Android mobile is in the canary.

## Proof done on 2026-12-10

- The 4 edited URLs: the original + `platform=android`. SR 302, `platform` removed from the Location, `yo.up` kept, final 200.
- A Samsung SM-A256B (Android 16, Bouygues 5G), app `nl.rtl.videoland.v2`, played RTL 8 live (media session `PLAYING`, Widevine).
- New Relic (account 2673062, EU, https://one.eu.newrelic.com/data-exploration): the phone IP had `rule=mobile` on
  `/csm/extlive/rtlnlprd01,videoland-rtl8-dash-mpv2-proxy.mpd`. So the app uses the new URL, with no BO cache problem.
- Change 2 checks: `platform=android` × 1000 → 521 / 470 normal, 6 `protected-edge-cf`, 3 `protected-edge-fastly`.
  No `platform` and `platform=Android` × 200 → 0 protected. The 7 protected redirects all had a SID.
- Phase 3 again (after #338): `sidtest` and the Yospace DASH play with `&platform=canary-cf`, check on, passed.

## Shell setup

```bash
cd ~/Documents/cdn-video
source ~/Documents/tiktok/docs/rollout/canary-videoland-prod.env
```
Credentials:
- Fastly: `FASTLY_API_KEY_PROD` in the env.
- AWS read (`canarystats`, `edgestate`): `videoland-prod` in `~/.aws/config`.
- AWS write (`edgetoken`, KVS): `videoland-prod` in `~/.aws/config-techlead` (role `techleadvideo`, `CFCONF`).
  The session of 2026-12-10 expires at 2026-12-11 02:27 CET. To log in again:
```bash
saml2aws login --profile bastion-techlead --role arn:aws:iam::794815120048:role/OktaRoleForTechLeadVideo
```
  Check: `AWS_CONFIG_FILE=~/.aws/config-techlead aws --profile videoland-prod sts get-caller-identity` → `techleadvideo`.
  A plain `aws sts get-caller-identity` uses `default`, which has no credentials: that error is not a problem.
- New Relic: `NEWRELIC_API_KEY` is not set on the Mac. Run NRQL in the New Relic UI, or add the key to `chromatools/.env`.

## Next: the ramp-up (Video Tools, `cfg:live`)

At each step, replace `mobile.hosts` only. Keep `mobile.legacyHosts` and `default` as they are.
`weights <pct>` prints `hosts` and `legacyHosts`: **paste `hosts` only**. Its `legacyHosts` adds the protected-legacy edges.
Do not use `weightcheck`: it reads the pool `default`.

| Step | `mobile.hosts` (edge-cf, edge-fastly, protected-edge-cf, protected-edge-fastly) |
|---|---|
| 2 % | 98, 98, 2, 2 |
| 3 % | 97, 97, 3, 3 |
| 5 % | 95, 95, 5, 5 |
| 8 % | 92, 92, 8, 8 |
| 13 % | 87, 87, 13, 13 |
| 21 % | 79, 79, 21, 21 |

Checks after each deploy (the SR rate limit is 30 req/s: keep `sleep 0.1`):
```bash
# expected: the protected share near the step (example 5 %: about 50 on protected-edge-*)
srcfg cfg:live | jq -c '.cdnPools.mobile.hosts | map("\(.cdnHost)=\(.weight)")'
for i in $(seq 1000); do curl -s -o /dev/null -w '%{redirect_url}\n' "$SR$P?platform=android&random_seed=true"; sleep 0.1; done | cut -d/ -f3 | sort | uniq -c
# expected: 0 on protected-edge-* for each line
for q in "" "&platform=Android"; do for i in $(seq 200); do curl -s -o /dev/null -w '%{redirect_url}\n' "$SR$P?random_seed=true$q"; sleep 0.1; done | cut -d/ -f3 | sort | uniq -c; done
# each hour: 403 and 5xx near 0 on the protected edges
canarystats 1
```
Real traffic: only RTL 8 Android mobile (4 assets) reaches the protected edges. Expect few requests at low steps.
To see the real `mobile` traffic, run this NRQL:
```
SELECT count(*) FROM Log WHERE project = 'stream-router' AND host LIKE '%videoland%' AND rule = 'mobile' SINCE 1 hour ago FACET path, redirect_host
```
After the ramp: phase 5 of the plan (`edgetoken true`), then phase 6.

## Rollback

| Problem | Action | Delay |
|---|---|---|
| 403 rate above the stop threshold (after phase 5) | `edgetoken false` | minutes |
| Mobile viewers fail on the protected edges | `mobile.hosts`: protected weights to 0 | Video Tools delay |
| The `mobile` route is wrong | remove `"mobile"` from `matchOrder` | Video Tools delay |
| A BO asset is wrong | remove `platform=android` from the asset | BO delay |

## Open questions

1. Add `platform` to the Android tablet assets (38, 97, 729, 730) and the iOS delta HLS assets (42, 100, 41, 99)?
   iOS Yospace assets have `yo.eb.fb`, so iOS can only join through its delta HLS assets.
2. Extend to the other channels (RTL 4, 5, 7, Z)? Export their BOv4 JSON first.
3. Phase 7 (`strict`) is not covered by this filter: `tokensConfig` applies to the whole service, `yo.eb.fb` fallbacks included.
