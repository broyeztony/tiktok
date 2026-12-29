# Shell helpers of plan-canary-protected-edges-{videoland,m6web}-prod.md. Self-contained: no other file to source.
# canary-videoland-prod.env sets the variables of A.0, then sources this file. Load the env file, not this one.
# Run the functions from a cdn-video checkout: kvscheck and kvssid read .cloud/terraform/60_cloudfront/vars/$WS.tfvars.
# Reads: WS AWSP CFCONF DOM P SR LSR PLSR SRCS KVS ARN, and the edge IDs FS FL FN FNL CFP CFL CFN CFNL.
# Optional (m6web): HS (host suffix of the edges), CDNH (suffix of the SR cdnHost names), LEGACY_CDNS.
# Writes (prod): cftoken, fdictset and edgetoken only. The other functions only read.
# The Fastly key goes in the environment (FASTLY_API_KEY_PROD on *-prod, else FASTLY_API_KEY), never on argv.
# Copied from cdn-video .knowledge/prod-helpers.sh (the functions the plan uses) and .knowledge/ROLLOUT/canary-helpers.sh.

# --- from prod-helpers.sh ---
_fpk() { [ -n "$FASTLY_API_KEY_PROD" ] && [ "$FASTLY_API_KEY_PROD" != "$FASTLY_API_KEY" ] ||
  { echo "FASTLY_API_KEY_PROD absente ou égale à la clé staging : STOP" >&2; return 1; }; }
# Fastly key for a workspace: the prod key on *-prod, else FASTLY_API_KEY.
_fkey() { case $1 in *-prod) _fpk && printf %s "$FASTLY_API_KEY_PROD";; *) printf %s "$FASTLY_API_KEY";; esac; }

