#!/usr/bin/env bash
# rtlde prod, protected Live edges: the admin part (runbook-protected-edges-rtlde-prod-deploy.md, step 5).
# It only creates: 6 DNS records, the SID secret and its rotation Lambda, the sync Lambdas.
# It changes no existing object and sends no traffic to the new edges.
#
# Needs: AWS profiles with these exact names (the tfvars, the backend and the SOPS file hardcode them):
#   rtlde-prod (admin: IAM and Route53 writes), bedrock-video-staging (Terraform states and locks),
#   6cloud-services (SOPS KMS key, Stream Router state). Tools: terraform >= 1.4, pnpm, jq, dig, git with
#   read access to github.m6web.fr (Terraform module sources).
# Run: CDN_VIDEO=<path of the cdn-video checkout> bash admin-protected-edges-rtlde-prod.sh   (default ~/Documents/cdn-video)
# The script switches that checkout to master and pulls: it stops if the checkout has local changes.
# Each apply asks "yes" after its plan check. If a check prints STOP, or a plan looks wrong: answer no, send the output.
set -euo pipefail
cd "${CDN_VIDEO:-$HOME/Documents/cdn-video}"
WS=rtlde-prod
KEY=github.m6web.fr/Blackburst/cdn-video/.cloud/terraform

tf() { terraform -chdir=".cloud/terraform/$L" "$@"; }

# Each layer has its own state key: without it the plan reads an empty state.
init() { tf init -reconfigure -input=false -backend-config="key=$KEY/$L.tfstate" >/dev/null; }

# $1 = expected "Plan:" line. Stops on any update, destroy or replace.
check_and_apply() {
  local plan
  plan=$(tf show -no-color "$WS.tfplan")
  if grep -E '^  # .*(will be updated|will be destroyed|must be replaced)' <<<"$plan"; then
    echo "STOP: $L changes an existing object"; exit 1
  fi
  grep -E '^Plan:' <<<"$plan" || { echo "STOP: $L has no change"; exit 1; }
  grep -qF "$1" <<<"$plan" || { echo "STOP: $L expected \"$1\""; exit 1; }
  read -rp "Apply $L on $WS? (yes/no) " a
  [ "$a" = yes ] || exit 1
  tf apply "$WS.tfplan"
}

echo "== 0. Sessions: expected 3 ARNs, no error"
for p in rtlde-prod bedrock-video-staging 6cloud-services; do aws --profile "$p" sts get-caller-identity --query Arn --output text; done

echo "== 1. Code: expected 85c68f3, or a later commit (then read git log 85c68f3..HEAD first)"
git switch master && git pull --ff-only
git log -1 --format='%h %s'
pnpm install --frozen-lockfile
for p in sid-secret-sync sid-secret-verify sid-secret-rotate edge-unban fastly-ban-sync; do pnpm --dir "packages/lambda-$p" run build; done

echo "== 2. 90_dns: the 4 protected names (CloudFront A/AAAA, Fastly CNAME)"
# Targeted as a guard only: on 2026-12-16 the upstream outputs add exactly these 6 records (none removed).
L=90_dns
init
tf workspace select "$WS"
tf plan -input=false -var-file="vars/$WS.tfvars" -out="$WS.tfplan" \
  '-target=module.route53_edge_ipv4_alias["protected-edge-cf.live"]' '-target=module.route53_edge_ipv6_alias["protected-edge-cf.live"]' \
  '-target=module.route53_edge_ipv4_alias["protected-legacy-edge-cf.live"]' '-target=module.route53_edge_ipv6_alias["protected-legacy-edge-cf.live"]' \
  '-target=module.route53_fastly_cname["protected-edge-rtlde-live"]' '-target=module.route53_fastly_cname["protected-legacy-edge-rtlde-live"]'
check_and_apply "Plan: 6 to add, 0 to change, 0 to destroy."

echo "== 3. 10_secrets: secret cdn-video/sid-key-rtlde-rtlde-prod, rotation 30 days, Lambda cdn-video-sid-secret-rotate, IAM"
# No state for rtlde-prod yet: the workspace is new.
L=10_secrets
init
tf workspace select -or-create "$WS"
tf plan -input=false -var-file="vars/$WS.tfvars" -out="$WS.tfplan"
check_and_apply "Plan: 16 to add, 0 to change, 0 to destroy."

echo "== 4. 65_sync: ban sync, secret sync, verify and unban Lambdas"
# No state for rtlde-prod yet. It reads the 10_secrets, 60_cloudfront and 60_fastly states: it must come last.
L=65_sync
init
tf workspace select -or-create "$WS"
tf plan -input=false -var-file="vars/$WS.tfvars" -out="$WS.tfplan"
echo "expected: customer rtlde, 1 SR store, 2 dict_services (the protected Fastly services), kvs >= 1"
tf show -json "$WS.tfplan" | jq -r '[.. | .CUSTOMER_CONFIGS? // empty] | unique[]' \
  | jq -c '.[] | select(has("fastly_targets")) | {customer, store: [.fastly_targets[].store_id], dict_services: [(.fastly_dictionary_targets // [])[].service_id], kvs: (.kvs_arns | length)}'
check_and_apply "0 to change, 0 to destroy."

echo "== 5. Final: expected an address for each of the 4 names (DNS can take a few minutes)"
for h in protected-edge-cf protected-legacy-edge-cf protected-edge-fastly protected-legacy-edge-fastly; do
  echo "$h $(dig +short "$h.live.rtlde.bedrock.tech" | head -1)"
done
echo "Done. Do not invoke the sync Lambda: the secret holds placeholders until the requester writes the real SID keys (step 6)."
