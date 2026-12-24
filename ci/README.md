# Integration CI dependencies

The hosted integration job uses Linux x86_64 and Python 3.12. Project and development dependencies come from the existing `uv.lock`; the additional Jupyter dependencies are pinned by `integration-requirements.txt` (including artifact hashes). The test job also constrains shared packages to the project lock and uses `uv pip check` to detect conflicts.

To refresh the extra lock after a deliberate dependency update, with uv 0.13.15:

```sh
constraints="$(mktemp)"
uv export --locked --format requirements-txt --no-hashes --no-header --no-emit-project --group dev > "$constraints"
uv pip compile --python-version 3.12 --python-platform x86_64-unknown-linux-gnu \
  --generate-hashes --constraint "$constraints" \
  -o ci/integration-requirements.txt ci/integration-requirements.in
rm "$constraints"
```

Run the complete integration suite, not only `test_server.py`. The CI gate rejects skipped tests (including expected failures) and sets `JUPYTER_LIVE_TEST_PYTHON` to the actual CI interpreter. The two selected-environment tests create distinct clean virtualenvs and install the same lock via `JUPYTER_LIVE_TEST_REQUIREMENTS`, reusing cached packages when possible and fetching any missing hash-pinned artifacts. A virtualenv selected in a test never silently falls back to unconstrained downloads in CI. A successful HTTP request or server startup does not alone prove kernel execution. Actual Linux support must be assessed from the workflow's results. No application credentials or elevated GitHub permissions are needed.
