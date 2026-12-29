#!/usr/bin/env bash
# follow.sh — walk one request through the whole chain and print every hop:
#   mint srtoken -> stream-router 302 -> SID URL -> edge (falco --proxy, or the real staging edge) -> manifest
#
# Usage: ./follow.sh [--real] [--random-seed] [PATH]
#   --real         send the SID URL to the real staging edge from the Location header instead of falco
#   --random-seed  ask stream-router for a random host pick (random_seed=true)
# Environment (same defaults as run.sh): SR_URL, CLIENT_IP, FALCO_URL, EDGE_HOST
# Servers must be running, e.g.: ./run.sh --proxy-origin --keep-running -k test_01_valid
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
: "${CLIENT_IP:=127.0.0.1}"; : "${SR_URL:=http://$CLIENT_IP:7676}"; : "${FALCO_URL:=http://127.0.0.1:3124}"
: "${EDGE_HOST:=edge-fastly-m6web.live.staging.6cloud.fr}"
REAL=0 SEED=""
while [[ $# -gt 0 ]]; do case "$1" in --real) REAL=1;; --random-seed) SEED='&random_seed=true';; -h|--help) sed -n '2,9p' "$0"; exit 0;; *) P=$1;; esac; shift; done
P=${P:-/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8}
hop() { printf '\n\033[1;34m== %s\033[0m\n%s\n' "$1" "$2"; }

TOK=$(python3 "${STREAM_ROUTER:-$HOME/Documents/stream-router}/integration-tests/fixtures/mint_bff_token.py" "$P" --ip "$CLIENT_IP")
hop "1. srtoken (HS512, r_hash=sha1(path), geo.ip=$CLIENT_IP)" "$TOK"

SR="$SR_URL$P?srtoken=$TOK$SEED"
HDRS=$(curl -sS -o /dev/null -D - --max-time 15 "$SR")
STATUS=$(printf '%s' "$HDRS" | head -1 | tr -d '\r'); LOC=$(printf '%s' "$HDRS" | awk 'tolower($1)=="location:"{print $2}' | tr -d '\r')
hop "2. stream-router  GET $SR" "$STATUS
$(printf '%s' "$HDRS" | grep -i -E '^(location|x-streamrouter-decision):' | tr -d '\r')"
[[ -n $LOC ]] || { echo "no redirect, stopping" >&2; exit 1; }

EDGE=$(printf '%s' "$LOC" | cut -d/ -f3); SIDPATH=/${LOC#*//*/}; SID=$(printf '%s' "$SIDPATH" | cut -d/ -f2)
hop "3. SID (HS256) claims" "$(python3 -c 'import sys,base64,json;s=sys.argv[1].split(".")[1];print(json.dumps(json.loads(base64.urlsafe_b64decode(s+"="*(-len(s)%4))),indent=1))' "$SID")"

if [[ $REAL -eq 1 ]]; then URL="https://$EDGE$SIDPATH"; HOST=$EDGE; WHERE="real staging edge $EDGE"
else URL="$FALCO_URL$SIDPATH"; HOST=$EDGE_HOST; WHERE="falco (Host: $EDGE_HOST); redirect actually pointed at $EDGE"; fi
BODY=$(mktemp); EH=$(curl -sS -o "$BODY" -D - --max-time 30 -H "Host: $HOST" "$URL")
hop "4. edge  GET $URL  via $WHERE" "$(printf '%s' "$EH" | head -1 | tr -d '\r')
$(printf '%s' "$EH" | grep -i -E '^(content-type|x-cache|x-served-by|x-amzn-mediapackage-channel-id):' | tr -d '\r')"
hop "5. manifest (first 12 lines)" "$(head -12 "$BODY")"
if head -c 8 "$BODY" | grep -q -E '^#EXTM3U|^<\?xml|^<MPD'; then echo; echo "OK: manifest received"
else
  echo; echo "NOT a manifest" >&2
  grep -q 'Access denied' "$BODY" && echo "hint: 'Access denied' is the origin (MediaPackage) refusing this channel/endpoint, not the token check; try a provisioned channel such as 6play-6ter" >&2
  rm -f "$BODY"; exit 1
fi
rm -f "$BODY"
