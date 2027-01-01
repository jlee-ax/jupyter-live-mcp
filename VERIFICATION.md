# Verification record

[English](VERIFICATION.md) | [한국어](VERIFICATION.ko.md)

## First beta · Scope and limitations

The first beta uses Datalayer in the selected Python environment. The two development comparisons below used different builds. Neither measures the time a model needs to respond. Use the evidence for the exact release package when deciding whether to deploy it.

| Scenario | Observed result | Limit |
| --- | --- | --- |
| Missing tool reply, development build `d1fc49f` | All three products answered the follow-up correctly in all six runs. Live also recovered the original output, refused a stale edit and ran the correction once in 6/6 runs. MCP Jupyter Notebook 0.12.0 and Datalayer 2.3.1 with Yjs each met the combined conditions in 0/6. | A test client withheld a completed response. This does not establish recovery after a kernel or machine failure. Datalayer with Loro was outside the comparison. |
| Four questions after loading data, development build `ed4035c` against `49852d8` | Across twelve paired sessions with 5,000 or 50,000 customers, the median paired speed ratio was 1.092 for the questions and 1.203 for the full session. The full-session p95 rose from 15.52 to 17.30 seconds. | The questions missed the 1.10 target. MCP Jupyter Notebook was faster by a median of 118 ms per matched task. A separate shutdown issue also ruled out this build. |

Keep the original execution receipt, visible output and disk save separate. The [shutdown guidance](README.md) explains what to do if a previously opened editor closed before its last change could be verified. The older figures below cover different tasks and software versions.

## Local performance comparison · 2026-12-28

On one Apple M1 with Python 3.12.13, we ran all six orderings of three installed servers. Each started a new Jupyter session, then repeated ten tasks on the same five-cell notebook. Each task read a cell, changed and executed it, read the output and checked the counters from separate code on the same kernel. We used four calls when the server combined edit and execution, otherwise five. All 60 tasks per product returned the expected values. An independent live connection confirmed the final notebook state in each session.

