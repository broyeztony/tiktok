# Runbook: deploy the protected Live edges on rtlde prod

> **Goal:** create the 4 protected Live edges of rtlde prod, as on videoland prod and rtlmutu prod:
> `protected-edge-cf`, `protected-legacy-edge-cf`, `protected-edge-fastly`, `protected-legacy-edge-fastly` (`*.live.rtlde.bedrock.tech`).
> The edges come up with the SID check **off** (#336) and get **no traffic**: the SR weights do not change here.
> The canary (SR config, weights, check on) is a separate plan, as `plan-canary-protected-edges-videoland-prod.md`.
> Written 2026-12-14 from read-only checks. A human runs each `tfapplyp`. **At the first unexpected result: stop.**

## Prerequisite checks (done 2026-12-14, read only)

Status 2026-12-16 10:34: steps 2 to 5 applied (admin script run); the 4 names resolve and serve the live channels (200, check off). Next: step 6 (SID keys, console).

| Check | Result |
|---|---|
| Code on master (`85c68f3`) | `60_cloudfront/json/rtlde-prod.json` `live-middle-rtlde` has `protected_edge_token_config`, `enable_edge_legacy`. `60_fastly/vars/rtlde-prod.tfvars` has the 2 protected services. No code change is necessary. |
| DNS | the 4 protected names do not resolve. The 4 normal edges resolve. |
| `60_cloudfront` state (02/12) | no protected KVS or function. `forward_sid_token` and `edge_vod` policies exist (61_edge needs them). |
| `60_fastly` state (30/11) | the 6 protected entries are **data sources** (a refresh-only of 30/11), not resources. No protected service in the prod or staging Fastly account. |
| `61_edge` state (30/11) | no protected distribution. |
| `90_dns` state | last write 2025-09-16. Route53 writes need the admin role. |
| `10_secrets`, `65_sync` | **no state for rtlde-prod**: the SID secret and the sync Lambdas do not exist. Both create IAM: admin session. |
| SR state `fastly-rtlde-prod/…/10_secrets.tfstate` (read by 65_sync) | exists (`6cloud-tfstates`). |
| Non-protected edge function | local `dist/edge-function.min.js` = `1b899b5a…` = the code of the 8 deployed rtlde functions. |
| `kvs-data-*rtlde*.json` | the 8 files are restored from the state, `content_sha256` OK. |
| Fastly prod token | scope `global`. |
| `techleadvideo` on rtlde-prod | `PutKey` allowed when the KVS has the tag `team=chroma`. The plan tags the new KVS `chroma`. |
| SR store `stream_router_rtlde_prod_secrets` | `frontauth proxy_token` only: the sync adds the `sid_key_*`, it replaces nothing. |

**Why the plans must be targeted:** master removes the Origin Shield of the `yospace` origin (`03c9094`).
rtlde prod still has it on 6 live distributions (`live-rtlde-rtl`, `live-rtlde-nitro`, `live-legacy-rtlde-rtl`, the 3 `drp` copies).
A full `60_cloudfront` plan changes them. That is a viewer change out of scope: the runbook of 24/11 excluded rtlde-prod for this reason.

## 0. Session (each new shell)

`techleadvideo` decrypts `prod.secrets.yaml` and writes the KVS (`techvideo` has no `PutKey`: the KVS stays empty, with no error).

```bash
saml2aws login --role arn:aws:iam::794815120048:role/OktaRoleForTechLeadVideo --profile bastion-techlead
C=~/.aws/config-techlead-rtlde
awk -v list="6cloud-services rtlde-prod" 'BEGIN{n=split(list,a," "); for(i=1;i<=n;i++) want["[profile " a[i] "]"]=1}
  /^\[/{f=($0 in want)} f && /^source_profile/{$0="source_profile = bastion-techlead"} f && /^role_arn/{sub(/role\/techvideo$/,"role/techleadvideo")} {print}' ~/.aws/config > $C
export AWS_CONFIG_FILE=$C
mfa rtlde-prod bedrock-video-staging 6cloud-services
# expected: assumed-role/techleadvideo/… two times
for p in 6cloud-services rtlde-prod; do aws --profile $p sts get-caller-identity --query Arn --output text; done
A=$(aws --profile rtlde-prod sts get-caller-identity --query Account --output text)
# expected: allowed (write ${A}:role, not $A:role, in zsh)
aws --profile rtlde-prod iam simulate-principal-policy --policy-source-arn "arn:aws:iam::${A}:role/techleadvideo" --action-names cloudfront-keyvaluestore:PutKey --resource-arns "arn:aws:cloudfront::${A}:key-value-store/x" --query 'EvaluationResults[0].EvalDecision' --output text
# expected: global
fscope
# expected: nothing
locks
```

## 1. Preparation

```bash
cd ~/Documents/cdn-video
git switch master && git pull --ff-only
# expected: 85c68f3, or a later commit; if later, read git log 85c68f3..HEAD before you continue
git log -1 --format=%h
pnpm build:edge-function
# expected: 1b899b5aa23a… edge-function.min.js (= deployed, frozen)
shasum -a 256 packages/edge-function/dist/*.min.js
# expected: 1 (#338 is in the protected build)
grep -cE "indexOf\(['\"]/csm/['\"]\)" packages/edge-function/dist/edge-function-protected.min.js
# expected: 8
ls .cloud/terraform/modules/cloudfront-edge-function/kvs-data-live-*rtlde-{rtl,nitro}.json | wc -l
snap rtlde-prod avant
```

## 2. 60_cloudfront: protected KVS and function

```bash
WS=rtlde-prod
tfplant 60_cloudfront $WS 'module.video-cloudfront["live-middle-rtlde"].aws_cloudfront_key_value_store.protected_edge' 'module.video-cloudfront["live-middle-rtlde"].module.protected_edge_function'
# expected: 4 to add, 0 to change, 0 to destroy
pcheck 60_cloudfront $WS 4 0 0
tfapplyp 60_cloudfront $WS
# expected: live-middle-rtlde-protected… token_config.enabled=false (seeded off by #336). "absent" = PutKey failed: STOP
kvscheck $WS
```

`kvscheck` prints `KVS : ÉCHEC` for `enabled=false`: that is correct here. Only `absent` is a failure.

Then write the new outputs (`edge_function_arns`, `edge_kvs_arns`) that 61_edge and 65_sync read. A targeted apply does not write them.

```bash
tfrefresh 60_cloudfront $WS
# expected: VERDICT : OK (outputs only gain keys)
pcheck 60_cloudfront $WS 0 0 0
tfapplyp 60_cloudfront $WS
```

## 3. 60_fastly: the 2 protected services

Fastly prod: the helpers pass `FASTLY_API_KEY_PROD` (never the staging key: a create would build the prod service in staging).

```bash
tfrefresh 60_fastly $WS
# if "No changes": skip to tfplant. Else expected: VERDICT : OK, then apply
pcheck 60_fastly $WS 0 0 0
tfapplyp 60_fastly $WS

tfplant 60_fastly $WS 'module.fastly_distribution["protected-edge-rtlde-live"]' 'module.fastly_distribution["protected-legacy-edge-rtlde-live"]'
```

Expected: `12 to add` (plan of 2026-12-14): per service, 1 `fastly_service_vcl` + 4 geo ACLs + 1 `geo_config`. Backend `middle-cf.live.rtlde.bedrock.tech`.
No refresh-only before it: on 2026-12-14 it only added output keys.
If the plan shows `must be replaced` or `destroy`: stop. Then run `pcheck` with the numbers that you read:

```bash
pcheck 60_fastly $WS <adds> 0 0
tfapplyp 60_fastly $WS
```

If the apply fails again, as on 30/11: stop and keep the error. Do not retry.

```bash
# expected: 2 services, active version 1 or more, token_config enabled=false
FASTLY_API_TOKEN="$FASTLY_API_KEY_PROD" fastly service list --json | jq -r '.[]|select(.Name|test("protected.*rtlde"))|[.ServiceID,.Name,.ActiveVersion]|@tsv'
tfrefresh 60_fastly $WS
pcheck 60_fastly $WS 0 0 0
tfapplyp 60_fastly $WS
```

## 4. 61_edge: the 2 protected CloudFront distributions

```bash
tfplant 61_edge $WS 'module.protected-edge-distribution["live-middle-rtlde-protected"]' 'module.protected-edge-distribution["live-middle-rtlde-protected-legacy"]'
# expected: 4 to add (19/11 plan); every address in a protected module
pcheck 61_edge $WS 4 0 0
tfapplyp 61_edge $WS
tfrefresh 61_edge $WS
pcheck 61_edge $WS 0 0 0
tfapplyp 61_edge $WS
```

A CloudFront distribution takes 5 to 15 minutes to deploy.

## 5. Admin session (IAM, Route53): 90_dns, 10_secrets, 65_sync

`techvideo` and `techleadvideo` cannot create IAM roles or write the Route53 zone. Send this section to the admin, with the commit of step 1. The same steps as one script, with the plan checks: `admin-protected-edges-rtlde-prod.sh`.
The admin needs the profiles `rtlde-prod`, `bedrock-video-staging` and `6cloud-services` (SOPS, SR state).
Each layer: `init -reconfigure` with its own key, then read the plan line by line.

```bash
L=90_dns
terraform -chdir=.cloud/terraform/$L init -reconfigure -backend-config="key=github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/$L.tfstate"
terraform -chdir=.cloud/terraform/$L workspace select rtlde-prod
terraform -chdir=.cloud/terraform/$L plan -var-file=vars/rtlde-prod.tfvars -out=rtlde-prod.tfplan \
  '-target=module.route53_edge_ipv4_alias["protected-edge-cf.live"]' '-target=module.route53_edge_ipv6_alias["protected-edge-cf.live"]' \
  '-target=module.route53_edge_ipv4_alias["protected-legacy-edge-cf.live"]' '-target=module.route53_edge_ipv6_alias["protected-legacy-edge-cf.live"]' \
  '-target=module.route53_fastly_cname["protected-edge-rtlde-live"]' '-target=module.route53_fastly_cname["protected-legacy-edge-rtlde-live"]'
# expected: 6 to add, 0 to change, 0 to destroy
terraform -chdir=.cloud/terraform/$L apply rtlde-prod.tfplan
```

**10_secrets** (no state: new workspace, only creates: the SID secret, its rotation Lambda and IAM):

```bash
for p in sid-secret-sync sid-secret-verify sid-secret-rotate edge-unban fastly-ban-sync; do pnpm --dir packages/lambda-$p run build; done
L=10_secrets
terraform -chdir=.cloud/terraform/$L init -reconfigure -backend-config="key=github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/$L.tfstate"
terraform -chdir=.cloud/terraform/$L workspace new rtlde-prod
terraform -chdir=.cloud/terraform/$L plan -var-file=vars/rtlde-prod.tfvars -out=rtlde-prod.tfplan
# expected: Plan: 16 to add (2026-12-14, on an empty local state): secret cdn-video/sid-key-rtlde-rtlde-prod, rotation 30 days
# (rotate_immediately = false), Lambda cdn-video-sid-secret-rotate, its role and policies. Expected: no line below
terraform -chdir=.cloud/terraform/$L show -no-color rtlde-prod.tfplan | grep -E '^  # .*(will be updated|will be destroyed|must be replaced)'
terraform -chdir=.cloud/terraform/$L apply rtlde-prod.tfplan
```

**65_sync** (no state: only creates; it freezes its targets at apply, so it comes after steps 2 to 4):

```bash
L=65_sync
terraform -chdir=.cloud/terraform/$L init -reconfigure -backend-config="key=github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/$L.tfstate"
terraform -chdir=.cloud/terraform/$L workspace new rtlde-prod
terraform -chdir=.cloud/terraform/$L plan -var-file=vars/rtlde-prod.tfvars -out=rtlde-prod.tfplan
# expected: no line
terraform -chdir=.cloud/terraform/$L show -no-color rtlde-prod.tfplan | grep -E '^  # .*(will be updated|will be destroyed|must be replaced)'
# expected: customer rtlde, 1 SR store, the 2 protected Fastly services, the protected KVS in the list
terraform -chdir=.cloud/terraform/$L show -json rtlde-prod.tfplan | jq -r '[.. | .CUSTOMER_CONFIGS? // empty] | unique[]' | jq -c '.[] | select(has("fastly_targets")) | {customer, store: [.fastly_targets[].store_id], dict_services: [(.fastly_dictionary_targets // [])[].service_id], kvs: (.kvs_arns | length)}'
terraform -chdir=.cloud/terraform/$L apply rtlde-prod.tfplan
```

## 6. SID keys (you, AWS console, prod write)

The new secret holds the SOPS **placeholders** (2 keys of 11 characters), not real keys. Never invoke the sync Lambda before this step.

```bash
# expected: the name, True, a date
aws --profile rtlde-prod secretsmanager list-secrets --query "SecretList[?contains(Name,'sid-key-rtlde')].[Name,RotationEnabled,NextRotationDate]" --output text
```

In the console (account rtlde-prod, region of the secret above), edit the secret. Replace `[]` with the rtlde keys, in this format:
```json
[{"name":"sid_key_bedrock_v1","key":"<v1>","format":"hmac","algo":"HS256"},{"name":"sid_key_bedrock_v2","key":"<v2>","format":"hmac","algo":"HS256"}]
```
The save starts the sync: SR store, `jwt_keys` of the 2 protected services, protected KVS.

```bash
# about 1 minute after the save; expected: all OK, exit code 0
~/Documents/cdn-video/.knowledge/smoke-sid-sync.sh rtlde-prod
```

## 7. Final checks (read only)

```bash
# expected: an address for each of the 4 names
for h in protected-edge-cf protected-legacy-edge-cf protected-edge-fastly protected-legacy-edge-fastly; do echo "$h $(dig +short @8.8.8.8 $h.live.rtlde.bedrock.tech | head -1)"; done
# expected: the on-air rtlde channels play (200) on each edge, as on edge-cf (the check is off)
# a 500 "unknown domain" on Fastly = TLS not active: STOP
for h in edge-cf protected-edge-cf protected-legacy-edge-cf protected-edge-fastly protected-legacy-edge-fastly; do tiktok manifests sweep --prod --group=rtlde --edge=$h.live.rtlde.bedrock.tech; done
snap rtlde-prod apres
# expected: DIFF : OK (no existing object changed)
snapdiff rtlde-prod 'protected|kvs'
tiktok inventory refresh && tiktok inventory show --tier=protected
```

Then `tiktok autoconfig` to create the `rtlde-prod-live-protected` profile.

## Rollback

No traffic goes to the protected edges, so you can stop at any step and keep the state.
Do not destroy by hand. If a layer is half applied, plan it again and read the plan.
