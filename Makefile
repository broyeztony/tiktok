# tiktok — the harness commands. `make` alone lists the targets.
# Every e2e target is `tiktok <command>`; run `tiktok` for the whole command list.

SHELL         := /bin/bash
PREFIX        ?= $(HOME)/.local/bin
BIN           := $(PREFIX)/tiktok
PYTHON        ?= python3
SCENARIO_PY   := .local/scenario-venv/bin/python
STREAM_ROUTER ?= $(HOME)/Documents/stream-router

.DEFAULT_GOAL := help
.PHONY: help test test-python test-js e2e e2e-last e2e-all e2e-matrix e2e-plan e2e-snapshot e2e-minter e2e-follow e2e-ui e2e-ui-test e2e-setup e2e-clean install uninstall

help: ## List the available targets
	@grep -hE '^[a-z][a-zA-Z0-9_-]*:.*?## ' $(MAKEFILE_LIST) \
	  | awk -F':.*?## ' '{printf "  \033[1m%-14s\033[0m %s\n", $$1, $$2}'

e2e: ## Interactive harness: pick settings and cases, see results
	@./cli.py run

e2e-last: ## Re-run the previous harness selection without prompts
	@./cli.py last

e2e-all: ## Run every harness case non-interactively
	@./cli.py all

e2e-matrix: ## Print the case coverage matrix (token x fault x validator; no servers needed)
	@./cli.py coverage

e2e-plan: ## Regenerate TEST_PLAN.md from the case declarations
	@./cli.py check
	@./cli.py plan

e2e-minter: ## Install the BFF minter's dependencies (in the stream-router fixtures), so srtokens come from the real builder
	@command -v composer >/dev/null || { echo "composer is required: brew install composer"; exit 1; }
	cd "$(STREAM_ROUTER)/integration-tests/fixtures/bff-minter" && composer install --no-interaction --ignore-platform-req=ext-apcu
	@echo "srtokens will now be minted by the BFF's StreamRouterTokenBuilder (set BFF_DIR if the checkout is elsewhere)"

e2e-snapshot: ## Re-fetch the VCL and the CloudFront snapshot, run nothing
	@./cli.py refresh

e2e-follow: ## Walk one request hop by hop up to the manifest (servers must be running)
	@./cli.py follow

e2e-ui: ## Open the request debugger: trace one request through the chain, step by step
	@./cli.py trace --start --open

e2e-setup: ## Install isolated Python dependencies and Chromium for YAML scenarios / GIF export
	@test -x "$(SCENARIO_PY)" || $(PYTHON) -m venv .local/scenario-venv
	@"$(SCENARIO_PY)" -m pip install -r requirements-scenario.txt
	@"$(SCENARIO_PY)" -m playwright install chromium
	@echo "Scenario runtime ready. Run tiktok scenario normally; no venv activation needed."

e2e-ui-test: ## Unit-test the debugger's trace recorder and the CloudFront engine (no servers needed)
	@$(PYTHON) -m unittest tests.ui.test_recorder tests.test_inventory tests.test_matrix_oracle tests.test_matrix_engine
	@node --test tests/javascript/test_cf_engine.mjs

test: test-python test-js ## Run all Python and JavaScript unit tests

test-python: ## Run the Python unit tests (companion checkouts required by some tests)
	@$(PYTHON) -m unittest discover -s tests -t . -p 'test_*.py'

test-js: ## Run the CloudFront engine and URL picker tests
	@node --test tests/javascript/*.mjs

e2e-clean: ## Delete the harness's local artifacts (fetched VCL, logs, SID fixture)
	rm -rf .local

install: ## Install the `tiktok` command into PREFIX (default ~/.local/bin)
	@mkdir -p "$(PREFIX)"
	@ln -sf "$(CURDIR)/cli.py" "$(BIN)"
	@echo "installed $(BIN) -> $(CURDIR)/cli.py"
	@command -v tiktok >/dev/null || echo "note: $(PREFIX) is not in your PATH"

uninstall: ## Remove the installed `tiktok` command
	@rm -f "$(BIN)" && echo "removed $(BIN)"
