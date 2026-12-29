#!/usr/bin/env bash
# Where one viewer IP reads m6web prod live, and with which SIDs (read-only Athena SELECTs, through athena-q.sh).
# Usage: ip-check.sh <ip | IPv6 /64 prefix like 2001:41d0:404:200:> [since HH:MM:SS UTC, default 00:00:00]
#   PART overrides the partition (default: today UTC). KEY / ENVN as athena-q.sh.
# Output: 1. one line per edge (requests, channels, statuses, first / last); 2. the SIDs it sends to protected-edge-cf.
# Fastly logs no SID on a 200: only CloudFront tells the account (see the runbook, 4.1).
set -euo pipefail
[ $# -ge 1 ] || { sed -n '2,6p' "$0"; exit 2; }
ip=$1 since=${2:-00:00:00}
[[ $ip =~ ^[0-9a-fA-F:.]+$ ]] || { echo "ip-check: not an IP: $ip" >&2; exit 2; }
[[ $since =~ ^[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || { echo "ip-check: since is HH:MM:SS" >&2; exit 2; }
Q="$(dirname "$0")/athena-q.sh"
PART=${PART:-"year='$(date -u +%Y)' AND month='$(date -u +%m)' AND day='$(date -u +%d)'"}
day=$(date -u +%F)
D=$(mktemp -d)
trap 'rm -rf "$D"' EXIT
J='try(json_parse(from_utf8(from_base64url(rpad(split_part(uri, '"'.'"', 2), CAST(ceiling(length(split_part(uri, '"'.'"', 2)) / 4.0) * 4 AS integer), '"'='"')))))'
cf_edge="SELECT count(*) n, array_join(array_agg(DISTINCT regexp_extract(uri, '6play-[a-z0-9]+')), ' ') chans,
  array_join(array_agg(DISTINCT CAST(status AS varchar)), ' ') statuses, min(\"time\") first, max(\"time\") last,
  substr(url_decode(arbitrary(user_agent)), 1, 60) ua
  FROM combined_view WHERE @ AND request_ip LIKE '$ip%' AND \"time\" >= '$since'"
fastly_edge="SELECT count(*) n, array_join(array_agg(DISTINCT regexp_extract(url, '6play-[a-z0-9]+')), ' ') chans,
  array_join(array_agg(DISTINCT CAST(status AS varchar)), ' ') statuses, date_format(min(request_received), '%H:%i:%s') first,
  date_format(max(request_received), '%H:%i:%s') last, arbitrary(as_name) asn, substr(url_decode(arbitrary(user_agent)), 1, 60) ua
  FROM combined_view WHERE @ AND client_ip LIKE '$ip%' AND request_received >= TIMESTAMP '$day $since'"
sids="WITH t AS (SELECT status, \"time\" tm, $J j FROM combined_view WHERE @ AND request_ip LIKE '$ip%' AND \"time\" >= '$since'
  AND uri LIKE '/eyJ%')
SELECT regexp_extract(url_decode(json_extract_scalar(j, '\$.scope')), '6play-[a-z0-9]+') chan,
  date_format(from_unixtime(CAST(json_extract_scalar(j, '\$.iat') AS bigint)), '%H:%i') iat,
  date_format(from_unixtime(CAST(json_extract_scalar(j, '\$.exp') AS bigint)), '%H:%i') exp,
  coalesce(json_extract_scalar(j, '\$.accountid'), '') accountid, substr(coalesce(json_extract_scalar(j, '\$.deviceid'), ''), 1, 12) deviceid,
  json_extract_scalar(j, '\$.ip') sid_ip, array_join(array_agg(DISTINCT CAST(status AS varchar)), ' ') statuses, count(*) n, max(tm) last
FROM t GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 2"
for e in edge-cf protected-edge-cf legacy-edge-cf protected-legacy-edge-cf; do
  "$Q" cf "$e-m6web.live.6cloud.fr" "$PART" "$cf_edge" > "$D/1-$e" 2>&1 &
done
for e in edge-fastly protected-edge-fastly protected-legacy-edge-fastly; do
  "$Q" fastly "$e-m6web.live.6cloud.fr" "$PART" "$fastly_edge" > "$D/1-$e" 2>&1 &
done
"$Q" cf protected-edge-cf-m6web.live.6cloud.fr "$PART" "$sids" > "$D/2-sids" 2>&1 &
wait
echo "== 1. $ip on each edge, since $since UTC (n = 0: not seen)"
for f in "$D"/1-*; do echo "-- ${f##*/1-}"; sed -n '1p;3,$p' "$f"; done
echo "== 2. SIDs of $ip on protected-edge-cf (iat / exp UTC; empty accountid = SID with no account)"
cat "$D/2-sids"
