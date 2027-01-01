# Required checks

One [read-only workflow](../.github/workflows/ci.yml) runs on pull requests to `main` and on the merged branch. All three checks are required. The owner opens the PR directly and publishes the independent reviewer’s full assessment as a review comment. See [AGENTS.md](../AGENTS.md) for merge and release approval.

| Check | What must pass | Evidence |
| --- | --- | --- |
| `quality` | Ruff, formatting, basedpyright, non-integration tests and a wheel build on Python 3.12 | `quality-results` with `test-results/unit.xml` and the wheel in `dist/` |
| `integration` | Verifier self-tests and the real cumulative Jupyter suite on Python 3.12 | `integration-results` with base, selection and JUnit reports |
| `test-validator` | Installation of the same wheel on Python 3.11, dependency and CLI checks, package bytes, release identity, bilingual architecture and the unit report | `validator-results` with `validator.xml` |

## Reproduce the distribution check

Use a clean checkout with one wheel. Run [the development checks](../README.md#development-and-verification) with `--junitxml=test-results/unit.xml` on the non-integration pytest command. To inspect a hosted build, extract its `quality-results` artifact at the matching checkout root instead. Keep the installed environment separate from the editable project.

```sh
(
  export UV_PROJECT_ENVIRONMENT="$(mktemp -d)/installed"
  uv sync --locked --group dev --no-install-project --python 3.11
  uv pip install --python "$UV_PROJECT_ENVIRONMENT/bin/python" --offline --no-deps dist/*.whl
  uv pip check --python "$UV_PROJECT_ENVIRONMENT/bin/python"
  "$UV_PROJECT_ENVIRONMENT/bin/jupyter-live-mcp" --help
  "$UV_PROJECT_ENVIRONMENT/bin/python" -I -m pytest ci/test_distribution.py --junitxml=test-results/validator.xml
)
```

Compare the tested source with the built and installed modules. An editable import, mismatched release, duplicate wheel member, missing module, empty report or skipped unit case fails validation. Only Python modules are currently distributed in this package. Review any new runtime data files together with the packaging contract.

## Integration CI dependencies

The hosted integration job uses Linux x86_64 and Python 3.12. Project and development dependencies come from the existing `uv.lock`; the additional Jupyter dependencies are pinned by `integration-requirements.txt` (including artifact hashes). The test job also constrains shared packages to the project lock and uses `uv pip check` to detect conflicts.

To refresh the extra lock after a deliberate dependency update, with uv 0.13.15:

```sh
constraints="$(mktemp)"
uv export --locked --format requirements-txt --no-hashes --no-header --no-emit-project --group dev > "$constraints"
uv pip compile --python-version 3.12 --python-platform x86_64-unknown-linux-gnu --generate-hashes --constraint "$constraints" -o ci/integration-requirements.txt ci/integration-requirements.in
rm "$constraints"
```

A change to a protected dependency or CI definition is a separately authorized migration; ordinary maintenance candidates cannot silently change the lock or verifier. Do not relax dependency versions or skip tests to obtain a green result.

## Cumulative integration acceptance

Run the complete actual integration suite, not only `test_server.py`. The protected workflow runs the self-tests in `ci/test_integration_inventory.py` before invoking the same file as its executable integration verifier. That verifier checks the exact event checkout: for a pull request, the synthetic commit must have the expected base/head parents and the candidate head tree; a protected main push must have the exact preceding commit as its parent. It collects the immutable base in an isolated archive with the locked environment and checks the actual candidate's selected integration cases against both the permanent floor and the cumulative base set. Eighteen individually verified real integration case identities through #30 form the existing floor. New tests may be selected after independent review and become part of the next base when verified. Removing, renaming or deselecting a required floor/base identity fails selection; a selected identity missing from the executed JUnit, an executed identity outside the selected inventory, or a skipped, expected-failing, failed, erroneous or duplicate case fails the execution comparison. Deliberate changes to established test identities require a separately reviewed migration; do not change markers simply to remove coverage.

The `integration-results` artifact contains all three proof files: `integration-baseline.json`, `integration-selected.json`, and `integration.xml`. The selected set must retain the floor and every base identity, and the executed JUnit set must match that selected set exactly, with no duplicates, failures, errors or skips. Verify the actual workflow's immutable commit/tree tuple and these artifacts, not merely a green status or a claimed test total. The separate required validator tests and quality job still apply.

The workflow sets `JUPYTER_LIVE_TEST_PYTHON` to the actual CI interpreter and `JUPYTER_LIVE_TEST_REQUIREMENTS` to the hash-pinned extra lock in the selected source. It sets `PIP_NO_INDEX=1` after dependency preparation to prevent unconstrained fallback. The two selected-environment tests create distinct clean virtualenvs using the same lock and available cached artifacts. A virtualenv selected in a test must not silently fall back to unconstrained downloads. A successful HTTP request or server startup does not alone prove notebook kernel execution. Manual workflow dispatch checks the current immutable snapshot; it is not a substitute for the exact required pull-request workflow evidence. An ordinary local pytest run is useful but not the same protected acceptance gate. This completeness check assumes the test semantics are independently reviewed; it is not an anti-tampering proof against arbitrary Python that fabricates its own report. No application credentials or elevated GitHub permissions are needed.

See [the verification record](../VERIFICATION.md) for the exact actual hosted results and platform scope.
