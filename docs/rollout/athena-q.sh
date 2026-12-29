#!/usr/bin/env bash
# One Athena SELECT on the access logs of one edge, through cdn-video's athena.sh (read-only).
# Usage: athena-q.sh <cf|fastly> <host> "<partition predicate>" "<SQL with @>"
#   @ is replaced by: project = '<host>' AND (<partition predicate>)
#   KEY (default m6web) and ENVN (default prod) select the tenant and env. CDN_VIDEO: the cdn-video checkout.
# Example:
#   athena-q.sh fastly edge-fastly-m6web.live.6cloud.fr "year='2026' AND month='12' AND day='09'" \
#     "SELECT status, count(*) FROM combined_view WHERE @ GROUP BY 1"
set -euo pipefail
[ $# -eq 4 ] || { sed -n '2,9p' "$0"; exit 2; }
src=$1 host=$2 part=$3 sql=$4
exec bash "${CDN_VIDEO:-$HOME/Documents/cdn-video}/scripts/cdn-expert/athena.sh" "$src" "${KEY:-m6web}" "${ENVN:-prod}" \
  --sql "${sql//@/project = '$host' AND ($part)}"
