# Development

The harness runs from a source checkout. `make install` links `cli.py` into
`~/.local/bin`; it does not copy the application or its operational data.
Run all commands below from the repository root.

## Directory map

```text
tiktok/                  Python application package
  cli.py                 Command dispatch and interactive CLI
  paths.py               Checkout and package paths
  autoconfig.py          Delivery bundle configuration
  cases.py               Case declarations and coverage reporting
  e2e_test.py             Executable integration harness used by the CLI
  scenario.py            YAML scenario execution
  explorer/              Explorer orchestration, HTTP server and static assets
  ui/                    Tracer, recording, APIs and static assets
  matrix/                Combinations, rules and execution
  inventory/             Inventory collection and transformations
  material/              Manifest classification and refresh
tests/                   Python unit tests, mirroring application areas
  ui/                    Tracer tests
  explorer/              Explorer tests
  javascript/            CloudFront engine and URL picker tests
scenarios/               YAML walkthroughs and their preparation scripts
docs/                    Design decisions, development and operational documents
knowledge/               Command guidance
delivery-catalog.json    Delivery profiles and material presets
.local/                  Ignored bundles, environments, logs and generated files
```

The root `cli.py`, `cases.py`, `e2e_test.py`, `scenario.py`, `vcl-candidate.py`
and `vod-candidate.py` retain their existing command-line interfaces. Likewise,
`ui/server.py`, `explorer/server.py`, the inventory scripts and
`material/classify.py` delegate to their package implementations. Keep these
launchers small: application changes belong in `tiktok/`.

The existing shell orchestration (`run.sh`, `follow.sh`, inventory and material
scripts) and CloudFront JavaScript engine remain at their documented locations.
The `ui/`, `explorer/` and `inventory/` directories also retain their user guides.

## Imports and paths

Use explicit package imports, such as `from tiktok.matrix import engine` or
`from tiktok.ui import delivery`. Within a subpackage, relative imports are also
appropriate. Importing application code must not rely on the current directory
or on adding another application directory to `sys.path`.

`tiktok.paths.ROOT` identifies the checkout; `PACKAGE` identifies the Python
package. Store runtime artifacts under the checkout's `.local/`, as before.
Static UI files live alongside their owning package. The compatibility launchers
resolve the checkout from their real path, including when invoked through the
installed symlink from another directory.

The integration harness still imports the Stream Router minter from that
checkout's fixture directory. Its external dependency and configuration are
unchanged. It remains in the application package because case discovery and
runtime commands use it; it is not part of offline unit-test discovery.

## Tests

Create the existing scenario environment with `make e2e-setup`, then run:

```sh
make test PYTHON=.local/scenario-venv/bin/python
```

To use an existing Python environment, install `requirements-scenario.txt`
there and pass its interpreter as `PYTHON`. Python tests use the standard
library's `unittest`; Node tests use its built-in test runner.

```sh
make test-python PYTHON=python3
make test-js
python3 -m unittest tests.test_notes tests.ui.test_recorder
python3 -m unittest tests.explorer.test_explorer
```

If pytest is already installed, `python3 -m pytest` discovers the same unit-test
directory through `pyproject.toml`. It does not collect the live integration harness.

Unit tests do not require deployed servers. Some tests require the Stream Router
fixture files and Terraform sources from the companion checkout, located through
`STREAM_ROUTER` (default `~/Documents/stream-router`). Notes reference checks also
inspect companion repositories when present. Missing fixtures remain test errors;
they are not silently skipped. Full pipeline and scenario runs additionally need
the tools, bundles and access described in the main README.

After changing case declarations, run `make e2e-plan` with the companion checkout
available to regenerate `TEST_PLAN.md`.
