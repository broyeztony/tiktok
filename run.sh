#!/usr/bin/env bash
# run.sh — one-command local harness for the token securization chain:
#   BFF srtoken (HS512) -> Stream Router (Viceroy) -> SID (HS256) -> Fastly VCL (falco) + CloudFront (cf-simulate)
#
# Usage: ./run.sh [--proxy-origin] [--refresh-vcl] [--refresh-cf] [--build] [--client-ip IP]
#                 [--path P] [--overlay DIR] [--skip-fastly] [--skip-cf] [--keep-running]
#                 [--kvs-set K=V]... [--cf-function FILE] [--vcl-snippet NAME[:TYPE:PRIO]=FILE]...
#                 [--vcl-table DICT.KEY=VALUE]... [--vod-candidate CDN_VIDEO_DIR] [--refresh-only]
#                 [-k PATTERN] [-h]
#
# Everything generated lands in ./.local (gitignored): fetched VCL, server logs, SID fixture.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
SR_ROOT=${STREAM_ROUTER:-$HOME/Documents/stream-router}
FIXTURES="$SR_ROOT/integration-tests/fixtures"
LOCAL="$HERE/.local"

# Defaults, all overridable from the environment.
: "${E2E_PATH:=/out/v1/6play/6play-6ter/cmaf_q2hyb21h/hls-short-hd.m3u8}"
: "${CLIENT_IP:=127.0.0.1}"
: "${SR_PORT:=7676}"
: "${FALCO_PORT:=3124}"                       # falco simulate has no port flag
: "${FASTLY_SERVICE_ID:=C0E7JgTGJQN2wi7JCPJ9m2}"   # m6web live staging edge
: "${EDGE_HOST:=edge-fastly-m6web.live.staging.6cloud.fr}"
: "${VCL_FILE:=$LOCAL/m6web-generated.vcl}"
: "${FALCO_OFF_PORT:=3126}"                   # second falco, token_config.enabled=false
: "${FALCO_GEO_PORT:=3127}"                   # third falco, geo_config whitelist the viewer is outside
: "${FALCO_GEO_IN_PORT:=3128}"                # fourth falco, geo_config whitelist the viewer is inside
: "${CF_PORT:=3125}"
: "${CF_SNAPSHOT:=$FIXTURES/cloudfront}"                       # fetch_cloudfront.py writes it
: "${CF_MIDDLE_SNAPSHOT:=$FIXTURES/cloudfront-middle}"           # the middle, for tiktok trace
: "${CF_MIDDLE_DISTRIBUTION_ID:=EVI4TS3G0MVTT}"                  # middle-cf-m6web.live.staging.6cloud.fr
: "${CF_DISTRIBUTION_ID:=E2L0J5VXW8OOLB}"                      # edge-cf-m6web live staging
: "${CF_EDGE_HOST:=edge-cf-m6web.live.staging.6cloud.fr}"
: "${AWS_PROFILE:=6cloud-staging}"                             # account 311275790335
: "${BFF_DIR:=$HOME/Documents/service-bedrock-bff}"            # the real srtoken minter lives here"
: "${CONFIG_OVERLAY:=}"
: "${VOD_PROFILE:=rtlde-staging-vod}"           # delivery bundle the VoD edge cases replay
: "${VOD_CF_PORT:=3135}"                       # cf-simulate on that bundle's VoD edge distribution
: "${VOD_FALCO_PORT:=3136}"                    # falco on that bundle's VoD Fastly VCL
: "${VOD_FALCO_GEO_PORT:=3137}"                # a second VoD falco, geo whitelist FR (VCL with geo only)

PROXY=0 REFRESH_VCL=0 REFRESH_CF=0 REFRESH_ONLY=0 BUILD=0 KEEP=0 SKIP_FASTLY=0 SKIP_CF=0
TEST_ARGS=()
CF_KVS_SET=()                                 # --kvs-set: CloudFront store overrides, local only
CF_FUNCTION=""                                # --cf-function: a local build instead of the published code
VCL_CHANGES=()                                # --vcl-snippet / --vcl-table: the VCL a cdn-video change would deploy
VOD_CANDIDATE=""                              # --vod-candidate: a cdn-video checkout whose VoD edges are replayed

usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --proxy-origin) PROXY=1 ;;
    --refresh-vcl)  REFRESH_VCL=1 ;;
    --refresh-cf)   REFRESH_CF=1 ;;
    --refresh-only) REFRESH_ONLY=1 ;;    # fetch the edge artifacts and stop, run nothing
    --build)        BUILD=1 ;;
    --keep-running) KEEP=1 ;;
    --skip-fastly)  SKIP_FASTLY=1 ;;
    --skip-cf)      SKIP_CF=1 ;;
    --client-ip)    CLIENT_IP=$2; shift ;;
    --path)         E2E_PATH=$2; shift ;;
    --overlay)      CONFIG_OVERLAY=$2; shift ;;
    --kvs-set)      CF_KVS_SET+=(--kvs-set "$2"); shift ;;
    --cf-function)  CF_FUNCTION=$(cd "$(dirname "$2")" && pwd)/$(basename "$2"); shift ;;
    --vcl-snippet)  VCL_CHANGES+=(--snippet "${2%%=*}=$(cd "$(dirname "${2#*=}")" && pwd)/$(basename "${2#*=}")"); shift ;;
    --vcl-table)    VCL_CHANGES+=(--table "$2"); shift ;;
    --vod-candidate) VOD_CANDIDATE=$(cd "$2" && pwd); shift ;;
    -k)             TEST_ARGS+=(-k "$2"); shift ;;
    -h|--help)      usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
  shift
done

