# Runbook: check stream-router#123, deploy cdn-video#338 (videoland prod Live)

> **Goal:** make sure that the SR runs #123 (scope2), then deploy #338 (`/csm/` opens all of `/csm/`) on the 3 protected edges.
> Do this before you turn the edge check on (phase 5 of `plan-canary-protected-edges-videoland-prod.md`).
> Written 2026-12-08. A human runs each `tfapply`.

State on 2026-12-08 (read only):

| PR | Where | Deployed |
|---|---|---|
| stream-router#123 | SR `stream-router-rtlnl-live` (`s8NKf3Udj7x2UaiTZHjFgZ`) | very likely: package uploaded 2026-12-03 10:51Z, after the merge (09:12Z) |
| cdn-video#337 | `protected-edge-fastly`, `protected-legacy-edge-fastly`, CloudFront protected function | yes (VCL v6 09:46Z, function 09:33Z) |
| cdn-video#338 | the same 3 edges | **no**: merged 14:01Z, after both deploys |

Without #338, when the check is on, a Yospace SID with scope `/csm/extlive/<x>.mpd` gets a 403 on `/<SID>/csm/analytics;jsessionid=…`.

## 0. Sessions

Run all the steps in this same shell. Prod `prod.secrets.yaml` decrypts only as `techleadvideo` (note `tf-prod-sops-techlead`).
`60_fastly` (cdn-video) and `30_compute` (stream-router) decrypt it at plan time.

```bash
saml2aws login --role arn:aws:iam::794815120048:role/OktaRoleForTechLeadVideo --profile bastion-techlead
export AWS_CONFIG_FILE=~/.aws/config-techlead
source ~/Documents/tiktok/docs/rollout/canary-videoland-prod.env
# expected: an account number on each line, then "(techlead) ok"
mfa videoland-prod bedrock-video-staging 6cloud-services
cd ~/Documents/cdn-video
# expected: SOPS OK (the values are not printed)
sops -d .cloud/secrets/prod.secrets.yaml >/dev/null && echo "SOPS OK"
```

Do not add the techlead profiles to `~/.aws/config`: the saml2aws login rewrites that file.

## 1. Check #123: plan the SR, apply nothing

```bash
cd ~/Documents/stream-router
git switch main && git pull --ff-only
# expected: c6b486c (merge of #123)
git log -1 --format=%h
FASTLY_API_KEY="$FASTLY_API_KEY_PROD" FASTLY_API_TOKEN="$FASTLY_API_KEY_PROD" tfplan 30_compute fastly-rtlnl-prod
terraform -chdir=.cloud/terraform/30_compute show -no-color fastly-rtlnl-prod.tfplan | grep -E '^ *# |source_code_hash|Plan:'
```

Read `null_resource.package_compute`. Its trigger is the hash of the Go source that was deployed.
- If it is not in the plan, the deployed source is #123. Do not apply.
- If it shows `must be replaced`, the deployed source is not `c6b486c`. Stop.

A `~ package … source_code_hash` line alone does not prove that #123 is missing.
The local `src/pkg/stream-router.tar.gz` was rebuilt on 2026-12-03 16:07 (sha512 `5429e5…`, deployed `416a2e…`): only the tar build differs.

## 2. Deploy #338: Fastly (2 protected services)

```bash
cd ~/Documents/cdn-video
git switch master && git pull --ff-only
# expected: 85c68f3 (merge of #338)
git log -1 --format=%h
FASTLY_API_KEY="$FASTLY_API_KEY_PROD" tfplan 60_fastly videoland-prod
terraform -chdir=.cloud/terraform/60_fastly show -no-color videoland-prod.tfplan | grep -E '^ *# |scopeDir|Plan:'
```

Expected: `0 to add, 2 to change, 0 to destroy`.
The 2 changes are `video-protected-edge-videoland-live` and `video-protected-legacy-edge-videoland-live`, with `scopeDir ~ "^/csm/"` in `jwt_recv.vcl`.
If the plan changes a normal edge, or adds or destroys anything, stop.

```bash
FASTLY_API_KEY="$FASTLY_API_KEY_PROD" tfapply 60_fastly videoland-prod
```

## 3. Deploy #338: CloudFront (1 function for the 2 protected CloudFront edges)

The local `dist/` is from 2026-12-03 11:27, before #338: build it again.

```bash
pnpm build:edge-function
# expected: 1
grep -cE "indexOf\(['\"]/csm/['\"]\)" packages/edge-function/dist/edge-function-protected.min.js
tfplan 60_cloudfront videoland-prod
terraform -chdir=.cloud/terraform/60_cloudfront show -no-color videoland-prod.tfplan | grep -E '^ *# |Plan:'
```

Expected: only `cdn-video-live-middle-videoland-protected-edge-func-prod` changes (`~ code`).
If the non-protected function also changes, stop: its build is not the frozen master build.
If a `token_config` KVS key changes, stop: the apply resets the check switch.

```bash
tfapply 60_cloudfront videoland-prod
```

Plan `61_edge` only after the 60_cloudfront apply (it reads the function ARN of 60_cloudfront):

```bash
# expected: No changes
tfplan 61_edge videoland-prod
```

## 4. Make sure that #338 is live (read only)

```bash
cd ~/Documents/cdn-video
# expected: 1 and 1
for s in $FS $FL; do fapi "https://api.fastly.com/service/$s/version/$(_fver $s)/generated_vcl" | jq -r .content | grep -c 'scopeDir ~ "^/csm/"'; done
AWS_PAGER= aws --profile videoland-prod cloudfront get-function --name cdn-video-live-middle-videoland-protected-edge-func-prod --stage LIVE /tmp/protected-func-live.js >/dev/null
# expected: 1 (before the deploy: 0)
grep -cE "indexOf\(['\"]/csm/['\"]\)" /tmp/protected-func-live.js
```

The check is off on the protected edges today, so these applies change no viewer behaviour.
Turn the check on (phase 5) only after step 4 shows 1 on each line.
