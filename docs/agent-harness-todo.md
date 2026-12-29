# tiktok as the harness of any agent: what is left

Goal (2026-11-06): an agent that starts without context runs `tiktok`, reads the "Start here" guide
(`cli.GUIDE`, `tiktok guide` for the detail), and has everything it needs to change, deploy or debug the
streaming pipeline safely, without reading Markdown files. Done: the guide (entry point), the catalogue generated
from the inventory (`tiktok inventory refresh`), the matrix (`docs/matrix-plan.md`), the Matrix screen (rules, material,
violations, gap, "new run", "refresh deployed config").

State of the branch: `feat/tiktok-matrix` in stream-router, nothing committed. Tests:
`python3 -m unittest -q test_matrix_plan test_guardrails test_inventory test_catalog test_matrix_gap test_matrix_causes ui.test_matrix_api
test_matrix_engine test_matrix_oracle test_matrix_diff test_autoconfig ui.test_server ui.test_delivery
test_matrix_transplant ui.test_jobs`.

## 1. Legacy edges — done 2026-11-06, one part left

Done: catalogue `legacy_hosts` (inventory refresh), bundles fetch `legacy-edge.vcl` + `cloudfront-legacy-edge/`, the Tracer
runs the legacy pair (falco-legacy*, cf-legacy*, edge -> edge when the legacy Fastly's backend is the legacy CloudFront
edge) when SR's `Location` is a legacy host (`trace.tier = legacy`), `engine.judge` judges on `Base.legacy`
(the legacy pair's tables, KVS, function, keys). Only m6web-staging-live is refetched so far: `tiktok reconfig` for the
others (`tiktok status --deployed` lists what moved).
- First finding (simulated): m6web staging live `legacy-sr` redirects to legacy-edge-cf-m6web.live.staging without a
  SID (its cdnHost has no `sid`) while that edge validates → 403, `refused wrongly` (Cause `validation-before-sid`).
- Left: show on each CloudFront part the function or Lambda@Edge that ran; the legacy CloudFront hop inside the
  Fastly lane (prod edge -> edge) is simulated but not drawn; matrix overrides (edge switch, rotation slots) are
  computed from the nominal edges' names and applied to the legacy pair as is.

## 2. `--json` — done 2026-11-06

`status`, `inventory show` (also whenever stdout is not a TTY), `autoconfig --list`, `trace --start`,
`matrix run|replay|diff|gap|rules`: `{ok, result, warnings, guardrails}` on stdout, key values of the bundles
redacted. Not yet: `run`, `sid`, `token`, `follow` (prose only).

## 3. `tiktok check --plan` — done 2026-11-06

`tiktok check --plan=PLAN.json[,…]` (`terraform show -json`, or a `.tfplan` shown in its layer): `matrix/plan.py`
applies the planned Fastly snippets (by name, subroutine and priority; dropped ones removed), dictionaries (as VCL
tables) and CloudFront function code to a copy of each touched profile's bundle (`<profile>+plan`), then
`matrix run` on the deployed and planned bundles (each touched base, `--aspects=pools=deployed`), the Verdict moves and the
new violations; exit 1 if any. The plan itself is run by a human or an agent with the right state key and workspace
(cdn-video CLAUDE.md); tiktok only reads it. Smoke: `token_config.enabled=false` on m6web staging live, chain family:
88/360 moved. Not simulated (listed as a warning): any other resource (backends, distributions' behaviors and function
associations, KVS keys, which Terraform does not manage), the Stream Router store, proxylegacy.

## 4. Guardrails inside the CLI — done 2026-11-06

`guardrails.check` on every external command of `autoconfig.run`: only reads (fastly list/describe, aws
get/list/describe, terraform plan/show/init/workspace) pass, so no write with any Fastly key, prod included.
`--json` output redacts every key value found in the bundles; the guardrails are printed in `tiktok` and in every
`--json` result. Not covered: the inventory's `collect.py` (cdn-video `.knowledge`, reads only) and the direct
`subprocess` calls of `catalog.py` / `matrix` (fixed read commands, gh, git, local builds).

## 5. Incident mode — done 2026-11-06

`tiktok incident URL [--since=1h] [--profile=ID] [--no-logs]`: the profile whose hosts include the URL's (prod first)
traced on the Tracer with real origins; per edge, the status and the step that answered (first blocking step, else the
last before the player: hop, part, rule, sources); the same path on the staging twin (`same` or the difference);
`deployed_moves` since the bundle's fetch; CloudFront and Fastly logs (Athena `athena.sh --preset status`) and Stream
Router logs (`nrql.py --preset status`) filtered on the content path. An edge URL (SID first) is traced from the SR
entry with its content path. First run: m6web prod live `hls-short-hd.m3u8` 403 at the middle Lambda@Edge
(video-manifest-rewriter-mpv2:15) on both edges, staging 200. Not done: the CloudFront and Fastly hop of an edge URL
traced as is (SID kept), the logs are not parsed (raw tables), the cdn-expert scripts bypass `guardrails.check`.

## 6. Freshness — done 2026-11-06

`tiktok status [--deployed] [--json]`: Tracer, selected profile, age of each bundle, inventory and last run;
`--deployed` compares the Fastly active version and the CloudFront `LastModifiedTime` with the bundle (read-only).
Not compared: the Stream Router store (the bundle records no version of it).

## Also pending

- `tiktok reconfig` once: the bundles get the legacy edges, the proxylegacy recv snippets (`proxy-recv.vcl`) and the
  new prod VoD profiles; needs AWS sessions (staging + prod) and `FASTLY_API_KEY_PROD`. Seen 2026-11-06:
  rtlde-rtlb2b-staging-live moved since its fetch (Fastly v4 -> v5, CloudFront edge and middle 2026-11-05 10:30Z).
- rtlhu VoD `/rtl.hu/` path: a separate cdn-video PR (CloudFront behavior + Fastly `protected_path`).
- cdn-video #290 `5cb83d7` (Fastly `token_config` absent = off) is pushed, not deployed: the
  `fastly-absent-switch-on` violations clear once it is.

## 7. Knowledge served by the CLI — done 2026-11-09

Decided 2026-11-06: what an agent must know is executable first (Oracle rules, `matrix/causes.py`, guardrails, profile
limits, detections that refuse or explain: `matrix/plan.traps`, the `when` facts of `notes.py`), then atomic notes
(`knowledge/notes.yaml`: id, kind must|gotcha|how|why, for, scope, when, ref) served by `tiktok notes --for=… --json`,
the `notes` of a command's `--json` (only those a state triggered) and the hooks of both repos' `.claude/settings.json`
(SessionStart: status + guide; PreToolUse Bash: must/gotcha notes, guardrail breaches denied). The costly mistakes are
unknown unknowns (base 0 silently on the local SR build): only state-triggered output catches them. Not yet:
`tiktok ask` (full text, BM25/rg); a vector index only when the corpus outgrows it (incidents, Confluence).