# mfa [profil]... : sessions AWS (défaut : les 3 comptes prod + le bucket d'état).
mfa() { local p ps=("$@"); [ $# -gt 0 ] || ps=(videoland-prod rtlde-prod 6cloud-prod bedrock-video-staging)
  for p in "${ps[@]}"; do
  printf '%-22s %s\n' "$p" "$(AWS_PAGER= aws --profile "$p" sts get-caller-identity --query Account --output text </dev/null 2>&1 | tail -1)"; done
  [ -z "$CFCONF" ] || printf '%-22s %s\n' "$AWSP (techlead)" "$(_tlok 2>&1 && echo ok)"; }

# locks : verrous Terraform posés sur un état prod (doit être vide avant de commencer).
locks() { AWS_PAGER= aws --profile bedrock-video-staging dynamodb scan --table-name terraform-bedrock-video-locks --region eu-west-1 \
  --output text --filter-expression 'attribute_exists(Info) AND contains(LockID, :p)' \
  --expression-attribute-values '{":p":{"S":"-prod/"}}' --query 'Items[].[LockID.S, Info.S]' </dev/null | cut -c1-220; }

# kvscheck <ws> : chaque KVS protégée du compte a token_config enabled=true (sinon l'edge CF protégé laisse tout passer).
kvscheck() {
  local root p arn ok=1 v; root=$(git rev-parse --show-toplevel) || return 1
  p=$(awk -F'"' '/^aws_profile/{print $2}' "$root/.cloud/terraform/60_cloudfront/vars/$1.tfvars")
  for arn in $(AWS_PAGER= aws --profile $p --region us-east-1 cloudfront list-key-value-stores --output text \
      --query "KeyValueStoreList.Items[?contains(Name,'protected')].ARN" </dev/null); do
    v=$(AWS_PAGER= aws --profile $p --region us-east-1 cloudfront-keyvaluestore get-key --kvs-arn $arn --key token_config \
      --query Value --output text </dev/null 2>/dev/null | jq -r .enabled 2>/dev/null)
    echo "${arn##*/} token_config.enabled=${v:-absent}"; [ "$v" = true ] || ok=0
  done
  [ $ok = 1 ] && echo "KVS : OK" || echo "KVS : ÉCHEC : STOP"
}

# Fastly, services prod. _fdict <sid> <version> <dict> : ID du dictionnaire. _fitem <sid> <dict_id> <key> : valeur.
_fdict() { fapi "https://api.fastly.com/service/$1/version/$2/dictionary/$3" | jq -r '.id // empty'; }
_fitem() { fapi "https://api.fastly.com/service/$1/dictionary/$2/items" | jq -r --arg k "$3" 'map(select(.item_key == $k))[0].item_value // "absent"'; }
_fver() { fapi "https://api.fastly.com/service/$1/details" | jq -r .active_version.number; }

# fsecrets <store_id> : noms des entrées d'un secret store prod (jamais les valeurs).
fsecrets() { fapi "https://api.fastly.com/resources/stores/secret/$1/secrets?limit=200" | jq -r '[.data[]?.name] | sort | join(" ")'; }

# kvssid <ws> : pour chaque KVS edge du compte, les clés sid_key_* présentes (noms seulement).
kvssid() { local root p n arn; root=$(git rev-parse --show-toplevel) || return 1
  p=$(awk -F'"' '/^aws_profile/{print $2}' "$root/.cloud/terraform/60_cloudfront/vars/$1.tfvars")
  AWS_PAGER= aws --profile $p --region us-east-1 cloudfront list-key-value-stores --output text \
    --query "KeyValueStoreList.Items[?contains(Name,'edge-kvs')].[Name,ARN]" </dev/null | while read -r n arn; do
    printf '%-60s %s\n' "$n" "$(AWS_PAGER= aws --profile $p --region us-east-1 cloudfront-keyvaluestore list-keys --kvs-arn $arn \
      --output text --query "Items[?starts_with(Key,'sid_key')].Key" </dev/null | tr '\t' ' ')"
  done; }

# fastlycheck <sid>... : version active, token_config.enabled, geo_filter_enabled, nombre de clés jwt_keys (jamais les valeurs).
fastlycheck() { local s v id
  for s in "$@"; do
    v=$(_fver $s); printf '%s v%s' $s $v
    id=$(_fdict $s $v token_config); [ -n "$id" ] && printf ' enabled=%s' "$(_fitem $s $id enabled)" || printf ' token_config=absent'
    id=$(_fdict $s $v geo_config); [ -n "$id" ] && printf ' geo_filter_enabled=%s' "$(_fitem $s $id geo_filter_enabled)" || printf ' geo_config=absent'
    id=$(_fdict $s $v jwt_keys); [ -n "$id" ] && printf ' jwt_keys=%s clés' "$(fapi "https://api.fastly.com/service/$s/dictionary/$id/items" | jq length)" || printf ' jwt_keys=absent'
    echo
  done; }

# fdictset <sid> <dict> <key> <value> : ÉCRITURE PROD. Item d'un dictionnaire de la version active (sans nouvelle version).
fdictset() { local v id; v=$(_fver $1); id=$(_fdict $1 $v $2)
  [ -n "$id" ] || { echo "$1 : pas de dictionnaire $2 en v$v : STOP"; return 1; }
  fapi -X PUT --data-urlencode "item_value=$4" "https://api.fastly.com/service/$1/dictionary/$id/item/$3" \
    | jq -r --arg s $1 '"\($s) \(.item_key)=\(.item_value)"'; }


# probe <url>... : code HTTP + début du corps, hôte résolu via 8.8.8.8 (pas le cache DNS local).
probe() { local u h ip
  for u in "$@"; do h=${u#*://}; h=${h%%/*}; ip=$(dig +short @8.8.8.8 $h | grep -E '^[0-9.]+$' | tail -1)
    curl -s --resolve $h:443:$ip --resolve $h:80:$ip -w '\n%{http_code}' "$u" \
      | awk -v n=$h '{b[NR]=$0} END {printf "%-50s %s %.45s\n", n, b[NR], b[1]}'
  done; }

# --- from canary-helpers.sh ---
# fapi <curl args>... : Fastly API with the key of $WS: FASTLY_API_KEY_PROD on *-prod, else FASTLY_API_KEY.
# It replaces the prod-only fapi of prod-helpers.sh, so fastlycheck, fdictset and fsecrets also work on staging.
fapi() { local k
  [ -n "$WS" ] || { echo "WS is not set: STOP" >&2; return 1; }
  k=$(_fkey "$WS") || return 1
  printf 'header = "Fastly-Key: %s"\n' "$k" | curl -s -K - "$@"; }

# srcfg <key> : one key of the SR config store $SRCS (cfg, cfg:live, cfg:cdnHosts, ...), as JSON.
srcfg() { local k; k=$(_fkey "$WS") || return 1
  FASTLY_API_TOKEN="$k" fastly config-store-entry describe --store-id "$SRCS" --key "$1" --json </dev/null | jq -r .item_value | jq .; }

# _wargs [--env=prod|staging] [pct] : sets WS, SRCS and pct of the caller (declare them local there).
# --env picks the SR config store and the Fastly key. With no --env, the caller keeps $SRCS and $WS of the env file.
_wargs() { local a; for a in "$@"; do case $a in
    --env=prod) WS=videoland-prod SRCS=3SrYGTFza8ir2vySpXNnL1;;
    --env=staging) WS=videoland-staging SRCS=DPGaUHp1ThHo4oXoCLg1b7;;
    -*) echo "usage: ${FUNCNAME[1]:-$funcstack[2]} [--env=prod|staging] [pct]" >&2; return 1;;
    *) pct=$a;;
  esac; done
  [ -n "$SRCS" ] && [ -n "$WS" ] || { echo "no env: use --env=prod or --env=staging" >&2; return 1; }; }