| Server | Warm median / p95 | Median from startup to ten completed tasks |
| --- | ---: | ---: |
| Jupyter Live MCP, direct mode (local build `efbe21b`, 5 MCP calls per task) | 138 / 233 ms | 6.21 s |
| [Datalayer 2.3.1](https://pypi.org/project/jupyter-mcp-server/2.3.1/) with Yjs | 2,093 / 2,126 ms | 28.39 s |
| [MCP Jupyter Notebook 0.12.0](https://pypi.org/project/mcp-jupyter-notebook/0.12.0/) with collaboration required | 21 / 35 ms | 5.08 s |

This measures the direct MCP client, local JupyterLab 4.7 and kernel. Servers requiring an external Jupyter instance started after it was ready. Its startup time is included. The managed server could overlap startup work. Measurements exclude shutdown, model inference and the final independent inspection. Recovery guarantees differ between servers. Compare your own workload before estimating a speedup.

## Protected baseline after PR #50 · 2026-12-27

[Commit `b555f47`](https://github.com/jlee-ax/jupyter-live-mcp/commit/b555f47b27f4f3cc575002d161f16c10b6045aee) includes shared sessions, ordered code submission and notebook recovery. The [Linux quality and integration jobs](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/52088183648) passed 354 non-integration tests, 34 inventory checks and 27 real integration cases. The [separate validator](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/52088183701) passed 794 checks. A local macOS run covered the same 27 integration identities with platform-specific test harness adjustments.

These results apply only to that commit. For later changes, check the target commit, the [workflow runs](https://github.com/jlee-ax/jupyter-live-mcp/actions/workflows/ci.yml) and the published test artifacts. The distribution version alone cannot identify a build. See the [installation guide](README.md#check-the-installation) for platform requirements.

## Historical baseline after PR #31 · 2026-12-25

[Protected main through PR #31](https://github.com/jlee-ax/jupyter-live-mcp/commit/f0123524d6b2fbb0e7182154e53addc1cd8e403a), Linux x86_64 hosted runner, Python 3.12, locked dependencies. These results refer to the exact development source, not a newly published version.

| Check | Actual hosted result |
| --- | --- |
| Quality | [Run 51724086271](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271): 188 unit tests passed, zero skips; lint, formatting, strict type check and wheel build passed |
| Native gate tests | [Run 51724086200](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086200): 777 passed, zero skips |
| Real integration | [Run 51724086271, integration job](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271/job/159897451318): 18 passed without skips, 954.77 s |
| Protected integration verifier | 34 self-tests passed; independently archived baseline 18, selected suite 18, and executed JUnit 18 exact identities, with zero skips, failures, errors or duplicates |
| Official result artifact | integration-results ID 17825705149 (SHA-256 `105e1525466f26de3f670050e61fab2aeeb56a7247bd4c084b5b84a5e03b3d79`); all three proof files verified |

The actual protected push checked the exact previous commit `2bc59cbd69cf0d5903e5c787949d421d218cc27c` and resulting main/tree `f0123524d6b2fbb0e7182154e53addc1cd8e403a` / `e076b9f8cec9fb0478f9f44221a36a3285f53003`. PR #31 strengthens cumulative test identity checks and the ordinary protected Maintainer merge review gate; it does not add a notebook runtime feature. The earlier [#30 product-source push](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701530) passed 188 unit and all 18 real integration cases without skips (1010.01 s), and its [validator](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701556) passed 731.

Actual covered behavior includes isolated Python environment selection and notebook execution, authenticated process control and explicit saved-session attach to the same live generation; native generation verification without an additional browser frontend; opt-in persistent-controller reconnect; tracked queue receipts after controller death; busy saved-UID observation with the controlled runtime; automatic same-owner nested-backend retirement and known-UID observation without a replacement backend, replay or manual repair; existing offline browser output continuity; and the optional private document source/owner boundary. The private profile check after #31 reported an exact owner, eleven denied cases, an existing-room read, stale-owner rejection and no new kernels during observation. This last test verifies private provenance infrastructure, not automatic public notebook selection or document recovery.

At #31, automatic recovery covered known submitted receipts with a surviving owner. Windows execution and the Codex plugin selection UI were outside that verification. No result guarantees exactly-once execution for all operations, restoration of dead-kernel memory, file-system isolation or a general speed advantage.

## Reproduce the integration suite locally on Linux

Use the locked Linux x86_64 environment with Python 3.12 and uv 0.13.15, as specified in the [CI workflow](.github/workflows/ci.yml) and [CI dependencies](ci/README.md). From the exact source root: Provide `google-chrome` or `chromium` on `PATH` for the browser checks. Use an isolated test environment.

```sh
uv sync --locked --group dev --python 3.12
constraints="$(mktemp)"
uv export --locked --format requirements-txt --no-hashes --no-header --no-emit-project --group dev > "$constraints"
uv pip install --strict --require-hashes --constraint "$constraints" -r ci/integration-requirements.txt
uv pip check
rm "$constraints"
PIP_NO_INDEX=1 JUPYTER_LIVE_TEST_PYTHON="$PWD/.venv/bin/python" \
  JUPYTER_LIVE_TEST_REQUIREMENTS="$PWD/ci/integration-requirements.txt" \
  uv run --locked --no-sync pytest -m integration --junitxml=test-results/integration.xml
```

Hosted CI sets `PIP_NO_INDEX=1` after installing the locked dependencies to prevent unconstrained fallback in the selected test environments. A local equivalent requires access to the hash-pinned artifacts; an absent artifact is not a reason to change the lock. The direct local suite is not by itself a fresh hosted acceptance result. Check the exact workflow run and cumulative proof artifact (baseline and selected JSON plus integration XML) before claiming current Linux behavior. Do not skip a failure caused by a missing kernel, browser or environment.

## Historical 0.1.0 baseline (October 2026)

The following checks and reproduction commands apply only to the October 2026 source.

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
