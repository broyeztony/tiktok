# Reproduce geo filtering in the Tracer

**Executable version:** [YAML scenario](../scenarios/geo-before-sid.yaml) and
[setup / GIF export](../scenarios/README.md). It asserts the results below and records
five debugger screens for reviewers of cdn-video #310.

Companion changes: [cdn-video #310](https://github.m6web.fr/Blackburst/cdn-video/pull/310),
[stream-router #99](https://github.m6web.fr/Blackburst/stream-router/pull/99).
Use the Tracer branch (#97), with its local-function option. Run commands from
the tiktok checkout. You need the usual local fixtures, keys, built
Stream Router WASM and both CloudFront snapshots; run `tiktok refresh` and a normal
`tiktok run` first if these are missing. Fixtures contain credentials: never commit them.

## Prepare base and candidate code

```bash
CV=~/Documents/cdn-video
git -C "$CV" fetch origin pivot-token-e2e feat/edge-geo-before-sid
git fetch origin test/tiktok-geo-before-sid
mkdir -p .local/geo-review
git -C "$CV" show origin/pivot-token-e2e:packages/edge-function/edge-function.js > .local/geo-review/base.js
git -C "$CV" show origin/feat/edge-geo-before-sid:packages/edge-function/edge-function.js > .local/geo-review/fixed.js
git -C ~/Documents/stream-router show origin/test/tiktok-geo-before-sid:integration-tests/tiktok/vcl-candidate.py > .local/geo-review/vcl-candidate.py
for file in live/recv_geoblock.vcl jwt_recv.vcl live/geo_error.vcl; do
  git -C "$CV" show "origin/feat/edge-geo-before-sid:.cloud/terraform/60_fastly/vcl/$file" > ".local/geo-review/${file##*/}"
done
python3 .local/geo-review/vcl-candidate.py .local/m6web-generated.vcl .local/geo-review/fixed.vcl \
  --snippet recv-geoblock:recv:5="$PWD/.local/geo-review/recv_geoblock.vcl" \
  --snippet jwt-recv:recv:6="$PWD/.local/geo-review/jwt_recv.vcl" \
  --snippet geo-error:error:110="$PWD/.local/geo-review/geo_error.vcl"
```

Record the two Git commit IDs and snapshot timestamps when sharing results: branch names
and cached deployed snapshots can change. These commands change local simulation inputs only.

## Before: valid SID skips CloudFront geo filtering

Start the server in the foreground (Ctrl-C stops its engines):

```bash
python3 ui/server.py --no-real --open --cf-function "$PWD/.local/geo-review/base.js"
```

In the page, select origin **stub**, with path
`/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8`.
Open **stores** and set these CloudFront overrides:

| Key | Value |
|---|---|
| `geo_filter_enabled` | `true` |
| `whitelist_countries` | `DE` |
| `whitelist_subnets` | empty string |
| `whitelist_asn` | empty string |
| `blacklist_countries` | empty string |
| `redirection_enabled` | `false` |

Keep SID validation enabled. **Apply & run**. The simulator supplies country `FR` and
Stream Router issues a valid SID. Select CloudFront: **200**, the function passes the
request and the middle is reached despite the Germany-only whitelist.

## After: geo rejects before SID validation

Stop the server, then start it with both candidate implementations:

```bash
VCL_FILE="$PWD/.local/geo-review/fixed.vcl" python3 ui/server.py --no-real --open \
  --cf-function "$PWD/.local/geo-review/fixed.js"
```

Apply the same CloudFront overrides. In Fastly's `geo_config`, add
`geo_filter_enabled=true` and `whitelist_countries=DE`.
Run the same path: **403 on both edges**. The CloudFront function returns a response;
Fastly visits `recv-geoblock` and enters error handling before `jwt-recv`.
Neither request reaches the middle.

Control: change CloudFront `whitelist_countries` to `FR` and run again: **200**.
Fastly still returns **403** because falco reports country `unknown`, not `FR`.
This walkthrough proves the geo gate and ordering in simulation. It does not prove
production geolocation, header delivery, or exact-IP/subnet/ASN parity.

On a checkout exposing the background command, the equivalent startup is
`tiktok trace --start --no-real --open --cf-function FILE`; stop with
`tiktok trace --stop`. The foreground commands above also work before the command rename.