# _wpool <pct> : the default pool of cfg:live for $WS at <pct> % on the protected edges, as JSON.
# The protected hosts get pct each, the normal hosts share 2 x (100-pct): the share of each list is pct.
# The normal host names differ: edge-cf$CDNH (prod; CDNH=-live by default), edge-cf.live.staging.videoland.bedrock.tech
# (staging). LEGACY_CDNS: the CDNs of the normal legacy hosts ("cf fastly" by default; m6web: "cf").
# Example (m6web, 1): legacyHosts legacy-edge-cf-m6web-live=198, protected-legacy-edge-{cf,fastly}-m6web-live=1 each.
_wpool() { case $1 in ''|*[!0-9]*) echo "usage: weights [--env=prod|staging] <0-100>" >&2; return 1;; esac
  [ "$1" -le 100 ] || { echo "usage: weights [--env=prod|staging] <0-100>" >&2; return 1; }
  jq -n --argjson p "$1" --arg ws "$WS" --arg s "${CDNH:--live}" --arg lc "${LEGACY_CDNS:-cf fastly}" '
    def n($x; $e): if $ws == "videoland-staging"
      then "\($x)edge-\($e).live.staging.videoland.bedrock.tech" else "\($x)edge-\($e)\($s)" end;
    def l($x; $cdns): [$cdns[] | {cdnHost: n($x; .), weight: (2 * (100 - $p) / ($cdns | length))}]
      + [("cf", "fastly") | {cdnHost: "protected-\($x)edge-\(.)\($s)", weight: $p}];
    {hosts: l(""; ["cf", "fastly"]), legacyHosts: l("legacy-"; $lc | split(" "))}'; }

# weights [--env=prod|staging] <pct> : prints "hosts" and "legacyHosts" of cdnPools.default for <pct> %, to paste
# in Video Tools (cfg:live). It does not write: Video Tools stays the source. After the deploy, run weightcheck <pct>.
weights() { local WS=$WS SRCS=$SRCS pct j; _wargs "$@" || return 1
  j=$(_wpool "$pct") || return 1
  printf %s "$j" | jq -r '[to_entries[] | "\"\(.key)\": [\n  \(.value | map(tojson) | join(",\n  "))\n]"] | join(",\n")'; }