log()  { printf '\033[1;34m[e2e]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[e2e] %s\033[0m\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "missing tool: $1 ($2)"; }

wait_port() { # host port seconds
  local i
  for ((i = 0; i < $3; i++)); do nc -z "$1" "$2" 2>/dev/null && return 0; sleep 1; done
  return 1
}

SR_PID="" FALCO_PID="" FALCO_OFF_PID="" FALCO_GEO_PID="" FALCO_GEO_IN_PID="" CF_PID="" ALIAS_ADDED=0
VOD_CF_PID="" VOD_FALCO_PID="" VOD_FALCO_GEO_PID=""
STATE="$LOCAL/servers.json"   # what is still running after we exit, so cli.py can clean it up
cleanup() {
  local rc=$?
  if [[ $KEEP -eq 1 && $rc -eq 0 ]]; then
    log "servers left running: stream-router pid $SR_PID (http://$CLIENT_IP:$SR_PORT), falco pid ${FALCO_PID:-none} (http://127.0.0.1:$FALCO_PORT), cf-simulate pid ${CF_PID:-none} (http://127.0.0.1:$CF_PORT)"
    log "stop them with: kill $SR_PID ${FALCO_PID:-} ${CF_PID:-}"
    [[ $ALIAS_ADDED -eq 1 ]] && log "loopback alias $CLIENT_IP kept; remove it with: sudo ifconfig lo0 -alias $CLIENT_IP"
    printf '{"sr_pid":%s,"falco_pid":%s,"falco_off_pid":%s,"falco_geo_pid":%s,"falco_geo_in_pid":%s,"cf_pid":%s,"vod_cf_pid":%s,"vod_falco_pid":%s,"vod_falco_geo_pid":%s,"alias":%s,"client_ip":"%s"}\n' \
      "${SR_PID:-0}" "${FALCO_PID:-0}" "${FALCO_OFF_PID:-0}" "${FALCO_GEO_PID:-0}" "${FALCO_GEO_IN_PID:-0}" "${CF_PID:-0}" "${VOD_CF_PID:-0}" "${VOD_FALCO_PID:-0}" "${VOD_FALCO_GEO_PID:-0}" "$ALIAS_ADDED" "$CLIENT_IP" > "$STATE"
    return
  fi
  # Only our own servers are ours to forget: a run that died on a port conflict started nothing,
  # and deleting the state file here would orphan the servers it collided with.
  if [[ -n $SR_PID || -n $FALCO_PID || -n $FALCO_OFF_PID || -n $FALCO_GEO_PID || -n $FALCO_GEO_IN_PID || -n $CF_PID \
        || -n $VOD_CF_PID || -n $VOD_FALCO_PID || -n $VOD_FALCO_GEO_PID ]]; then
    rm -f "$STATE"
  fi
  [[ -n $SR_PID ]]    && kill "$SR_PID"    2>/dev/null || true
  [[ -n $FALCO_PID ]] && kill "$FALCO_PID" 2>/dev/null || true
  [[ -n $FALCO_OFF_PID ]] && kill "$FALCO_OFF_PID" 2>/dev/null || true
  [[ -n $FALCO_GEO_PID ]] && kill "$FALCO_GEO_PID" 2>/dev/null || true
  [[ -n $FALCO_GEO_IN_PID ]] && kill "$FALCO_GEO_IN_PID" 2>/dev/null || true
  [[ -n $CF_PID ]]    && kill "$CF_PID"    2>/dev/null || true
  [[ -n $VOD_CF_PID ]] && kill "$VOD_CF_PID" 2>/dev/null || true
  [[ -n $VOD_FALCO_PID ]] && kill "$VOD_FALCO_PID" 2>/dev/null || true
  [[ -n $VOD_FALCO_GEO_PID ]] && kill "$VOD_FALCO_GEO_PID" 2>/dev/null || true
  if [[ $ALIAS_ADDED -eq 1 ]]; then
    log "removing loopback alias $CLIENT_IP"; sudo ifconfig lo0 -alias "$CLIENT_IP" || true
  fi
}
trap cleanup EXIT

# ---------- preflight ----------
need fastly  "https://www.fastly.com/documentation/reference/tools/cli/"
need python3 "stdlib only"
need jq      "brew install jq"
need nc      "netcat, ships with macOS"
[[ $SKIP_FASTLY -eq 1 ]] || need falco "brew install falco (ysugimoto/falco)"
[[ $SKIP_CF -eq 1 ]] || need node "the CloudFront function runs on node (brew install node)"
[[ -f $FIXTURES/secret_store.json ]] || die "$FIXTURES/secret_store.json is missing (holds the real staging keys, never committed)"
mkdir -p "$LOCAL"; chmod 700 "$LOCAL"

# ---------- srtoken minter ----------
# The token the whole chain hangs on: mint it with the BFF's own builder when that is installed,
# and say so, because a run that used the stdlib reimplementation is a weaker claim.
if [[ -z ${E2E_MINTER:-} ]]; then
  if command -v php >/dev/null 2>&1 && [[ -f $FIXTURES/bff-minter/vendor/autoload.php && -d $BFF_DIR/src ]]; then
    E2E_MINTER=php
  else
    E2E_MINTER=python
  fi
fi
export E2E_MINTER BFF_DIR
if [[ $E2E_MINTER == php ]]; then
  log "srtoken minter: the BFF's StreamRouterTokenBuilder ($(cd "$BFF_DIR" && git rev-parse --short HEAD 2>/dev/null || echo 'unknown rev'))"
else
  log "srtoken minter: stdlib reimplementation (install the real one with: make e2e-minter)"
fi

# ---------- config store ----------
log "building config_store.json ${CONFIG_OVERLAY:+(overlay: $CONFIG_OVERLAY)}"
python3 "$FIXTURES/build_config_store.py" ${CONFIG_OVERLAY:+"$CONFIG_OVERLAY"} >/dev/null

# ---------- wasm ----------
# The two edges are replayed from what is deployed; the component actually under test must be
# what is checked out. The binary is stamped with a hash of the sources it was built from, so any
# divergence triggers a rebuild — including checking out an older branch, where the sources end up
# older than the binary and an mtime comparison would see nothing. Hashing 78 files costs 0.2s
# against a ~17s TinyGo build that has no warm cache, and a touch that changes no content
# correctly rebuilds nothing.
if [[ $REFRESH_ONLY -eq 1 ]]; then BUILD=0; fi
WASM="$SR_ROOT/src/bin/main.wasm"
STAMP="$WASM.sources"          # inside src/bin, which is gitignored
sources_hash() {
  find "$SR_ROOT/src" \( -name '*.go' -o -name 'go.mod' -o -name 'go.sum' -o -name 'fastly*.toml' \) \
    -print0 | sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -d' ' -f1
}
SOURCES=$(sources_hash)
if [[ $REFRESH_ONLY -eq 1 ]]; then
  BUILD_REASON=""
elif [[ ! -f $WASM ]]; then
  BUILD_REASON="no binary yet"
elif [[ $BUILD -eq 1 ]]; then
  BUILD_REASON="--build"
elif [[ ! -f $STAMP ]]; then
  BUILD_REASON="binary not stamped (built outside the harness)"
elif [[ $(cat "$STAMP") != "$SOURCES" ]]; then
  BUILD_REASON="sources changed since the binary was built"
fi
if [[ -n ${BUILD_REASON:-} ]]; then
  log "building stream-router wasm (tinygo, ~17s): $BUILD_REASON"
  (cd "$SR_ROOT/src" && fastly compute build) || die "wasm build failed"
  sources_hash > "$STAMP"      # re-hashed: the build itself may touch generated sources
fi
[[ $REFRESH_ONLY -eq 1 ]] || log "stream-router binary: ${WASM#"$SR_ROOT/"} (built $(date -r "$WASM" '+%Y-%m-%d %H:%M:%S'), sources ${SOURCES:0:12})"

# ---------- generated VCL ----------
if [[ $SKIP_FASTLY -eq 0 ]]; then
  if [[ $REFRESH_VCL -eq 1 || ! -s $VCL_FILE ]]; then
    log "fetching active VCL of Fastly service $FASTLY_SERVICE_ID"
    fastly service vcl describe --service-id="$FASTLY_SERVICE_ID" --version=active --json | jq -r '.Content' > "$VCL_FILE.tmp"
    [[ -s $VCL_FILE.tmp ]] && grep -q 'sub vcl_recv' "$VCL_FILE.tmp" || die "VCL fetch returned nothing usable (is the Fastly CLI authenticated? try: fastly whoami)"
    mv "$VCL_FILE.tmp" "$VCL_FILE"; chmod 600 "$VCL_FILE"
  fi
  log "using generated VCL: $VCL_FILE ($(wc -l < "$VCL_FILE" | tr -d ' ') lines; contains real dictionary keys, keep it local)"
  if ((${#VCL_CHANGES[@]})); then
    python3 "$HERE/vcl-candidate.py" "$VCL_FILE" "$LOCAL/candidate-run.vcl" "${VCL_CHANGES[@]}" >/dev/null \
      || die "could not build the candidate VCL"
    VCL_FILE="$LOCAL/candidate-run.vcl"
    log "candidate VCL: $VCL_FILE (${VCL_CHANGES[*]})"
  fi
  # A VCL with the token_config switch gets a second falco with validation off, so the
  # validation-off cases run next to the others instead of needing a run of their own.
  rm -f "$LOCAL/candidate-off.vcl"
  if grep -q 'table.lookup(token_config' "$VCL_FILE"; then
    python3 "$HERE/vcl-candidate.py" "$VCL_FILE" "$LOCAL/candidate-off.vcl" --table token_config.enabled=false >/dev/null \
      || die "could not build the validation-off VCL"
  fi
  # A VCL with the geo-blocking snippet gets two more falcos with geo on: falco reports every
  # client's country as "unknown", so a whitelist of FR leaves the viewer outside it (third falco)
  # and a whitelist of "unknown" puts it inside, through the same country rule (fourth falco).
  rm -f "$LOCAL/candidate-geo.vcl" "$LOCAL/candidate-geo-in.vcl"
  if grep -q 'table.lookup(geo_config' "$VCL_FILE"; then
    python3 "$HERE/vcl-candidate.py" "$VCL_FILE" "$LOCAL/candidate-geo.vcl" \
      --table geo_config.geo_filter_enabled=true --table geo_config.whitelist_countries=FR >/dev/null \
      || die "could not build the geo-blocking VCL"
    python3 "$HERE/vcl-candidate.py" "$VCL_FILE" "$LOCAL/candidate-geo-in.vcl" \
      --table geo_config.geo_filter_enabled=true --table geo_config.whitelist_countries=unknown >/dev/null \
      || die "could not build the geo-allowed VCL"
  fi
fi

# ---------- CloudFront snapshot ----------
# The counterpart of the VCL fetch: behaviors, published function code and key-value stores come
# from the distribution itself, never from a cdn-video checkout.
if [[ $SKIP_CF -eq 0 ]]; then
  if [[ $REFRESH_CF -eq 1 || ! -s $CF_SNAPSHOT/snapshot.json ]]; then
    log "fetching CloudFront snapshot of $CF_DISTRIBUTION_ID (profile $AWS_PROFILE)"
    python3 "$FIXTURES/fetch_cloudfront.py" --distribution-id "$CF_DISTRIBUTION_ID" \
      --profile "$AWS_PROFILE" --out "$CF_SNAPSHOT" \
      || die "CloudFront snapshot failed (authenticate first: saml2aws login)"
  fi
  if [[ $REFRESH_CF -eq 1 ]]; then
    log "fetching the middle CloudFront snapshot of $CF_MIDDLE_DISTRIBUTION_ID (tiktok trace traces it)"
    python3 "$FIXTURES/fetch_cloudfront.py" --distribution-id "$CF_MIDDLE_DISTRIBUTION_ID" \
      --profile "$AWS_PROFILE" --out "$CF_MIDDLE_SNAPSHOT" \
      || die "middle CloudFront snapshot failed"
  fi
  log "using CloudFront snapshot: $CF_SNAPSHOT ($(jq -r '.functions | length' "$CF_SNAPSHOT/snapshot.json") function(s), stage $(jq -r .stage "$CF_SNAPSHOT/snapshot.json"); holds real store keys, keep it local)"
fi

if [[ $REFRESH_ONLY -eq 1 ]]; then
  log "refresh done (nothing was run)"
  exit 0
fi

# ---------- VoD edges ----------
# The VoD edge cases replay the delivery bundle `tiktok autoconfig` keeps for $VOD_PROFILE (its
# CloudFront edge snapshot and Fastly VCL), to hold the VoD edges to what the live ones guarantee.
VOD_BUNDLE=""
if [[ -s $LOCAL/delivery-selection.json ]]; then
  VOD_PROFILE_FILE=$(jq -r --arg p "$VOD_PROFILE" '.profiles[$p] // empty' "$LOCAL/delivery-selection.json")
  [[ -n $VOD_PROFILE_FILE && -s $VOD_PROFILE_FILE ]] && VOD_BUNDLE=$(dirname "$VOD_PROFILE_FILE")
fi
if [[ -n $VOD_BUNDLE ]]; then
  VOD_CF_EDGE_HOST=$(jq -r .hosts.cloudfront "$VOD_BUNDLE/profile.json")
  VOD_EDGE_HOST=$(jq -r .hosts.fastly "$VOD_BUNDLE/profile.json")
  : "${VOD_PATH:=$(jq -r '.presets[0].path' "$VOD_BUNDLE/profile.json")}"
  log "using the $VOD_PROFILE bundle for the VoD edges: $VOD_BUNDLE"
  VOD_VCL="$VOD_BUNDLE/edge.vcl" VOD_CF_OVERLAY=""
  if [[ -n $VOD_CANDIDATE ]]; then
    # What the cdn-video checkout would deploy on these VoD edges, on top of what is deployed
    python3 "$HERE/vod-candidate.py" "$VOD_CANDIDATE" "$VOD_BUNDLE" "$LOCAL/vod-candidate" \
        "$(cut -d/ -f2 <<<"$VOD_PATH")" "${SID_KEY_REF:-sid_key_bedrock_v1}" "$FIXTURES/secret_store.json" \
      || die "could not build the VoD candidate from $VOD_CANDIDATE"
    VOD_VCL="$LOCAL/vod-candidate/vod-candidate.vcl" VOD_CF_OVERLAY="$LOCAL/vod-candidate/vod-candidate-overlay.json"
    log "VoD candidate from $VOD_CANDIDATE: $VOD_VCL, cf-simulate overlay $VOD_CF_OVERLAY"
  fi
  # As for live: a VoD VCL with the ban tables bans the account the ban case signs for (exp 0 =
  # permanent; "<exp>|<created>" as synced trips falco's strict std.atoi, Fastly reads the digits), and one
  # with the geo snippet gets a second falco with geo on, whitelist FR (falco's viewer is "unknown")
  VOD_TABLES=()
  grep -q 'table.lookup(bl_acct' "$VOD_VCL" && VOD_TABLES+=(--table 'bl_acct.e2e-banned-account=0')
  # A deployed VoD VCL keeps validation off and the real keys: the cases hold it to validation on,
  # with the harness key under the key name the VCL reads (the candidate VCL already has both)
  if [[ -z $VOD_CANDIDATE ]] && grep -q 'table.lookup(token_config' "$VOD_VCL"; then
    VOD_KEY_REF=${SID_KEY_REF:-sid_key_bedrock_v1}
    VOD_TABLES+=(--table token_config.enabled=true
                 --table "jwt_keys.$VOD_KEY_REF=$(jq -r --arg k "$VOD_KEY_REF" '.[$k]' "$FIXTURES/secret_store.json")")
  fi
  if ((${#VOD_TABLES[@]})); then
    python3 "$HERE/vcl-candidate.py" "$VOD_VCL" "$LOCAL/vod-run.vcl" "${VOD_TABLES[@]}" >/dev/null \
      || die "could not add the VoD ban entry and validation tables"
    chmod 600 "$LOCAL/vod-run.vcl"; VOD_VCL="$LOCAL/vod-run.vcl"
  fi
  rm -f "$LOCAL/vod-geo.vcl"
  if grep -q 'table.lookup(geo_config' "$VOD_VCL"; then
    python3 "$HERE/vcl-candidate.py" "$VOD_VCL" "$LOCAL/vod-geo.vcl" \
      --table geo_config.geo_filter_enabled=true --table geo_config.whitelist_countries=FR >/dev/null \
      || die "could not build the VoD geo-blocking VCL"
  fi
else
  log "no $VOD_PROFILE delivery bundle: the VoD edge cases are skipped (prepare one with: tiktok autoconfig --profile $VOD_PROFILE)"
fi

# ---------- loopback alias (only when emulating a non-127.x client) ----------
if [[ $CLIENT_IP != 127.* ]]; then
  if ! ifconfig lo0 | grep -q "inet $CLIENT_IP "; then
    log "adding loopback alias $CLIENT_IP (sudo)"; sudo ifconfig lo0 alias "$CLIENT_IP" up; ALIAS_ADDED=1
  fi
  grep -q "\"$CLIENT_IP\"" "$FIXTURES/geolocation.json" || log "warning: $CLIENT_IP has no entry in fixtures/geolocation.json; geo-based routing rules will not see a country"
fi

# ---------- servers ----------
nc -z "$CLIENT_IP" "$SR_PORT" 2>/dev/null && die "port $CLIENT_IP:$SR_PORT is already in use (a kept-alive run? stop it with: tiktok stop)"
log "starting stream-router on $CLIENT_IP:$SR_PORT (fastly compute serve --env test)"
( cd "$SR_ROOT/src" && exec fastly compute serve --env test --skip-build --addr "$CLIENT_IP:$SR_PORT" ) > "$LOCAL/stream-router.log" 2>&1 &
SR_PID=$!
wait_port "$CLIENT_IP" "$SR_PORT" 90 || { tail -20 "$LOCAL/stream-router.log" >&2; die "stream-router did not come up"; }

if [[ $SKIP_FASTLY -eq 0 ]]; then
  nc -z 127.0.0.1 "$FALCO_PORT" 2>/dev/null && die "port $FALCO_PORT is already in use (falco simulate cannot change it; try: tiktok stop)"
  log "starting falco simulate${PROXY:+ }$([[ $PROXY -eq 1 ]] && echo '--proxy (requests reach the staging origin)')"
  ( cd "$LOCAL" && exec falco simulate $([[ $PROXY -eq 1 ]] && echo --proxy) "$VCL_FILE" ) > "$LOCAL/falco.log" 2>&1 &
  FALCO_PID=$!
  wait_port 127.0.0.1 "$FALCO_PORT" 30 || { tail -20 "$LOCAL/falco.log" >&2; die "falco simulate did not come up"; }
  if [[ -s $LOCAL/candidate-off.vcl ]]; then
    nc -z 127.0.0.1 "$FALCO_OFF_PORT" 2>/dev/null && die "port $FALCO_OFF_PORT is already in use (try: tiktok stop)"
    mkdir -p "$LOCAL/falco-off" && printf 'simulator:\n  port: %s\n' "$FALCO_OFF_PORT" > "$LOCAL/falco-off/.falco.yaml"
    log "starting falco (token_config.enabled=false) on 127.0.0.1:$FALCO_OFF_PORT"
    ( cd "$LOCAL/falco-off" && exec falco simulate $([[ $PROXY -eq 1 ]] && echo --proxy) "$LOCAL/candidate-off.vcl" ) > "$LOCAL/falco-off.log" 2>&1 &
    FALCO_OFF_PID=$!
    wait_port 127.0.0.1 "$FALCO_OFF_PORT" 30 || { tail -20 "$LOCAL/falco-off.log" >&2; die "falco (validation off) did not come up"; }
  fi
  if [[ -s $LOCAL/candidate-geo.vcl ]]; then
    nc -z 127.0.0.1 "$FALCO_GEO_PORT" 2>/dev/null && die "port $FALCO_GEO_PORT is already in use (try: tiktok stop)"
    mkdir -p "$LOCAL/falco-geo" && printf 'simulator:\n  port: %s\n' "$FALCO_GEO_PORT" > "$LOCAL/falco-geo/.falco.yaml"
    log "starting falco (geo_config whitelist FR, viewer outside it) on 127.0.0.1:$FALCO_GEO_PORT"
    ( cd "$LOCAL/falco-geo" && exec falco simulate $([[ $PROXY -eq 1 ]] && echo --proxy) "$LOCAL/candidate-geo.vcl" ) > "$LOCAL/falco-geo.log" 2>&1 &
    FALCO_GEO_PID=$!
    wait_port 127.0.0.1 "$FALCO_GEO_PORT" 30 || { tail -20 "$LOCAL/falco-geo.log" >&2; die "falco (geo-blocking) did not come up"; }
  fi
  if [[ -s $LOCAL/candidate-geo-in.vcl ]]; then
    nc -z 127.0.0.1 "$FALCO_GEO_IN_PORT" 2>/dev/null && die "port $FALCO_GEO_IN_PORT is already in use (try: tiktok stop)"
    mkdir -p "$LOCAL/falco-geo-in" && printf 'simulator:\n  port: %s\n' "$FALCO_GEO_IN_PORT" > "$LOCAL/falco-geo-in/.falco.yaml"
    log "starting falco (geo_config whitelist unknown, viewer inside it) on 127.0.0.1:$FALCO_GEO_IN_PORT"
    ( cd "$LOCAL/falco-geo-in" && exec falco simulate $([[ $PROXY -eq 1 ]] && echo --proxy) "$LOCAL/candidate-geo-in.vcl" ) > "$LOCAL/falco-geo-in.log" 2>&1 &
    FALCO_GEO_IN_PID=$!
    wait_port 127.0.0.1 "$FALCO_GEO_IN_PORT" 30 || { tail -20 "$LOCAL/falco-geo-in.log" >&2; die "falco (geo-allowed) did not come up"; }
  fi
  if [[ -n $VOD_BUNDLE ]]; then
    nc -z 127.0.0.1 "$VOD_FALCO_PORT" 2>/dev/null && die "port $VOD_FALCO_PORT is already in use (try: tiktok stop)"
    mkdir -p "$LOCAL/falco-vod" && printf 'simulator:\n  port: %s\n' "$VOD_FALCO_PORT" > "$LOCAL/falco-vod/.falco.yaml"
    log "starting falco on the VoD VCL ($VOD_EDGE_HOST) on 127.0.0.1:$VOD_FALCO_PORT"
    ( cd "$LOCAL/falco-vod" && exec falco simulate $([[ $PROXY -eq 1 ]] && echo --proxy) "$VOD_VCL" ) > "$LOCAL/falco-vod.log" 2>&1 &
    VOD_FALCO_PID=$!
    wait_port 127.0.0.1 "$VOD_FALCO_PORT" 30 || { tail -20 "$LOCAL/falco-vod.log" >&2; die "falco (VoD) did not come up"; }
    if [[ -s $LOCAL/vod-geo.vcl ]]; then
      nc -z 127.0.0.1 "$VOD_FALCO_GEO_PORT" 2>/dev/null && die "port $VOD_FALCO_GEO_PORT is already in use (try: tiktok stop)"
      mkdir -p "$LOCAL/falco-vod-geo" && printf 'simulator:\n  port: %s\n' "$VOD_FALCO_GEO_PORT" > "$LOCAL/falco-vod-geo/.falco.yaml"
      log "starting falco on the VoD VCL, geo_config whitelist FR (viewer outside it), on 127.0.0.1:$VOD_FALCO_GEO_PORT"
      ( cd "$LOCAL/falco-vod-geo" && exec falco simulate $([[ $PROXY -eq 1 ]] && echo --proxy) "$LOCAL/vod-geo.vcl" ) > "$LOCAL/falco-vod-geo.log" 2>&1 &
      VOD_FALCO_GEO_PID=$!
      wait_port 127.0.0.1 "$VOD_FALCO_GEO_PORT" 30 || { tail -20 "$LOCAL/falco-vod-geo.log" >&2; die "falco (VoD geo) did not come up"; }
    fi
  fi
fi

if [[ $SKIP_CF -eq 0 ]]; then
  nc -z 127.0.0.1 "$CF_PORT" 2>/dev/null && die "port $CF_PORT is already in use (try: tiktok stop)"
  [[ -z $CF_FUNCTION || -s $CF_FUNCTION ]] || die "--cf-function: no such file: $CF_FUNCTION"
  log "starting cf-simulate on 127.0.0.1:$CF_PORT$([[ $PROXY -eq 1 ]] && echo ' --proxy (requests reach the real origins)')${CF_FUNCTION:+ with local function $CF_FUNCTION}$( ((${#CF_KVS_SET[@]})) && echo " (${CF_KVS_SET[*]})")"
  ( exec node "$HERE/cf-simulate.js" --snapshot "$CF_SNAPSHOT" --port "$CF_PORT" --host "$CF_EDGE_HOST" \
      $([[ $PROXY -eq 1 ]] && echo --proxy) ${CF_FUNCTION:+--function "$CF_FUNCTION"} \
      "${CF_KVS_SET[@]+"${CF_KVS_SET[@]}"}" ) > "$LOCAL/cf-simulate.log" 2>&1 &
  CF_PID=$!
  wait_port 127.0.0.1 "$CF_PORT" 30 || { tail -20 "$LOCAL/cf-simulate.log" >&2; die "cf-simulate did not come up"; }
  if [[ -n $VOD_BUNDLE ]]; then
    nc -z 127.0.0.1 "$VOD_CF_PORT" 2>/dev/null && die "port $VOD_CF_PORT is already in use (try: tiktok stop)"
    log "starting cf-simulate on the VoD edge ($VOD_CF_EDGE_HOST) on 127.0.0.1:$VOD_CF_PORT${VOD_CF_OVERLAY:+ with overlay $VOD_CF_OVERLAY}"
    ( exec node "$HERE/cf-simulate.js" --snapshot "$VOD_BUNDLE/cloudfront-edge" --port "$VOD_CF_PORT" \
        --host "$VOD_CF_EDGE_HOST" $([[ $PROXY -eq 1 ]] && echo --proxy) ${VOD_CF_OVERLAY:+--overlay "$VOD_CF_OVERLAY"} ) > "$LOCAL/cf-simulate-vod.log" 2>&1 &
    VOD_CF_PID=$!
    wait_port 127.0.0.1 "$VOD_CF_PORT" 30 || { tail -20 "$LOCAL/cf-simulate-vod.log" >&2; die "cf-simulate (VoD) did not come up"; }
  fi
fi

# ---------- tests ----------
# The environment axis, chosen once and held constant: a green table means little without it, and
# a pass in trace mode is a different claim from a pass in proxy mode. Carried into every record
# of last-run.json and printed in the result-table header.
if [[ $SKIP_FASTLY -eq 1 ]]; then FALCO_MODE=off
elif [[ $PROXY -eq 1 ]];      then FALCO_MODE=proxy
else                               FALCO_MODE=trace
fi
if [[ $SKIP_FASTLY -eq 1 ]]; then VCL_MODE=skipped
elif [[ $REFRESH_VCL -eq 1 ]]; then VCL_MODE=refreshed
else                                VCL_MODE=cached
fi
export E2E_SETTINGS=$(jq -cn \
  --arg client_ip "$CLIENT_IP" --arg path "$E2E_PATH" --arg channel "$(cut -d/ -f5 <<<"$E2E_PATH")" \
  --arg falco "$FALCO_MODE" --arg vcl "$VCL_MODE" --arg overlay "$CONFIG_OVERLAY" \
  --arg cf "$([[ $SKIP_CF -eq 1 ]] && echo off || ([[ $PROXY -eq 1 ]] && echo proxy || echo trace))" \
  --arg minter "$E2E_MINTER" \
  --arg edge_host "$EDGE_HOST" --arg service "$FASTLY_SERVICE_ID" \
  --arg distribution "$([[ $SKIP_CF -eq 1 ]] && echo '' || echo "$CF_DISTRIBUTION_ID")" \
  --arg cf_function "$CF_FUNCTION" \
  --arg vcl_changes "$(for a in "${VCL_CHANGES[@]+"${VCL_CHANGES[@]}"}"; do [[ $a == --* ]] || printf '%s ' "$(basename "$a")"; done)" \
  --arg cf_kvs "$(for a in "${CF_KVS_SET[@]+"${CF_KVS_SET[@]}"}"; do [[ $a == --kvs-set ]] || printf '%s ' "${a%%=*}"; done)" \
  '{client_ip:$client_ip,path:$path,channel:$channel,falco:$falco,vcl:$vcl,overlay:$overlay,cf:$cf,minter:$minter,edge_host:$edge_host,fastly_service:$service,cf_distribution:$distribution,cf_function:$cf_function,vcl_changes:($vcl_changes|rtrimstr(" ")),cf_kvs:($cf_kvs|rtrimstr(" "))}')

log "running e2e suite (path=$E2E_PATH client_ip=$CLIENT_IP)"
export SR_URL="http://$CLIENT_IP:$SR_PORT" E2E_PATH CLIENT_IP EDGE_HOST CF_EDGE_HOST CF_SNAPSHOT
export FALCO_URL=$([[ $SKIP_FASTLY -eq 0 ]] && echo "http://127.0.0.1:$FALCO_PORT" || echo "")
export FALCO_OFF_URL=$([[ -n $FALCO_OFF_PID ]] && echo "http://127.0.0.1:$FALCO_OFF_PORT" || echo "")
export FALCO_GEO_URL=$([[ -n $FALCO_GEO_PID ]] && echo "http://127.0.0.1:$FALCO_GEO_PORT" || echo "")
export FALCO_GEO_IN_URL=$([[ -n $FALCO_GEO_IN_PID ]] && echo "http://127.0.0.1:$FALCO_GEO_IN_PORT" || echo "")
export CF_URL=$([[ $SKIP_CF -eq 0 ]] && echo "http://127.0.0.1:$CF_PORT" || echo "")
export VOD_CF_URL=$([[ -n $VOD_CF_PID ]] && echo "http://127.0.0.1:$VOD_CF_PORT" || echo "")
export VOD_FALCO_URL=$([[ -n $VOD_FALCO_PID ]] && echo "http://127.0.0.1:$VOD_FALCO_PORT" || echo "")
export VOD_FALCO_GEO_URL=$([[ -n $VOD_FALCO_GEO_PID ]] && echo "http://127.0.0.1:$VOD_FALCO_GEO_PORT" || echo "")
[[ -n $VOD_BUNDLE ]] && export VOD_CF_EDGE_HOST VOD_EDGE_HOST VOD_PATH
export E2E_PROXY=$PROXY E2E_SKIP_CF=$SKIP_CF ARTIFACT_DIR="$LOCAL" SECRET_STORE="$FIXTURES/secret_store.json" E2E_RESULT_JSON="$LOCAL/last-run.json"
export CDN_HOSTS_FILE="$FIXTURES/${CONFIG_OVERLAY:-configs}/cfg_cdnHosts.json"
python3 "$HERE/e2e_test.py" -v "${TEST_ARGS[@]+"${TEST_ARGS[@]}"}"
