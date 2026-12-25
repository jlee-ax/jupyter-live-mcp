# Verification record

[English](VERIFICATION.md) | [한국어](VERIFICATION.ko.md)

## Current verified development baseline — 2026-12-25

[Protected main through PR #31](https://github.com/jlee-ax/jupyter-live-mcp/commit/f0123524d6b2fbb0e7182154e53addc1cd8e403a), Linux x86_64 hosted runner, Python 3.12, locked dependencies. These results refer to the exact development source, not a newly published version.

| Check | Actual hosted result |
| --- | --- |
| Quality | [Run 51724086271](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271): 188 unit tests passed, zero skips; lint, formatting, strict type check and wheel build passed |
| Native gate tests | [Run 51724086200](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086200): 777 passed, zero skips |
| Real integration | [Run 51724086271, integration job](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271/job/159897451318): 18 passed without skips, 954.77 s |
| Protected integration verifier | 34 self-tests passed; independently archived baseline 18, selected suite 18, and executed JUnit 18 exact identities, with zero skips, failures, errors or duplicates |
| Official result artifact | integration-results ID 17825705149 (SHA-256 `105e1525466f26de3f670050e61fab2aeeb56a7247bd4c084b5b84a5e03b3d79`); all three proof files verified |

The actual protected push checked the exact previous commit `2bc59cbd69cf0d5903e5c787949d421d218cc27c` and resulting main/tree `f0123524d6b2fbb0e7182154e53addc1cd8e403a` / `e076b9f8cec9fb0478f9f44221a36a3285f53003`. PR #31 strengthens cumulative test identity checks and the ordinary protected Maintainer merge review gate; it does not add a notebook runtime feature. The earlier [#30 product-source push](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701530) passed 188 unit and all 18 real integration cases without skips (1010.01 s), and its [validator](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701556) passed 731.

Actual covered behavior includes isolated Python environment selection and notebook execution, authenticated process control and explicit saved-session attach to the same live generation; native generation verification without an additional browser frontend; opt-in persistent-controller reconnect; tracked queue receipts after controller death; busy saved-UID observation with the controlled runtime; automatic same-owner nested-backend retirement and known-UID observation without a replacement backend, replay or manual repair; existing offline browser output continuity; and the optional private document source/owner boundary. The current post-main private profile marker again reports an exact owner, eleven denied cases, an existing-room read, stale-owner rejection and no new kernels during observation. This last test verifies private provenance infrastructure, not automatic public notebook selection or document recovery.

Current limitations: automatic recovery is limited to known submitted receipts in the surviving owner; no universal exactly-once execution, automatic outer-controller/host recovery, dead-kernel memory restoration, arbitrary document rebind or file-system sandbox. Windows execution of the current development source and the actual Codex plugin selection UI remain unverified. The dated macOS and Codex CLI historical checks below describe earlier source, not tests of current main. The matched experiments do not establish general speed superiority.

### Reproduce the current integration suite

Use the locked Linux x86_64 environment with Python 3.12 and uv 0.13.15, as specified in the [CI workflow](.github/workflows/ci.yml) and [CI dependencies](ci/README.md). From the exact source root:

```sh
uv sync --locked --group dev --python 3.12
constraints="$(mktemp)"
uv export --locked --format requirements-txt --no-hashes --no-header --no-emit-project --group dev > "$constraints"
uv pip install --strict --require-hashes --constraint "$constraints" -r ci/integration-requirements.txt
uv pip check
rm "$constraints"
JUPYTER_LIVE_TEST_PYTHON="$PWD/.venv/bin/python" \
  JUPYTER_LIVE_TEST_REQUIREMENTS="$PWD/ci/integration-requirements.txt" \
  uv run --locked --no-sync pytest -m integration --junitxml=test-results/integration.xml
```

Hosted CI sets `PIP_NO_INDEX=1` after installing the locked dependencies to prevent unconstrained fallback in the selected test environments. A local equivalent requires access to the hash-pinned artifacts; an absent artifact is not a reason to change the lock. The direct local suite is not by itself a fresh hosted acceptance result. Check the exact workflow run and cumulative proof artifact (baseline and selected JSON plus integration XML) before claiming current Linux behavior. Do not skip a failure caused by a missing kernel, browser or environment.

## Historical 0.1.0 baseline (October 2026)

The record, reproduction commands and scope below describe the historical baseline; the current table above takes precedence.

- Code and package verification date: 2026-10-10
- Runtime environment: macOS, Python 3.12

### Check results

| Check | Result |
| --- | --- |
| All tests | 18 passed in 53.51s; no failures or skipped tests |
| Ruff linting and formatting | Passed |
| basedpyright | 0 errors, 0 warnings |
| Wheel and source distribution builds | Passed |
| Wheel installed in a separate uv tool environment | CLI environment inspection returned `ready=true` |
| MCP initialization with the installed wheel | 7 management tools, `selection_required` state; Jupyter not started |
| Server and session control tests in a fresh analysis environment | 6 passed |

### Session and notebook execution

Notebooks were created in `teaching-env` and `research-env`, with code cells inserted, executed, and read through MCP. Outputs confirmed the selected environment's `sys.prefix` and the result `42`.

Session initialization checks the kernel's `sys.executable` and `sys.prefix` against the selected environment. If verification fails, the MCP backend and Jupyter session are stopped and an error is returned.

Verified behaviors:

- Preserve the virtual environment identity when the Python executable is a symbolic link, and check required package versions
- Refuse to overwrite an existing environment path
- Reject unauthenticated Jupyter access
- Reject Python replacement in an active session
- Clean up the session if backend startup fails
- Keep Jupyter running after MCP disconnect and stop it on explicit request

### Dependency compatibility

`code-sandboxes 1.10.0` did not recognize the `jupyter` backend name used by Datalayer `jupyter-mcp-server 1.1.4`. Execution was verified after pinning the dependency to `code-sandboxes==0.17.0` in environment checks and installation requirements.

### Installation from GitHub

The source at [commit 7d4f4c0](https://github.com/jlee-ax/jupyter-live-mcp/commit/7d4f4c06f98d0358177510799626a2f00b065773) was installed in a separate uv tool environment. Environment inspection with the installed CLI returned `ready=true`.

### Codex CLI verification (2026-10-15)

The source at [commit 99fb018](https://github.com/jlee-ax/jupyter-live-mcp/commit/99fb018628523ca9b21531c7498c96ad31915222) was installed and manually registered as an MCP server. In Codex CLI, the discovered environments were listed and the project's `.venv` was selected. The Jupyter server and kernel were confirmed to run in that environment, and JupyterLab was opened in a browser.

The [screen recording](docs/assets/codex-install-and-start.gif) was captured in a JupyterLab terminal. Browser authentication used a local verification helper.

### Reproduce integration tests

Run these commands from the repository root on macOS. Install the Jupyter dependencies in the development environment and set `JUPYTER_LIVE_TEST_PYTHON` to include the session lifecycle test.

```sh
uv sync --group dev --python 3.12
uv pip install --python .venv/bin/python \
  'jupyterlab>=4,<5' \
  'jupyter-collaboration>=4,<5' \
  'ipykernel>=6,<8' \
  'jupyter-mcp-server==1.1.4' \
  'code-sandboxes==0.17.0'
JUPYTER_LIVE_TEST_PYTHON="$PWD/.venv/bin/python" \
  uv run --no-sync pytest -m integration
```

### Validation scope

| Target | Status |
| --- | --- |
| CLI, MCP, and Jupyter execution on macOS with Python 3.12 | Verified |
| Manual MCP registration, environment selection, and Jupyter startup in Codex CLI | Verified on 2026-10-15 |
| Windows and Linux execution | Not verified |
| Codex plugin installation and UI for selecting an environment | Not verified |
| GitHub Actions execution | Hosted CI configured in `.github/workflows/ci.yml`. Check actual run results before claiming Linux verification. |