# weightcheck [--env=prod|staging] [pct] : prints the weights of cdnPools.default in cfg:live (SR rtlnl live), and the
# protected share of each list. With pct, it also compares them with weights <pct>: OK or WRONG per list, exit 0 = OK.
weightcheck() { local WS=$WS SRCS=$SRCS pct e o; _wargs "$@" || return 1
  e=null; [ -z "$pct" ] || e=$(_wpool "$pct") || return 1
  o=$(srcfg cfg:live | jq -r --argjson e "$e" --arg ws "$WS" --arg cs "$SRCS" 'def m: map({(.cdnHost): .weight}) | add // {};
    .cdnPools.default as $d | "\($ws) cfg:live (store \($cs)) cdnPools.default",
    (("hosts", "legacyHosts") as $k | ($d[$k] // []) as $l | ($l | m) as $got
     | ([$l[].weight] | add // 0) as $all | ([$l[] | select(.cdnHost | startswith("protected-")) | .weight] | add // 0) as $pro
     | "  \($k): \($l | map("\(.cdnHost)=\(.weight)") | join(" ")) (protected \(if $all > 0 then $pro * 100 / $all else 0 end) %)",
       (if $e == null then empty elif $got == ($e[$k] | m) then "  \($k) at \($e[$k][-1].weight) %: OK"
        else "  \($k) at \($e[$k][-1].weight) %: WRONG, expected \($e[$k] | m | tojson)" end))')
  [ -n "$o" ] || { echo "cannot read cfg:live: STOP" >&2; return 1; }
  echo "$o"; case $o in *WRONG*) return 1;; esac; }

# kvsarn : sets ARN to the KVS named $KVS. protected-edge-cf and protected-legacy-edge-cf share this KVS.
kvsarn() {
  ARN=$(AWS_PAGER= aws --profile "$AWSP" --region us-east-1 cloudfront list-key-value-stores --output text \
    --query "KeyValueStoreList.Items[?Name=='$KVS'].ARN" </dev/null)
  case $ARN in arn:aws:cloudfront::*) echo "ARN=$ARN";; *) echo "no KVS $KVS: STOP" >&2; ARN=; return 1;; esac; }

# cftoken true|false : WRITE. token_config.enabled in the KVS $ARN (both CloudFront protected edges at once).
# Keeps the other fields of the current value. It runs as techleadvideo: AWS_CONFIG_FILE=$CFCONF, where the
# profile $AWSP assumes techleadvideo (techvideo has no PutKey). The other functions stay on techvideo.
_awstl() { [ -r "$CFCONF" ] || { echo "CFCONF ($CFCONF) is not readable: STOP" >&2; return 1; }
  AWS_CONFIG_FILE="$CFCONF" AWS_PAGER= aws --profile "$AWSP" --region us-east-1 cloudfront-keyvaluestore "$@" </dev/null; }
# _tlok : the techlead session of $CFCONF is valid. stderr stays captured: an expired saml2aws session prints an
# MFA prompt that cannot be answered (stdin is /dev/null) and its cursor queries leave ";211R" on the shell line.
_tlok() { AWS_CONFIG_FILE="$CFCONF" AWS_PAGER= aws --profile "$AWSP" sts get-caller-identity --output text </dev/null >/dev/null 2>&1 ||
  { echo "techlead session expired: run saml2aws login --role arn:aws:iam::794815120048:role/OktaRoleForTechLeadVideo --profile bastion-techlead, then again: STOP" >&2; return 1; }; }
cftoken() { local v etag
  case $1 in true|false) ;; *) echo "usage: cftoken true|false" >&2; return 1;; esac
  [ -n "$ARN" ] || { echo "ARN is not set (run kvsarn): STOP" >&2; return 1; }
  _tlok || return 1
  v=$(_awstl get-key --kvs-arn "$ARN" --key token_config --query Value --output text) || return 1
  v=$(printf %s "$v" | jq -ce --argjson e "$1" '.enabled = $e') || { echo "token_config is not JSON: STOP" >&2; return 1; }
  etag=$(_awstl describe-key-value-store --kvs-arn "$ARN" --query ETag --output text) || return 1
  _awstl put-key --kvs-arn "$ARN" --key token_config --value "$v" --if-match "$etag" --query ItemCount --output text; }

