#!/usr/bin/env bash
# Classify every live manifest of one prod channel group (GROUP, default rtlhu), fetched through EDGE. Read-only GETs.
export AWS_PAGER= AWS_CLI_AUTO_PROMPT=off; K=$(dirname "$0"); H=${EDGE:-edge-cf-rtlhu.live.6cloud.fr}
mp(){ aws --profile bedrock-video-prod --region eu-west-3 mediapackagev2 "$@" </dev/null; }
for ch in $(mp list-channels --channel-group-name ${GROUP:-rtlhu} --query 'Items[].ChannelName' --output text); do
  for ep in $(mp list-origin-endpoints --channel-group-name ${GROUP:-rtlhu} --channel-name $ch --query 'Items[].OriginEndpointName' --output text); do
    for u in $(mp get-origin-endpoint --channel-group-name ${GROUP:-rtlhu} --channel-name $ch --origin-endpoint-name $ep --query '[HlsManifests[].Url, LowLatencyHlsManifests[].Url, DashManifests[].Url, MssManifests[].Url][]' --output text); do
      [ "$u" = None ] && continue; p=/${u#https://*/}; U=https://$H$p
      echo -e "$ch\t$ep\t$(python3 -I $K/classify.py "$U" | cut -f1-3)\t${p##*/}"
      case $p in
        *.m3u8) v=$(curl -s "$U" | grep -v '^#' | grep -m1 .); if [[ $v == *.m3u8* ]]; then case $v in http*) V=$v;; /*) V=https://$H$v;; *) V=${U%/*}/$v;; esac
                echo -e "$ch\t$ep\t$(python3 -I $K/classify.py "$V" | cut -f1-3)\t(variant)"; fi;;
        *Manifest) echo -e "$ch\t$ep\tMSS\tbytes=$(curl -s "$U" | wc -c | tr -d ' ')\t$(curl -s "$U" | grep -oE 'Url="[^"]+"' | head -1)";;
      esac
    done
  done
done
