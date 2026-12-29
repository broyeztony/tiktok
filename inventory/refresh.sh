#!/usr/bin/env bash
# Re-collect the inventory of one environment and regenerate every TSV.
# Usage: ./refresh.sh [staging|prod]   (default staging; always collects secret values: files stay
# mode 600, never share them)
# Needs FASTLY_API_KEY for that environment's Fastly account (prod: FASTLY_API_KEY_PROD first) and valid AWS sessions
# for rtlde-<env>, videoland-<env>, 6cloud-<env> (run `saml2aws login` first).
case "${SHELLOPTS:-}:${BASH_VERSION:-}" in *posix*|*:) exec bash "$0" "$@" ;; esac  # `sh refresh.sh` → bash
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${CDN_VIDEO:-$HOME/Documents/cdn-video}  # overview.py reads its terraform JSON
export INVENTORY_ENV=${1:-staging}
case "$INVENTORY_ENV" in staging|prod) ;; *) echo "unknown env: $INVENTORY_ENV (staging|prod)"; exit 2 ;; esac
# Never wait on an interactive prompt: AWS CLI auto-prompt, pager, saml2aws reading the terminal
export AWS_CLI_AUTO_PROMPT=off AWS_PAGER=""

echo "1/4 sessions ($INVENTORY_ENV)"
for p in "rtlde-$INVENTORY_ENV" "videoland-$INVENTORY_ENV" "6cloud-$INVENTORY_ENV"; do
  aws --profile "$p" sts get-caller-identity --query Account --output text </dev/null >/dev/null 2>&1 \
    || { echo "  no valid session for $p: run 'saml2aws login' and retry"; exit 1; }
done

[ "$INVENTORY_ENV" = prod ] && FASTLY_API_KEY=${FASTLY_API_KEY_PROD:-${FASTLY_API_KEY:-}}  # the CI name of the prod key
: "${FASTLY_API_KEY:?FASTLY_API_KEY ($INVENTORY_ENV) is not set}"
export FASTLY_API_TOKEN=$FASTLY_API_KEY
# Both Fastly accounts name their video services alike: the staging account is the one with *staging* services
staging_services=$(fastly service list --json </dev/null | python3 -c 'import json,sys; print(sum("staging" in s["Name"] for s in json.load(sys.stdin)))') \
  || { echo "  FASTLY_API_KEY is rejected by Fastly"; exit 1; }
if { [ "$INVENTORY_ENV" = staging ] && [ "$staging_services" = 0 ]; } || { [ "$INVENTORY_ENV" = prod ] && [ "$staging_services" != 0 ]; }; then
  echo "  FASTLY_API_KEY is not the $INVENTORY_ENV Fastly account ($staging_services *staging* services)"; exit 1
fi
umask 077
mkdir -p "$HERE/../.local/inventory/$INVENTORY_ENV" && cd "$HERE/../.local/inventory"  # secret values: never in git

echo "2/4 collect (a few minutes)"
python3 "$HERE/collect.py" "$INVENTORY_ENV/all-parameters-long.tsv" --with-secrets </dev/null 2> >(tee "$INVENTORY_ENV/errors.log" >&2)
echo "3/4 pivot"
python3 "$HERE/pivot.py" "$INVENTORY_ENV/all-parameters-long.tsv" "$INVENTORY_ENV"
echo "4/4 overview"
python3 "$HERE/overview.py" "$INVENTORY_ENV/all-parameters-long.tsv" "overview_$INVENTORY_ENV.tsv" "$REPO"
