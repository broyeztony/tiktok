# Terraform in cdn-video and stream-router

The detail behind the `terraform` notes (`tiktok notes --for=terraform`). A human applies; an agent plans with
`tfplan <layer> <workspace>` and reads the saved plan.

## tfplan and tfapply

The user's zsh functions, from anywhere inside either repo:

```bash
tfplan  [-C <dir>] <layer> <workspace>   # -C: another checkout (a worktree), no cd; init -reconfigure with the layer's own key, workspace select, plan -out=<ws>.tfplan
tfapply <layer> <workspace>   # workspace select, apply that saved <ws>.tfplan (human only)
```

The key is `<origin host/path>/.cloud/terraform/<layer>.tfstate`, e.g.
`github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/60_fastly.tfstate`. The workspace is the vars file basename.
Read the result with `terraform -chdir=.cloud/terraform/<layer> show <ws>.tfplan`, or judge it with
`tiktok check --plan=<layer>/<ws>.tfplan`.

## cdn-video

One root per layer under `.cloud/terraform/` (`10_secrets` … `90_dns`); one workspace per tenant-env.

### State key

`teams.tf` (symlinked into every layer) hardcodes `key = "bedrock-video/cf-state"`: an empty state. A layer
initialised without its own key plans every resource as "will be created" (never apply such a plan):

```bash
L=60_fastly
terraform -chdir=.cloud/terraform/$L init -reconfigure \
  -backend-config="key=github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/$L.tfstate"
```

Bucket `terraform-bedrock-video-state` (profile `bedrock-video-staging`, eu-west-1) holds the states of **all**
tenants and envs, prod included; the object is
`env:/<workspace>/github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/<layer>.tfstate`:
`aws --profile bedrock-video-staging s3 ls s3://terraform-bedrock-video-state/env:/<workspace>/github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/`

Sanity check: a plan on an existing env shows mostly `~ update in-place`; `N to add, 0 to change` on services that
already serve traffic means the wrong state key or workspace.

### Deployed branch

`tfplan` plans the checked-out code, and nothing records which branch an env was applied from (no GitHub
deployments: a human runs `tfapply` from a local checkout). Staging envs are often applied from a feature branch, so
a plan from `master` reverts them: `tfplan 60_fastly rtlde-staging` on `master` (2026-11-09) gave
`0 to add, 4 to change, 20 to destroy`, dropping the geo-filtering of `cfe11fb`. Find the branch from the plan itself:

```bash
git log --all --oneline -S recv-geoblock          # a destroyed resource or snippet name -> cfe11fb
git branch -a --contains cfe11fb                  # -> origin/pivot-token-e2e and other unmerged branches
git worktree add --detach <scratchpad>/wt origin/pivot-token-e2e   # --detach: the branch may be checked out elsewhere
tfplan -C <scratchpad>/wt 60_fastly rtlde-staging                # no cd; same state key: tf_layer reads the origin URL
```

Keep the candidate whose plan destroys nothing; several candidates or none: ask the human which branch was applied.

### Workspaces, vars, credentials

- Workspace = `<tenant>-<env>`: `rtlmutu-{dev,integration,staging,prod}`, `rtlde-{staging,prod}`,
  `videoland-{staging,prod}`, `bedrock-video-{staging,prod}`.
- Vars: `-var-file=vars/<workspace>.tfvars`; `60_cloudfront` also reads `json/<workspace>.json` (distributions).
- AWS: the tenant profile from the tfvars (`aws_profile`, e.g. `rtlde-staging`), plus `bedrock-video-staging` for
  the state bucket; both need a valid MFA session.
- Fastly (`60_fastly`): `FASTLY_API_KEY`, one key per Fastly account (CI: `FASTLY_API_KEY_STAGING` /
  `FASTLY_API_KEY_PROD`). Missing: `no API key for Fastly`.
- SOPS: `.cloud/secrets/<env>.secrets.yaml` is decrypted at plan time when it exists. Prod needs role
  `techleadvideo`: `export AWS_CONFIG_FILE=~/.aws/config-techlead` before the plan (note `tf-prod-sops-techlead`).