# pe : HTTP code and start of the body of the 4 protected edges for $P (no SID).
# 5th line: protected-legacy-edge-cf over plain HTTP (legacy devices). HS: the host suffix (default .$DOM).
pe() { local h=${HS:-.$DOM}; probe https://protected{,-legacy}-edge-{cf,fastly}$h$P http://protected-legacy-edge-cf$h$P; }

# jwtd [jwt] : the header and the claims of a JWT (default: $SRTOKEN), and its minutes to expiry.
# It does not check the signature.
jwtd() { printf %s "${1:-$SRTOKEN}" | tr '_-' '/+' |
  jq -R 'split(".") | (.[1] | @base64d | fromjson) as $c | {header: (.[0] | @base64d | fromjson), claims: $c,
    expires_in_min: ((($c.exp // 0) - now) / 60 | floor)}'; }

# SRTOKEN (phase 7): a srtoken from a player on your network, for the channel $P. The SR binds it to the path
# (r_hash) and to your /24 subnet (geo.ip). srtest, sidtest, sharetest and soak add it to their SR requests when it is set.
# To test with no srtoken: (unset SRTOKEN; srtest).
# srtokenset [srtoken] : sets SRTOKEN (from the argument, else from a prompt), then prints it decoded (jwtd).
srtokenset() { local t=$1 m
  [ -n "$t" ] || { printf 'srtoken: ' >&2; read -r t; }
  m=$(jwtd "$t" 2>/dev/null | jq -r .expires_in_min)
  case $m in -*|''|null) echo "not a valid srtoken, or expired: SRTOKEN unset" >&2; SRTOKEN=; return 1;; esac
  SRTOKEN=$t; jwtd; }
# _sr <url> [curl args]... : curl on an SR URL, with &srtoken=$SRTOKEN when SRTOKEN is set.
_sr() { local u=$1; shift
  if [ -n "$SRTOKEN" ]; then case $u in *\?*) u="$u&srtoken=$SRTOKEN";; *) u="$u?srtoken=$SRTOKEN";; esac; fi
  curl "$@" "$u"; }

# srtest : SR answer on sr, legacy-sr and proxylegacy-sr, without and with ?platform=canary-*:
# code, host of the Location, and "SID" if the Location path has a SID before /out/v1/.
srtest() { local s q r loc h t
  { printf 'REQUEST\tCODE\tEDGE\tSID\n'
  for s in "$SR" "$LSR" "$PLSR"; do for q in "" "?platform=canary-cf" "?platform=canary-fastly"; do
    r=$(_sr "$s$P$q" -s -o /dev/null -m 10 -w '%{http_code} %{redirect_url}')
    loc=${r#* }; h=${loc#*://}; h=${h%%/*}; t=${loc#*://*/}
    case $t in out/v1/*) t="no SID";; */out/v1/*) t=SID;; *) t="?";; esac
    printf '%s\t%s\t%s\t%s\n' "${s#*://}$q" "${r%% *}" "$h" "$t"
  done; done; } | column -t -s $'\t'; }

# sidtest : for each of the 4 protected edges (by ?platform=canary-*, on sr and legacy-sr), the code with a
# valid SID, with no SID and with a bad SID, and the SID TTL (exp - iat). The next line has the SID claims:
# accountid and deviceid come from the srtoken, so they are empty before phase 7.
# The bad SID changes the first character of the signature: a change of the last one can decode to the same bytes.
sidtest() { local s e u o sid bad
  for s in "$SR" "$LSR"; do for e in cf fastly; do
    u=$(_sr "$s$P?platform=canary-$e" -s -o /dev/null -m 10 -w '%{redirect_url}')
    case $u in http*://*/*/out/v1/*) ;; *) echo "${s#*://} canary-$e: no SID in the 302: STOP"; continue;; esac
    o=${u%%/out/v1/*}; sid=${o##*/}; o=${o%/*}
    bad=$(printf %s "$sid" | awk -F. -v OFS=. '{c=substr($3,1,1); $3=(c=="A"?"B":"A") substr($3,2); print}')
    printf '%-52s valid=%s none=%s bad=%s %s\n' "${o#*://}" \
      "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$u")" \
      "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$o$P")" \
      "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$o/$bad$P")" \
      "$(jwtd "$sid" | jq -r '"ttl=\(.claims.exp - .claims.iat)"')"
    printf '  %s\n' "$(jwtd "$sid" | jq -c .claims)"
  done; done; }

# sharetest [n] [sr_url] : n requests (default 1000) to the SR ($SR, or $LSR for the legacy pool) with
# ?random_seed=true (a new hash seed per request), then the count of 302 per edge host.
# 10 requests/s at most: the SR rate limit is 30 requests/s for 60 s, then a penalty of 300 s.
sharetest() { local n=${1:-1000} b=${2:-$SR} i
  for i in $(seq "$n"); do _sr "$b$P?random_seed=true" -s -o /dev/null -m 10 -w '%{redirect_url}\n'; sleep 0.1; done \
    | awk -F/ '{print $3}' | sort | uniq -c; }

# canarystats [hours] : for each edge, the last N hours (default 1): CloudFront requests and mean 4xx/5xx rates (%),
# Fastly requests, 403 and 5xx. Compare each protected edge with its normal edge (protected / normal, protected-legacy / legacy).
canarystats() { local h=${1:-1} x
  for x in protected=$CFP normal=$CFN protected-legacy=$CFL legacy=$CFNL; do
    printf 'cf     %-17s %-15s requests=%s 4xx%%=%s 5xx%%=%s\n' "${x%%=*}" "${x#*=}" "$(_cfm "${x#*=}" Requests Sum "$h")" \
      "$(_cfm "${x#*=}" 4xxErrorRate Average "$h")" "$(_cfm "${x#*=}" 5xxErrorRate Average "$h")"
  done
  for x in protected=$FS normal=$FN protected-legacy=$FL legacy=$FNL; do
    fapi "https://api.fastly.com/stats/service/${x#*=}?from=$h%20hours%20ago&by=minute" | jq -r --arg n "${x%%=*}" --arg s "${x#*=}" \
      '[.data[]?] | "fastly \($n) \($s) requests=\(map(.requests)|add) status_403=\(map(.status_403)|add) status_5xx=\(map(.status_5xx)|add)"'
  done; }
_cfm() { AWS_PAGER= aws --profile "$AWSP" --region us-east-1 cloudwatch get-metric-statistics --namespace AWS/CloudFront \
  --metric-name "$2" --dimensions Name=DistributionId,Value="$1" Name=Region,Value=Global --statistics "$3" \
  --period $(( $4 * 3600 )) --start-time "$(date -u -v-"$4"H +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
  --query "Datapoints[0].$3" --output text </dev/null; }

# edgestate : token_config of the 4 protected edges, as the APIs give it (a POP can serve the old value for about 1 min).
edgestate() { local s v id
  [ -n "$ARN" ] || kvsarn >/dev/null || return 1
  printf '%-44s %s\n' "cf protected + protected-legacy (1 KVS)" "$(AWS_PAGER= aws --profile "$AWSP" --region us-east-1 \
    cloudfront-keyvaluestore get-key --kvs-arn "$ARN" --key token_config --query Value --output text </dev/null)"
  for s in protected=$FS protected-legacy=$FL; do
    v=$(_fver "${s#*=}"); id=$(_fdict "${s#*=}" "$v" token_config)
    printf '%-44s enabled=%s\n' "fastly ${s%%=*} ${s#*=} v$v" "$([ -n "$id" ] && _fitem "${s#*=}" "$id" enabled || echo 'absent: no token_config dict')"
  done; }

# edgetoken true|false : WRITE. token_config.enabled on the 4 protected edges at once (2 Fastly dicts, 1 KVS), then edgestate.
# It does all 3 writes even if one fails: in a rollback, a failure on one edge must not stop the others.
edgetoken() {
  case $1 in true|false) ;; *) echo "usage: edgetoken true|false" >&2; return 1;; esac
  [ -n "$ARN" ] || kvsarn >/dev/null
  # before any write: else Fastly changes and CloudFront does not (the 4 edges out of step)
  _tlok || return 1
  fdictset "$FS" token_config enabled "$1"
  fdictset "$FL" token_config enabled "$1"
  printf 'cftoken %s: items=%s\n' "$1" "$(cftoken "$1")"
  edgestate
  echo "the POPs take up to about 1 min: run pe in 1 min"; }

# soak <url> [seconds] [max_pct] : GET <url> for N seconds (default 60), about 5 per second, following the redirects
# (an SR URL tests the SR and then the edge). Then the count of each non-2xx code by host, and a verdict:
# OK if the non-2xx are max_pct % or less (default 1), else PROBLEM and the action of the plan (A.8). Exit 0 = OK, 2 = PROBLEM.
# An SR URL with no ?platform= or ?random_seed=true always goes to the same edge (hash on your IP and the path).
# One soak at a time: the SR rate limit is 30 requests/s for 60 s per IP, then a penalty of 300 s.
soak() { local u=$1 d=${2:-60} max=${3:-1} c=curl end
  [ -n "$u" ] || { echo "usage: soak <url> [seconds] [max_pct]" >&2; return 1; }
  case $u in "$SR"*|"$LSR"*|"$PLSR"*) c=_sr;; esac
  end=$(( $(date +%s) + d ))
  while [ "$(date +%s)" -lt "$end" ]; do
    $c "$u" -sL -o /dev/null -m 10 -w '%{http_code} %{url_effective}\n'; sleep 0.1
  done | awk -v u="$u" -v d="$d" -v max="$max" '
    { n++; h = $2; sub(/^[a-z]+:\/\//, "", h); sub(/\/.*/, "", h)
      if ($1 ~ /^2/) next; bad++; k[$1 " " h]++ }
    END {
      if (!n) { print "no request: STOP"; exit 2 }
      p = 100 * bad / n
      printf "%s\n%d requests in %d s, %d non-2xx (%.2f %%), threshold %s %%\n", u, n, d, bad, p, max
      for (x in k) { printf "  %6d  %s\n", k[x], x; if (k[x] > m) { m = k[x]; top = x } }
      if (p <= max) { print "VERDICT: OK"; exit 0 }
      split(top, t, " "); c = t[1]
      if (c == 403) a = "the protected edge refuses the SID. Set the check off on the 4 edges: edgetoken false (A.8). Then run sidtest."
      else if (c == 498) a = "the SR refuses the srtoken. In Video Tools, set tokensConfig.mode to disabled, then deploy (A.8). If only you get it: srtokenset with a new srtoken for $P."
      else if (c == 429) a = "the SR rate limit, on your IP only (not the viewers). Stop the other probes, wait 300 s, then run soak again."
      else if (c ~ /^5/) a = "edge or origin error. Compare the protected and the normal edges: canarystats 1. If only the protected edges fail: weight 0 in Video Tools (A.8)."
      else if (c == "000") a = "no answer (DNS, TLS or timeout). Run probe on the host. If it is only on your network, it is not a viewer problem."
      else if (c == 404) a = "path not found: the channel is off air? Take another P: tiktok manifests --type=live --check"
      else a = "unexpected code: run srtest and pe, and compare with the plan."
      print "VERDICT: PROBLEM, mostly " top; print "ACTION: " a; exit 2
    }'; }
