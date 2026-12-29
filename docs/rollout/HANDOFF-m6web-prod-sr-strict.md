# HANDOFF: m6web prod Live, Stream Router `tokensConfig` back to strict

> **TL;DR:** the m6web prod live SR is in `strict` again since 2026-12-15 16:19:21 UTC (first 498). It refuses only requests with no
> valid srtoken. The Fastly error graph (~45 % 4xx) counts requests, not viewers: one Bedrock probe and a few looping
> clients make most of it. Correction (16:35 UTC review below): strict also refuses real viewers with an expired srtoken, ~0.4 % of the viewers.
> Decision: keep strict. Open items: the probe needs a srtoken, the player team gets the Apple bug report below.
> Written 2026-12-15 ~16:30 UTC.

## State on 2026-12-15

| Item | Value |
|---|---|
| SR service | `stream-router-m6web-live`, `0PUkpk2a1U9zYfozH2EbM8`, version 7 (activated 12:54 UTC, build with stream-router #127: no IP binding) |
| `cfg:live` (store `zIjkucW3dNRSUahxztSyY1`) | `tokensConfig.mode = "strict"`, one source `front-auth` (bff-jwt, `?srtoken`, keyRef `front_auth_raw`) |
| Timeline (UTC) | report → **strict 13:39** → report ~13:59 → **strict 14:38:52** → report ~14:59 → **strict 16:19:21** (first 498). Propagation ~5 min after the write |
| Edges | protected edges 403 at 0.00 % (`tiktok canary --name=m6web-prod-live`): refused viewers get no SID, so they never reach an edge |

## Why the Fastly dashboard shows ~45-55 % errors

Without the probe (strict from 16:19:21, 6 min): 433 × 498 out of 1 401 requests (31 %), 19 out of 599 viewers (3.2 %).

The dashboard divides 4xx by **requests**. A refused client retries; a served client makes 1-2 calls and leaves for the edge.
Measure in **viewers** (unique IPs), as the canary SR table does.

| 20 min window, strict (New Relic) | Viewers (IP) | Requests |
|---|---|---|
| Served (302) | ~916 | 1 945 |
| Refused, without the probe (498) | 33 | 521 (~16 per IP) |
| Probe `141.138.88.200` (498) | 1 | 854 |

- Requests: 1 383 / 3 320 = 42 % (the dashboard). Viewers: 34 / 950 = 3.5 %.
- Reasons: 1 375 `rejected:token:frontauth:missing`, 7 `rejected:token:bff-jwt:expired`. No bad signature, no IP refusal.
- Fastly stats of a Compute service: read `compute_resp_status_*` (`status_*` are 0). No 498 field: 498 = 4xx − 400 − 401 − 403 − 404 − 429.

## Who gets the 498 (window 14:39–14:44 UTC: 244 viewers, 19 refused)

| Group | IPs | 498 | Legitimate? |
|---|---|---|---|
| Bedrock probe `141.138.88.200` (AS30972 `BEDROCK-CDN-NETS`, `6play-pp`, no Origin, no srtoken, ~43 req/min) | 1 | 276 | No: internal monitor |
| Hosting / VPN / abroad / bots (Contabo and TR with a forged `Referer: https://www.6play.fr/`, IONOS, UA, NL, BE `Origin: null`, Googlebot, `tvradiozap.eu`, relay `45.90.163.x`) | 11 | ~50 | No |
| FR residential loopers with no token all day (`2a01:cb1c:351:…` 22 426 calls/24 h, `90.63.229.156` 3 988) | 2 | 111 | Very unlikely |
| m6.fr / app with a client bug (see below) | 4 | 5 | Yes, but the refusal is correct |
| Native app, no token, sporadic (`81.250.140.218`) | 1 | 3 | Unknown |

None of the 19 IPs sent a valid srtoken in the 24 h before. SR 403 = blacklist (DigitalOcean scanners on `/database.7z`…),
SR 405 = `POST /` and `/mcp/` from scanners: noise.

The probe is not the Route 53 health check: that one calls `stream-router-<env>-<inst>.edgecompute.app/health` from AWS
regions (`.cloud/terraform/90_dns/main.tf:151`), never a manifest on `sr-m6web`.

## The Apple HLS start-up bug (for the player team)

Path: m6.fr, live, HLS FairPlay (`cmaf_fp00/hls-short-hd.m3u8`), native Apple player (Safari, Chrome iOS, Google app;
iOS 16 to 27, macOS Safari 18.6). User-Agents from `service-6play-layout` logs (New Relic).

The master (read on `edge-cf-m6web.live.6cloud.fr`) lists the variants as **relative** URIs:

```
#EXT-X-STREAM-INF:BANDWIDTH=1548800,RESOLUTION=1024x576,AUDIO="audio_0",...
index-hd_video-1024x576-1000kbs.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4364800,RESOLUTION=1280x720,...
index-hd_video-1280x720-3000kbs.m3u8
```

Expected: the player resolves them against the URL after the 302 (`protected-edge-…/<SID>/out/v1/…/`).
Observed: it asks `sr-m6web.live.6cloud.fr/out/v1/…/index-hd_video-1024x576-1000kbs.m3u8` (no SID, no srtoken), 0-1 s after the master.

| Example (UTC) | SR | Edge |
|---|---|---|
| 2026-12-15 14:41:02.405 (strict, iPad iOS 17.7 CriOS, `2001:863:743:b14b:…`) | master 302 `valid` | 14:41:03.226 master 200 (Fastly) |
| 14:41:03.645 | variant **498** | nothing after; layout home page at 14:41:10 |
| 2026-12-14 21:29:44.334 (report, `2a0d:e487:319f:…`) | master 302, SID `…wD0pcS48Hw` | 1 641 segments, 20 min of play |
| 21:29:45.438 | master again 302, SID `…HBlN2FESbs` | 1 request, nothing after |
| 21:29:45.713 | variant 302, SID `…u9508bV4g8` | 1 request (variant), **0 segment** |

Measured over 24 h of report mode (2026-12-14 13:30 → 12-15 13:38 UTC): 20 such requests, 19 IPs, `Origin: https://www.m6.fr`,
out of 8 246 m6.fr HLS FairPlay viewers (~0.24 %).

**Why strict does not change the result for them:**
1. In report mode, the SID given to the stray variant never served a segment (21:29 and 13:35 cases).
2. No m6.fr viewer ever asks the SR for a segment (9 631 segment requests at the SR in 26 h: all without Origin, 20 restreamer IPs).
3. In 14 of 20 report-mode cases, no segment reached any edge in the next 60 s. The 6 that played used the master's SID
   (4 proven by edge or SID; 2 not decidable from the logs).

Message for the player team:
> On m6.fr, live HLS FairPlay with the native Apple player, ~20 starts a day fail. After the Stream Router 302, the player
> asks the first variant (`index-hd_video-1024x576-1000kbs.m3u8`) at the Stream Router URL instead of the edge URL, then
> asks no segment. It happened before strict mode. Example: 2026-12-14 21:29:44 UTC, 6play-m6. Likely fix: give `<video>`
> the final edge URL (fetch the master, use `response.url`), not the SR URL.

Do not add an SR exception for tokenless variants: `GET sr-m6web…/cmaf_fp00/index-hd_video-1920x1080-5000kbs.m3u8`
would then get a SID and the whole 1080p stream with no srtoken.

## NPAW (player side)

Screen Errors, LIVE, browser Safari + Mobile Safari, 10:55-16:50 Paris: plays with startup error 1.325 % (167), no step
at 14:39 or 15:39 Paris. `-1102` (10) and `-16839` (38) are spread over the day, before strict too. Too small to see
~20 starts a day. Limits: all customers mixed (RTL errors in German), no Chrome iOS / Google app, no m6web filter.
No NPAW API key exists for us; running the API calls in the page with the session token was blocked by auto mode.

## Open items

| # | Item | Owner |
|---|---|---|
| 1 | ~~Probe `141.138.88.200` (Streamprobe, `6play-pp`)~~: stopped at 15:59:28 UTC on the SR and every edge, before strict. If it comes back, it needs a srtoken | done (owner unknown) |
| 2 | Send the Apple HLS bug report above | player team |
| 3 | ~25 native-app IPs (no Origin) send no srtoken; New Relic has no User-Agent, so the app version is unknown | apps |
| 4 | **Expired srtoken: real viewers lost in strict** (see below). Apps and m6.fr do not ask a new srtoken after a 498 | front, apps |

## Review of 2026-12-15 16:35 UTC: strict refuses real viewers

All 498 of the 3 strict windows (13:39-14:00, 14:38-15:00, 16:19-16:31 UTC), probe excluded: 80 IPs. For each IP, the
`valid` srtokens of the same IP (or IPv6 /64) in 30 h (New Relic), and the edge logs (Athena, `ip-check.sh`).

| Group | IPs | Who | Legitimate? |
|---|---|---|---|
| `missing`, never a valid srtoken | 58 | hosting / abroad (NL AS43641, UA, TR, Contabo, OVH, AWS, Tor), restream sites (`tvradiozap.eu`, `youflux.net`), FR loopers | No |
| `expired`, valid srtoken 10-20 h before | 16 | m6.fr (Chrome, Safari), Android app, Tizen TV. **0 of 16 got a 302 after** | **Yes** |
| `missing`, valid srtoken before or after | 5 | Fire TV Kepler (stopped), Android 5.118 (302 after 2.5 min), Safari (30 s), Apple HLS bug | **Yes** |
| `expired`, Googlebot | 1 | crawler | No |

Proof on the edges:
- `2001:861:2082:1c60:` (Android M6 5.121.0) played on protected-edge-cf until 14:54:14. At 14:54:17 the SR answered 498 `expired` (last valid srtoken 02:38), then nothing.
- `2001:861:3dc4:3fe0:` (Fire TV `Kepler/2.1 AFTCL001`, logged in) played until 16:25:17 with a valid SID. At 16:25:24 the app called the SR with **no** srtoken (8 × 498 on `dash-short-hd.mpd` and `hd720`), then nothing.
- `2a01:cb08:8208:1600:` (m6.fr, Chrome Windows, last valid srtoken 06:06): 498 `expired` at 16:25:36, edge 403 (old SID), then nothing.

Volume (24 h of report before 13:38:54): 154 222 served viewers. 551 IPs had an expired srtoken (415 m6.fr, 114 no Origin,
22 TVs): ~0.36 %. About 60 app IPs sent tokenless calls next to valid ones (~0.04 %). The Apple HLS bug adds ~20 a day.
So strict refuses about 0.4 % of the viewers who are real. The fraud refused is the `missing` group with no valid token.
Every fraud IP was refused for `missing`, never for `expired`, except Googlebot.

## How to re-check

```
tiktok canary --name=m6web-prod-live
```
Read the "SR srtoken" table (viewers, not requests). It needs `NEWRELIC_API_KEY`.

```
FASTLY_API_TOKEN="$FASTLY_API_KEY_PROD" fastly config-store-entry describe --store-id=zIjkucW3dNRSUahxztSyY1 --key=cfg:live --json
```
The Fastly CLI reads `FASTLY_API_TOKEN`, not `FASTLY_API_KEY`.

Edge logs: `cdn-video/scripts/cdn-expert/athena.sh fastly|cf m6web prod --sql "SELECT …"` (profile `6cloud-prod`, read-only).
CloudFront `uri` keeps the SID; Fastly `url` does not.
