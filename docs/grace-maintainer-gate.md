# Grace maintainer control (Jupyter Live MCP)

**Historical activation snapshot (2026-12-24):** discovery PR #7 ran all three actual hosted checks successfully at `bc558969dcaa6adfc00ada5231f7b47f37077531`; CI run 51528331837 included all five real MCP/Jupyter tests without skips, validator run 51528331974 established workflow ID 466485166, and the separately owner-approved amendment to ruleset 30399475 was verified at `2026-12-24T15:40:59.439+09:00`. The observed workflow and ruleset IDs remain pinned; the current CI definition is the reviewed #31 version. The live workflow was activated after separate owner-approved setup; GitHub auto-merge is not enabled. Actual protected ordinary merges and separately authorized setup merges are distinct.

## Boundary

This controller is adapted from the verified Memory Agent implementation at `21648a006b89aebdaec05ffac8bcead965946a72`. It operates solely on `jlee-ax/jupyter-live-mcp` (repository ID 1412646681), with the existing private GitHub App installation and main-only environment. GitHub authenticates the owner account; the owner-facing client records the separate human approval in ChatGPT. Do not treat a candidate, a third-party comment, or a model's recommendation as human authorization.

The dedicated [control issue #6](https://github.com/jlee-ax/jupyter-live-mcp/issues/6), immutable ID 7238728226, accepts only owner-created exact commands. No secrets or credentials belong in issue commands, source or artifacts. Routine candidates may add or modify regular Python files in `src/jupyter_live_mcp/` or `tests/test_*.py` (including subdirectories), and may modify only the two existing root files `README.md` and `README.ko.md` for genuine documentation/architecture corrections. No arbitrary Markdown, deletion, rename, symlink, executable, config, instructions, workflows, dependency locks or control-policy changes. Maximum 10 changed files, 256 KiB each, 512 KiB total; READMEs are independently limited to 64 KiB each and valid UTF-8 text. For README changes, the immutable candidate tree proof checks both documents including an unchanged counterpart, rejects ambiguous/unsupported flowchart markup, and requires exactly one identical Mermaid architecture block in both languages. The trusted Node test also checks the actual checkout. No renderer or candidate code runs inside the privileged controller. Immutable base and candidate tree proof includes actual pinned CI definition, uv lock, integration requirements input and hash lock, pyproject and validator workflow.

## One reviewed release transition

The fourth product candidate has a dedicated, exact transition in the trusted
validator. The [release fixture](../.github/scripts/grace-release.test.cjs)
lists the reviewed paths, old and new Git blobs, and new byte lengths. The
validator pins the SHA-256 of the sorted manifest, the exact count and total
size, and a second SHA-256 over the outgoing ordered JSON pairs of path and
canonical base64 contents. Only that delta can update the two package inputs
and the listed root documents together. No general limit, file mode or
workflow exception applies. The README checks and per-file limits still apply.

First review and merge the owner-authorized setup separately. It keeps both
package files unchanged so the existing trusted publisher can review it.
Rebuild the product tree on the verified setup squash and verify the same
manifest. The setup squash must have only the pinned prior main as parent.
The issue command must bind the actual setup commit and rebuilt tree. A
different main or product delta expires the transition and requires a fresh
setup review. Unrelated routine changes can continue with the complete
protected pin set unchanged on both sides.

The maintainer and reviewer independently check the immutable trees for
this transition. Routine creation still runs through issue #6. Require
the three genuine checks, independent approval on the exact candidate,
separate explicit owner approval, protected squash and post-main checks.
Once merged, the new package pair is pinned. Routine work cannot change
either package input or roll back the transition.

## Creation

After independent review and tests on an exact staged tree, the owner-facing controller can prepare the immutable tree through its authorized connector. It does not create the actual commit/branch/PR. Use a fresh 128-bit nonce and title in canonical unpadded base64url on issue #6:

```text
/grace-maintainer create repo=jlee-ax/jupyter-live-mcp base=<40hex> tree=<40hex> manifest=<64hex> nonce=<32hex> title=<base64url>
```

Manifest is SHA-256 of UTF-8 JSON.stringify of sorted tuples `[path, oldBlobShaOrNull, newBlobSha, "100644"]`. The trusted workflow validates owner, created-only event, exact repository/issue, 15-minute lifetime, all immutable paths/modes/bytes and current main before obtaining the key. It reserves a nonce ref and uses GitHub's authenticated, signed GraphQL createCommitOnBranch with expected head CAS and no author overrides. For the owner-directed operational maintenance stream, the commit body includes the fixed GitHub-linked public no-reply trailer `Co-authored-by: jlee-ax <298689536+jlee-ax@users.noreply.github.com>`. The transport accepts only this exact body, never a caller-supplied identity or extra trailer. Raw Git and linked commit display messages must both match before a draft PR is opened. The App remains the actual primary author and the GitHub signature must be valid. Verify exact tree/parent, linked bot author and verified actual bot or GitHub web-flow signer, draft PR identity/tuple and a new App-authenticated creation receipt. No auto-merge; partial writes are investigated without replay or automatic cleanup.

## Merge

Only after actual owner authorization for that exact bot-created PR and reviewed head/base, and genuine independent technical approval of its current immutable candidate:

```text
/grace-maintainer merge repo=jlee-ax/jupyter-live-mcp pr=<number> head=<40hex> base=<40hex> method=squash
```

The original read-only validator accepts the same exact syntax with verb `validate`; it cannot mint or merge. It verifies the regular add/modify path statuses, exact pinned configuration blobs and primary CI evidence, but is not a full tree-mode/topology/manifest, App receipt, or all-three-check live-merge attestation. The live gates enforce all of those independently. A live merge requires the bot draft to be made ready after approval, exact active main ruleset, genuine creation receipt, immutable single-parent candidate proof, and latest exact GitHub Actions pull_request runs with all three authenticated checks: `quality`, `integration`, `test-validator`. Existing Jupyter CI workflow ID 466436409/immutable definition is pinned. Quality must execute locked uv setup, Ruff lint and format, basedpyright, unit pytest, wheel build. Integration must install the locked Jupyter dependencies and actually execute all scheduled isolated MCP/Jupyter cases; CI itself rejects missing cumulative baseline or floor identities and requires actual JUnit equality with the selected inventory, with no skipped, failed, duplicate or unexpected executed identities. A job's green conclusion without its exact required executed steps is insufficient. Both workflow IDs, contents, exact PR/head/base/run/attempt/job IDs and Actions integration 15368 are checked. The main rules strictly require current-base checks, a PR, no deletion/force, no bypass, zero required GitHub reviews, and exactly the three contexts. The owner approval remains separate. The separate Grace Reviewer App (`grace-reviewer[bot]`, actor 373222178) records the genuine independent technical `APPROVED` review anchored to the exact current candidate head. The owner-facing coordinator verifies that record before the exact owner-authorized merge command. Since #31 the trusted live Maintainer preflight independently verifies the genuine exact-review evidence and causal publication, as detailed below. Neither the owner account nor the maintainer self-approves in place of the reviewer. Native rule review counts remain unchanged and co-authorship does not substitute for approval.

For the exact single-PR GET, the Maintainer uses the same REST version as the Reviewer (2022-11-28). On [PR #38](https://github.com/jlee-ax/jupyter-live-mcp/pull/38), the 2026-03-10 response omitted `merge_commit_sha` while the PR was clean, stopping [preflight](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51898594907) before key access. The controller still requires the synthetic commit, its exact candidate tree and ordered base and head parents. A missing or invalid SHA still stops the merge. Other routes, including the merge PUT, retain 2026-03-10.

GitHub atomically pins head, not base. Native strict checks and monotonic protected main plus single-parent check prevent ordinary concurrent base changes. The controller verifies the fixed owner trailer and exact signed candidate headline against the PR before key retrieval and again before its one guarded squash PUT. It supplies the immutable candidate headline plus PR number and the same fixed trailer as the squash message; a modified PR title or arbitrary body is rejected. Raw and linked final commit messages must retain exactly one owner trailer, allowing only GitHub's known redundant bot trailer. It never replays the PUT, and revokes the temporary per-repository App token on every exit where received (HTTP 204 required). After revocation, bounded read-only reconciliation verifies the exact PR/head/base/repository, actor, stable result SHA, tree/parent, linked author/verified trusted signer, current protected main and pinned rules. The selected GitHub REST API version can return `merge_commit_sha:null` even for an actually merged PR, as independently observed after Memory Agent PR #14. If a merged PR omits its actor or SHA, require a complete bounded issue-events page with exactly one GitHub-generated merged event, canonical same-repository event and commit URLs, exact bot actor, commit SHA consistent with the accepted response and any observed SHA, and event time consistent with the approval and any PR merge timestamp. Present contradictory or malformed PR metadata is fatal, not a fallback trigger. The immutable commit/tree/parent/signature, current protected main and rules proofs still must succeed. The fallback uses only existing read-only permissions after App-token revocation. Accepted response, unknown response, and verified historical commit with unconfirmed current main are distinct. Up to five observations, initial then 1/2/4/6-second delays; process API budget 120 seconds plus 20-second revocation reserve. No repeated mutation or fallback merger. Independently monitor postmerge CI. Failure, cancellation, or lost token-mint response may require read-only inspection; token expiry is fallback, not a claim of guaranteed revocation.

## Credential and testing boundary

Only trusted default-branch code at the immutable issue-comment event SHA is loaded. Independent no-key preflight and final preflight precede key access. No candidate checkout/execution, shared cache, external action or untrusted shell expression in the privileged lane. The App token is scoped to this repository, Contents/Pull requests write with implicit metadata read; no workflow/admin permission. The App key remains encrypted in the existing main-only environment. No key is accessed by local tests.

The controller includes regression cases for absent PR metadata, exact GitHub-generated event fallback, incomplete/ambiguous events, actor/link/SHA/time conflicts, and no duplicate mutation. The validator workflow runs `node --test .github/scripts/grace-approval-gate.test.cjs`, integrating all shared candidate and live mock regression suites, including the readback repair. Jupyter-specific tests additionally prove independent job-step policies, locked inputs, path scope, validator identity and exact rule shape. The owner co-author policy includes strict candidate and squash message regressions, malformed or missing/duplicate/unrelated identities, mutable title rejection before key access, and no second merge on readback conflict. Local mock tests are not proof of live co-author rendering or actual review publication. Actual earlier ordinary bot merges [#27](https://github.com/jlee-ax/jupyter-live-mcp/pull/27) and [#30](https://github.com/jlee-ax/jupyter-live-mcp/pull/30) verified linked bot authorship, the exact owner co-author, signed commits, genuine Grace Reviewer approvals and complete hosted checks. The #31 intrinsic review gate is now on protected main with its independently reviewed hosted and post-main checks; its first subsequent ordinary bot merge still requires actual verification. The original activation plan left [PR #4](https://github.com/jlee-ax/jupyter-live-mcp/pull/4) untouched; as of 2026-12-25 it remains open and is not authorization to rebase or merge automatically. Any future work must be reviewed against the then-current main.

The GStack policy maps the actual saved_sessions.py source to existing sessions lifecycle tests, not a future test file. Any newly added tests are selected and verified on their actual candidate. GStack local checks never replace hosted locked CI. For each README architecture correction, inspect the exact current code and both existing figures first. Update them only if the represented architecture, components, protocols or data flow actually change or a genuine cumulative omission is established. Use the same Mermaid block in both READMEs, localize explanatory prose, and render the exact block with an official pinned Mermaid renderer locally (for example DOM-free Mermaid 13.0.0 installed in an isolated temporary tool directory with lifecycle scripts disabled). Inspect the rendered SVG and independently review its semantics; record the source hash and rendering result before creating the immutable candidate. The exact README paths map to the existing required trusted controller test command in GStack. Hosted tests validate the conservative flowchart syntax and parity, not pixels or a full Mermaid render; do not claim rendering unless it was actually performed. No secrets, real token values, credentials or private paths belong in the diagrams.


## Cumulative integration and independent approval gate

The protected integration workflow separately collects the exact immutable PR
base (or single-parent protected main push predecessor) in an isolated archive
using the locked pytest/Jupyter environment. The actual PR checkout must have
the expected base/head parents and the candidate head tree. The 18 individually
verified integration identities from #30 are a permanent floor; the selected
candidate inventory must also retain all cases collected from the immutable base.
The actual JUnit result must match that selected inventory exactly, with no
missing, extra, duplicate, failed, skipped or malformed cases. Newly verified
cases are part of the next base. A deliberate rename/removal requires separately
reviewed protected migration; a marker or collection change cannot silently
delete existing coverage. The same locked dependency, genuine Actions check,
required job and step policies remain. The baseline and selected inventories
are retained beside the JUnit artifact. The protected self-contained verifier
contains the regression cases exercising its actual executable functions, and CI
runs these cases before the verifier. This is a completeness assertion for
reviewed tests, not proof against hostile Python deliberately fabricating its own
test reports.

Ordinary protected Maintainer merge now intrinsically requires the genuine
independent Reviewer App's unique current-head APPROVED review, not merely
the external coordinator's assertion. It binds exact actor, canonical immutable
owner review command, packet decision digest/nonce/evidence, base/head/tree,
current CI run and attempt/job evidence, signed candidate and synthetic tree.
The exact successful trusted publisher run and both required jobs must establish
causal publication before the separate owner merge command. A safe preflight-only
resume is supported only when its original dispatch demonstrably never started
the publisher. Creation of a candidate remains independent of later review.
Read-only evidence includes complete historical canonical dispatch uniqueness,
including earlier schema or edited owner commands, and current CI/publisher
attempts and official checks refreshed before privilege and the one-shot SHA-bound
merge. Only exact content-addressed Git blob bytes independently verified by
object SHA may be re-used inside one invocation; no mutable review, comment,
CI, run, branch or signature evidence is cached. Existing API and revocation
deadlines remain unchanged; a changed/missing/dismissed review, incomplete paginated history or stale
authorization fails closed. Any known token is revoked on late failure. The
native ruleset and owner approval remain unchanged. This preflight is not an
atomic condition on GitHub's merge endpoint: it does not prevent dismissal
after the last read, nor claim native rules impose a particular reviewer for all
manual operations. A separate owner-authorized native rules change would be
needed to strengthen that boundary.

Protected workflow/hash or gate migrations, or other changes outside the
ordinary candidate path allowlist (including companion documentation), cannot
be submitted through the ordinary routine policy. They require separate exact owner authorization,
independent source/acceptance review, actual required hosted checks, a distinct
owner-approved protected setup PR merge, and post-main validation; never
relax protection, bypass the gate, fabricate an independent review, or treat
a local check as hosted success. The ordinary reviewer publisher cannot
approve a change to the CI definition pinned by the current main; this
bootstrap limitation is explicit and scoped to the separately reviewed
migration. When an owner-authored setup changes no pinned CI definition or lock,
the separate reviewer can publish a genuine `mode=setup` technical review; it
still grants no merge permission. Keep setup scope separately owner-authorized,
with no policy widening.
