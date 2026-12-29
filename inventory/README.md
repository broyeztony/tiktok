# Distribution inventory (staging, prod)

Deployed configuration (not the code) of every Stream Router, Fastly edge, CloudFront edge and CloudFront
middle distribution, staging, read on 2026-10-27. Tab-separated, imports as-is in a spreadsheet.

| File | Rows | Content |
|---|---|---|
| `overview_<env>.tsv` | 1 per distribution, all layers | Same columns everywhere: match, token chain (`upstream_sr_input_validation`, `upstream_sr_sid_output`, `edge_validation_enabled`, `edge_validation_code`; an edge row shows the SR that targets its hostname), SID secret + rotation lambda (`secret_manager`), geo, ban, cache, origin, SR tokens/SID/routing/pools/fallback. The base for the test matrix. |
| `<env>/stream-router.tsv` | 1 per SR Compute service | Domains, config store, tokens, sidConfigs, queryParamSets, pools, cdnHosts, routings, hard fallback |
| `<env>/stream-router-proxylegacy.tsv` | 1 per proxylegacy VCL service | Domains, backends, snippets |
| `<env>/fastly-edge.tsv` | 1 per Fastly edge service | Domains, backends, snippets, dictionaries (token_config, geo_config values; jwt_keys names only), ACLs, logging, jwt protected path |
| `<env>/cloudfront-edge.tsv`, `<env>/cloudfront-middle.tsv` | 1 per CloudFront edge / middle | Aliases, TLS, WAF, logging, origins, every behavior (pattern, origin, policies, function, Lambda), KVS switches |
| `<env>/secrets.tsv` | 1 per SID secret (Secrets Manager) | Region, rotation, rotation lambda + schedule, last change, value |
| `<env>/all-parameters-long.tsv` | 1 per parameter | tenant, env, layer, distribution, parameter, value (pivot it as needed) |

Code here (`inventory/`), output in `.local/inventory/` (gitignored). Regenerate one environment (`FASTLY_API_KEY` = that environment's Fastly token, checked against the
account; AWS sessions for rtlde-<env>, videoland-<env>, 6cloud-<env>):

    inventory/refresh.sh [staging|prod]      # or: tiktok inventory refresh [--prod]


**These files hold secret values** (columns and rows prefixed `SECRET`: SID keys in the KVS and in the
Fastly `jwt_keys` dictionaries, Secrets Manager values, origin custom header values). Mode 600, under `.local/` (gitignored):
never commit, share or paste them. Drop `--with-secrets` for a shareable copy.

KVS reads use credentials from a regional STS endpoint: the CloudFront KeyValueStore API (SigV4A) rejects
tokens from the global STS endpoint (v1 tokens), which is what a profile without `region` gets.

Fastly domains: classic (per version) plus versionless (Domain Management API, `fastly domain list`).

Limits: prod has not been collected yet (needs the prod Fastly token).