- `60_cloudfront` reads `packages/edge-function/dist/edge-function.min.js`: `pnpm build:edge-function` first.

Full plan, Fastly rtlde staging: `tfplan 60_fastly rtlde-staging`.

### Cross-layer outputs

Downstream layers read upstream outputs through remote state: `61_edge` ← `60_cloudfront` (edge function ARN,
origin request policy) and `40_application` (Lambda version ARN); `65_sync` ← `60_fastly` (dictionary and
service ids), `10_secrets`, `60_cloudfront` (KVS ARNs); `60_cloudfront` ← `40_application`. A plan computed
before its upstream layer is applied omits the PR's real changes (PR #313, videoland-staging, 2026-10-27): plan,
apply, then plan the next layer.

`40_application` rewriter Lambdas always show a diff (etag = sha256 `build_hash` vs the S3 md5 etag in
`modules/lambda-rewriter`): every apply publishes a new version and moves the `60_cloudfront`/`61_edge` ARNs.

### Layer traps

- `10_secrets`: on `master`, `aws_secretsmanager_secret_version.sid_key` has no `ignore_changes`, and
  `sid_signing_customers["rtlmutu-staging"]` lists `6play` while SOPS has `m6web`: the computed value is `"[]"`.
  An apply empties `cdn-video/sid-key-rtlmutu-6play-staging` (rotation state and hand-added keys). Fix on the
  unmerged branches: `lifecycle { ignore_changes = [secret_string] }`. Detail: `.knowledge/sid-key-chain.md` §6.
- `65_sync`: `CUSTOMER_CONFIGS` is frozen at apply; a new KVS or dictionary needs a re-apply of `65_sync`.
- `60_cloudfront`: KVS values seeded by Terraform (`populate-kvs.sh`) are written once (trigger on `kvs_arn`,
  existing keys skipped): changing `token_config` or `edge_kvs_config` in the JSON does not propagate.
- CloudFront path patterns match without the leading `/`: `*rtlde/*`, not `*/rtlde/*` (VoD 404, 2026-10-21).
- rtlde: every layer in eu-central-1 except `10_secrets` (eu-west-1). Changing `region` in the tfvars does not
  move resources.
- rtlhu-staging MediaPackage v2 state lacks `egress_domain`: `60_cloudfront` drops the `/out/v1/rtlhu/` behaviors.
- Fastly versionless domains return `500 unknown domain` (HTTP too) until a TLS certificate is associated; check
  it and curl the domain before `fastly_classic_domain = false`. TLS certificates are not in Terraform.

### Additive rollout

