# CLAUDE.md
This is `tiktok`, the harness of the core video stack (stream-router, cdn-video, the edges and origins between them); its knowledge is served by itself.
Start with `tiktok guide --json`; before a command, `tiktok notes --for="<command>" --json` (the `.claude/settings.json` hooks do both).
A new fact goes in `knowledge/notes.yaml` (one note per fact), not in this file. It reads the stack at `$STREAM_ROUTER` and `$CDN_VIDEO` (default `~/Documents/<repo>`).
Tests (no servers needed): `.local/scenario-venv/bin/python -m unittest discover -p 'test_*.py' && .local/scenario-venv/bin/python -m unittest discover -s ui -p 'test_*.py' && node --test test_cf_engine.mjs ui/test_url_picker.mjs` (`make e2e-setup` creates the venv). After a case change, `make e2e-plan`.
Guardrails: never `terraform apply` (give the plan, a human applies) · prod is read-only · never print or pass key values on argv.
Commit and push each change, on `main` unless told otherwise: the user is the only maintainer and reviewer. Elsewhere (stream-router, cdn-video), no commit or push without an explicit order.
