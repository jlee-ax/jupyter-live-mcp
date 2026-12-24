# Grace maintainer control (Jupyter Live MCP)

**Activation snapshot:** discovery PR #7 ran all three actual hosted checks successfully at `bc558969dcaa6adfc00ada5231f7b47f37077531`; CI run 51528331837 included all five real MCP/Jupyter tests without skips, validator run 51528331974 established workflow ID 466485166, and the separately owner-approved amendment to ruleset 30399475 was verified at `2026-12-24T15:40:59.439+09:00`. Both observed values are pinned. The live workflow becomes reachable only when this exact reviewed final setup is merged after a separate explicit user approval. No automatic merge is enabled.

## Boundary

This controller is adapted from the verified Memory Agent implementation at `21648a006b89aebdaec05ffac8bcead965946a72`. It operates solely on `jlee-ax/jupyter-live-mcp` (repository ID 1412646681), with the existing private GitHub App installation and main-only environment. GitHub authenticates the owner account; the owner-facing client records the separate human approval in ChatGPT. Do not treat a candidate, a third-party comment, or a model's recommendation as human authorization.

The dedicated [control issue #6](https://github.com/jlee-ax/jupyter-live-mcp/issues/6), immutable ID 7238728226, accepts only owner-created exact commands. No secrets or credentials belong in issue commands, source or artifacts. Routine candidates may add or modify regular Python files in `src/jupyter_live_mcp/` or `tests/test_*.py` (including subdirectories). No deletion, rename, symlink, executable, config, instructions, workflows, dependency locks or control-policy changes. Maximum 10 changed files, 256 KiB each, 512 KiB total. Immutable base and candidate tree proof includes actual pinned CI definition, uv lock, integration requirements input and hash lock, pyproject and validator workflow.

## Creation

After independent review and tests on an exact staged tree, the owner-facing controller can prepare the immutable tree through its authorized connector. It does not create the actual commit/branch/PR. Use a fresh 128-bit nonce and title in canonical unpadded base64url on issue #6:

```text
/grace-maintainer create repo=jlee-ax/jupyter-live-mcp base=<40hex> tree=<40hex> manifest=<64hex> nonce=<32hex> title=<base64url>
```

Manifest is SHA-256 of UTF-8 JSON.stringify of sorted tuples `[path, oldBlobShaOrNull, newBlobSha, "100644"]`. The trusted workflow validates owner, created-only event, exact repository/issue, 15-minute lifetime, all immutable paths/modes/bytes and current main before obtaining the key. It reserves a nonce ref and uses GitHub's authenticated, signed GraphQL createCommitOnBranch with expected head CAS and no author overrides. Verify exact tree/parent, linked bot author and verified actual bot or GitHub web-flow signer, draft PR identity/tuple and a new App-authenticated creation receipt. No auto-merge; partial writes are investigated without replay or automatic cleanup.

## Merge

Only after separate exact user approval of that bot-created PR and reviewed head/base:

```text
/grace-maintainer merge repo=jlee-ax/jupyter-live-mcp pr=<number> head=<40hex> base=<40hex> method=squash
```

The original read-only validator accepts the same exact syntax with verb `validate`; it cannot mint or merge. It verifies the regular add/modify path statuses, exact pinned configuration blobs and primary CI evidence, but is not a full tree-mode/topology/manifest, App receipt, or all-three-check live-merge attestation. The live gates enforce all of those independently. A live merge requires the bot draft to be made ready after approval, exact active main ruleset, genuine creation receipt, immutable single-parent candidate proof, and latest exact GitHub Actions pull_request runs with all three authenticated checks: `quality`, `integration`, `test-validator`. Existing Jupyter CI workflow ID 466436409/immutable definition is pinned. Quality must execute locked uv setup, Ruff lint and format, basedpyright, unit pytest, wheel build. Integration must install the locked Jupyter dependencies and actually execute all scheduled isolated MCP/Jupyter cases; CI itself rejects skipped, failed, missing required and duplicate test identities. A job's green conclusion without its exact required executed steps is insufficient. Both workflow IDs, contents, exact PR/head/base/run/attempt/job IDs and Actions integration 15368 are checked. The main rules strictly require current-base checks, a PR, no deletion/force, no bypass, zero required GitHub reviews, and exactly the three contexts. The owner approval remains separate.

GitHub atomically pins head, not base. Native strict checks and monotonic protected main plus single-parent check prevent ordinary concurrent base changes. The controller submits a single guarded squash PUT, never replays it, and revokes the temporary per-repository App token on every exit where received (HTTP 204 required). After revocation, bounded read-only reconciliation verifies the exact PR/head/base/repository, actor, stable result SHA, tree/parent, linked author/verified trusted signer, current protected main and pinned rules. Accepted response, unknown response, and verified historical commit with unconfirmed current main are distinct. Up to five observations, initial then 1/2/4/6-second delays; process API budget 120 seconds plus 20-second revocation reserve. No repeated mutation or fallback merger. Independently monitor postmerge CI. Failure, cancellation, or lost token-mint response may require read-only inspection; token expiry is fallback, not a claim of guaranteed revocation.

## Credential and testing boundary

Only trusted default-branch code at the immutable issue-comment event SHA is loaded. Independent no-key preflight and final preflight precede key access. No candidate checkout/execution, shared cache, external action or untrusted shell expression in the privileged lane. The App token is scoped to this repository, Contents/Pull requests write with implicit metadata read; no workflow/admin permission. The App key remains encrypted in the existing main-only environment. No key is accessed by local tests.

The validator workflow runs `node --test .github/scripts/grace-approval-gate.test.cjs`, integrating all shared candidate and live mock regression suites, including the readback repair. Jupyter-specific tests additionally prove independent job-step policies, locked inputs, path scope, validator identity and exact rule shape. Local mock tests are not a hosted live authorization or evidence of a successful real Jupyter bot operation. Existing PR #4 remains untouched; after final setup, rebase its independently reviewed patch to current main for a new genuine bot candidate, full hosted checks and separate exact approval.

The GStack policy maps the actual saved_sessions.py source to existing sessions lifecycle tests, not a future test file. Any newly added tests are selected and verified on their actual candidate. GStack local checks never replace hosted locked CI.