New resources next to live ones (protected edges, cdn-video #327, staging 2026-11-12) go out as **targeted**
plans, layer by layer: a full plan also reverts whatever the env's deployed branch changed. Lessons of the staging
rollout, to reuse in prod:

1. **Plan from the deployed branch + the PR.** #327 is on `master`; staging is applied from `pivot-token-e2e` (#290).
   Prod's deployed branch is not recorded either: a refresh-only from a candidate must drop no output key (step 4).
   ```bash
   git worktree add --detach <scratchpad>/wt origin/pivot-token-e2e
   git -C <scratchpad>/wt merge --no-commit --no-ff origin/feat/protected-live-edges
   ```
   #327 + #290 conflicts: `modules/video-distribution/outputs.tf` `distribution_customers` →
   `for k, v in merge(local.cloudfronts_config, local.protected_edges) : k => try(v.sid_customer, v.customer)`;
   `60_cloudfront/json/videoland-staging.json` → pivot's entry + `protected_edge_token_config`. Not a conflict but an
   error: pivot's `edge-distribution` module has no `default_ttl`, delete it from `61_edge/protected-edge.tf`.
2. **Give the worktree the untracked builds.** Copy `packages/*/dist/` and
   `.cloud/terraform/modules/cloudfront-edge-function/kvs-data-*.json` (missing, a refresh drops the `local_file`
   from the state). Code that the apply uploads must be the deployed code:
   - edge function: build it from the worktree sources (`node_modules/.bin/terser edge-function.js -o
     dist/edge-function.min.js --compress --mangle`) and compare with a deployed one:
     `aws cloudfront get-function --name cdn-video-vod-middle-rtlde-edge-func-staging --stage LIVE out.js; shasum -a 256 out.js`.
     A function created from the wrong build is fixed by a targeted re-apply (`~ update in-place`).
   - `65_sync` re-zips `packages/lambda-sid-secret-sync/dist/index.js` at apply: put the deployed code there
     (`aws lambda get-function --query Code.Location` → unzip `index.js`), or the apply swaps the Lambda's code.
3. **Targets** go through `TF_CLI_ARGS_plan` (`tfplan` takes no flag), each in single quotes. Per workspace, in order:
   | Layer | Targets (`<c>` = customer of the live-middle entry, `<f>` = Fastly key) | Expect |
   |---|---|---|
   | `60_cloudfront` | `module.video-cloudfront["live-middle-<c>"].aws_cloudfront_key_value_store.protected_edge`, `…module.protected_edge_function` | 4 to add per customer |
   | `60_fastly` | `module.fastly_distribution["protected-edge-<f>-live"]` | 1 to add (+1 domain if versionless, +5 geo on pivot) |
   | `61_edge` | `module.protected-edge-distribution["live-middle-<c>-protected"]` | 1 to add |
   | `90_dns` | `module.route53_edge_ipv4_alias["<alias>"]`, `…ipv6_alias`, `module.route53_fastly_cname["protected-edge-<f>-live"]` | 3 to add |
   | `65_sync` | `module.lambda_sid_secret_sync`, `aws_iam_role_policy.sid_secret_sync`, `aws_iam_role_policy.unban_lambda` | in-place only |
   ```bash
   TF_CLI_ARGS_plan="-no-color '-target=module.fastly_distribution[\"protected-edge-rtlde-live\"]'" tfplan -C <scratchpad>/wt 60_fastly rtlde-staging
   ```
   `65_sync` showing `N to add, 0 to change`: the workspace never had its Lambda; `rtlde-rtlb2b-staging` shares the
   rtlde-staging account and the fixed names (`cdn-video-sid-secret-sync`), so applying it collides. Not applied:
   the rtlb2b protected edge has no SID keys (403 for everyone).
4. **After every targeted apply, a refresh-only.** A `-target` apply does not rewrite root outputs that merge
   every instance (`edge_function_arns`, `edge_kvs_arns`, `jwt_dictionary_targets`, `domains`, `edge_cloudfront*`):
   the next layer fails (`61_edge`: Invalid index) or misses the resource (`90_dns`, `65_sync`).
   `TF_CLI_ARGS_plan=-refresh-only tfplan -C <wt> <layer> <ws>`, then `tfapply`. A refresh-only rewrites **every**
   output from the checked-out code: from `master` it dropped `forward_sid_token` and the VoD
   `jwt_dictionary_targets` of rtlde-staging. Before applying it, its "Changes to Outputs" must only add keys;
   compare with the state of the day before:
   ```bash
   B=terraform-bedrock-video-state K="env:/<ws>/github.m6web.fr/Blackburst/cdn-video/.cloud/terraform/<layer>.tfstate"
   aws --profile bedrock-video-staging s3api list-object-versions --bucket $B --prefix "$K" --query 'Versions[].[VersionId,LastModified]' --output text
   aws --profile bedrock-video-staging s3api get-object --bucket $B --key "$K" --version-id <id> /dev/stdout \
     | jq -r '.outputs | to_entries[] | .key as $k | (.value.value | if type=="object" then (keys[]|"\($k).\(.)") else $k end)'
   ```
   Removals that are fine: keys no config produces any more (rtlmutu-staging: 14 MediaPackage v1 `live-*/<hash>`
   entries of `distribution_customers`, whose KVS no function reads).
5. **`65_sync` then invoke**: `aws lambda invoke --profile <p> --region <r> --function-name cdn-video-sid-secret-sync /dev/stdout`;
   the new KVS and Fastly `jwt_keys` dictionary list `sid_key_bedrock_v1`, `sid_key_bedrock_v2` (names only).
   Prod: no `prod.secrets.yaml`, `65_sync` cannot be planned here.
6. **Fastly versionless domain**: Terraform creates it `activated: false` (`500 unknown domain`). Activate it with
   the certificate and TLS configuration of the sibling edge domain (`GET /tls/activations?include=tls_domain`):
   ```bash
   curl -s -X POST -H @<(printf 'Fastly-Key: %s' "$FASTLY_API_KEY") -H 'Content-Type: application/vnd.api+json' \
     https://api.fastly.com/tls/activations -d '{"data":{"type":"tls_activation","relationships":{
     "tls_certificate":{"data":{"type":"tls_certificate","id":"<cert>"}},
     "tls_configuration":{"data":{"type":"tls_configuration","id":"<conf>"}},
     "tls_domain":{"data":{"type":"tls_domain","id":"<fqdn>"}}}}}'
   ```
   POPs pick it up within a few minutes (mixed `unknown domain` meanwhile). Prod protected domains are classic
   (no `versionless_domain` in the prod tfvars) and need no activation: checked 2026-11-12, the prod Fastly account
   activates `*.live.6cloud.fr`, `*.live.rtlde.bedrock.tech`, `*.live.videoland.bedrock.tech` on its default
   configuration `bedrock.map.fastly.net` (the CNAME 90_dns writes, as for `edge-fastly-*`), ACM has the same
   wildcards in us-east-1 for 61_edge, and the 8 `protected-edge-*` prod names are free in DNS.
**Prod (planned 2026-11-13, rtlde-prod and rtlmutu-prod, from `origin/feat/protected-live-edges` = master + #327,
prod's deployed branch):** the edge function build must be master's (`terser` of master `edge-function.js`, sha
`1b899b5a…` = `cdn-video-live-rtlde-rtl-edge-func-prod`; it reads the token from `?jwt=`/`?cwt=`, pivot from
`?token=`). `60_cloudfront`: add the pending `moved` targets the error lists (no-op). `60_fastly`: every command
with `FASTLY_API_KEY="$FASTLY_API_KEY_PROD"`, and a full refresh-only applied first (provider 5.17 → 8.8 state,
`waf`). rtlde-prod `60_cloudfront` state holds 8 `local_file.kvs_initial_data`: write each file from the state's
`content` (check `content_sha256`) before a refresh-only. Expect `4`/`8` to add (+ moves) and `1`/`2` to add; no
Compute service (`edge_rewriter` is false in prod).

7. **Check**: `tiktok inventory refresh` then `tiktok inventory show --tier=protected` (one CloudFront and one
   Fastly row per tenant, `edge_validation_enabled=yes`); every host resolves, its certificate verifies, and the
   CloudFront host answers 403 without a token.

## stream-router

Layers, each needing the previous apply: `20_stores` → `25_logging` → `26_analytics` → `30_compute` →
`35_legacy_vcl_proxy` → `90_dns` → `99_alerting`. Workspace = vars basename, `fastly-<customer>-<env>`
(e.g. `tfplan 30_compute fastly-rtlde-staging`), except `90_dns`: `<cdn_video_tenant>-<env>` (`videoland-staging`).

### New instance pitfalls

- `35_legacy_vcl_proxy` is easy to forget: `proxylegacy-sr.*` then answers `500 unknown domain`.
- Média Référence returns a demo config when the instance is not set up there.
- `standBy = true` makes the Route53 health check fail.

### Config store content

Config content changes go through Video Tools (UI over Média Référence), whose "Déployer sur Fastly" pushes the
keys to the Fastly config store; verify with `fastly config-store-entry describe`. `20_stores` only creates stores
and their initial entries (`fetch_configs.sh`); `configs/fallback/` is the emergency copy
(`dangerous_use_fallback_config`). Before any config file becomes `{}` (single-source work, deferred 2026-11-02):
`manage_entries = false` on `fastly_configstore_entries` applied everywhere first, or the next apply wipes the
live entries; `20_stores/guards.tf` rejects `{}` meanwhile.
