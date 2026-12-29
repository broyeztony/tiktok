#!/usr/bin/env bash
# Classify every live manifest of every staging channel group, fetched through a live edge.
S=$(dirname "$0"); export AWS_PAGER= AWS_CLI_AUTO_PROMPT=off
mp(){ aws --profile bedrock-video-staging --region eu-west-3 mediapackagev2 "$@" </dev/null; }
IP6=$(curl -6 -s -m 8 https://api64.ipify.org)
host_for(){ case $1 in 6play) echo sr-m6web.live.staging.6cloud.fr;; rtlde) echo edge-cf.live.staging.rtlde.bedrock.tech;;
  videoland) echo edge-cf.live.staging.videoland.bedrock.tech;; rtlb2b) echo edge-cf.live.staging.rtlb2b.bedrock.tech;;
  rtlhu) echo edge-cf-m6web.live.staging.6cloud.fr;; esac; }
fetch_url(){ # $1 group $2 path -> playable URL (m6web: via SR with a minted srtoken, following the 302)
  local h; h=$(host_for "$1")
  if [ "$1" = 6play ]; then
    local t; t=$(python3 "$S/../cli.py" token --token-only --ip "$IP6" "$2" </dev/null 2>/dev/null | tail -1)
    curl -6 -s -o /dev/null -w '%{redirect_url}' "https://$h$2?srtoken=$t"
  else echo "https://$h$2"; fi; }
for g in ${GROUP:-6play rtlde rtlhu videoland rtlb2b}; do
  for ch in $(mp list-channels --channel-group-name $g --query 'Items[].ChannelName' --output text); do
    for ep in $(mp list-origin-endpoints --channel-group-name $g --channel-name $ch --query 'Items[].OriginEndpointName' --output text); do
      urls=$(mp get-origin-endpoint --channel-group-name $g --channel-name $ch --origin-endpoint-name $ep \
        --query '[HlsManifests[].Url, LowLatencyHlsManifests[].Url, DashManifests[].Url, MssManifests[].Url][]' --output text | tr '\t' '\n')
      for u in $urls; do
        [ "$u" = None ] && continue
        p=/${u#https://*/}; U=$(fetch_url $g "$p")
        [ -z "$U" ] && { echo -e "$g\t$ch\t$ep\tNO-REDIRECT\t$p"; continue; }
        r=$(python3 -I $S/classify.py "$U" | cut -f1-3); echo -e "$g\t$ch\t$ep\t$r\t${p##*/}"
        case $p in *.m3u8) v=$(curl -s "$U" | grep -v '^#' | grep -m1 . ); if [ -n "$v" ] && [[ $v == *.m3u8* ]]; then
            case $v in http*) V=$v;; /*) V=${U%%/out/*}$v;; *) V=${U%/*}/$v;; esac
            echo -e "$g\t$ch\t$ep\t$(python3 -I $S/classify.py "$V" | cut -f1-3)\t(variant of ${p##*/})"; fi;; esac
      done
    done
  done
done
