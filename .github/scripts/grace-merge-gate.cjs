'use strict';

// Read-only live preflight. The independently reviewed caller is responsible
// for issuing a one-shot SHA-bound merge, and only after recorded ChatGPT Allow.
const { isDeepStrictEqual } = require('node:util');
const { validate, requireEvidence, constants: C } = require('./grace-approval-gate.cjs');

const BOT = { id: 373008157, login: 'grace-maintainer[bot]' };
const REPO = 'jlee-ax/jupyter-live-mcp';
const ACTIONS_ID = 15368;
const RULESET_ID = 30399475;
// Draft uses observed pre-amendment timestamp; actual 3-check rules cannot pass until final pin.
const RULESET_UPDATED = Date.parse('2026-12-24T14:49:21.260+09:00');
const REQUIRED = [...C.JOBS, ...C.VALIDATOR_JOBS];
const PULL_PARAMETERS = {
  required_approving_review_count: 0, dismiss_stale_reviews_on_push: false,
  required_reviewers: [], require_code_owner_review: false, require_last_push_approval: false,
  required_review_thread_resolution: false, require_extra_approval_for_unattributed_changes: true,
  allowed_merge_methods: ['merge', 'squash', 'rebase'],
};

function bot(user) {
  return user?.id === BOT.id && user.login === BOT.login
    && (user.type === undefined || user.type === 'Bot');
}
function checkBotPR(pr) {
  requireEvidence(bot(pr.user) && /^grace\/candidate-[a-f0-9]{32}$/.test(pr.head.ref)
    && !/[\r\n]/.test(pr.head.ref), 'PR_NOT_BOT_CANDIDATE');
  requireEvidence(pr.mergeable === true && pr.mergeable_state === 'clean', 'PR_MERGEABLE_NOT_CLEAN');
}
function parseCandidateBody(body, cmd) {
  const m = typeof body === 'string' && body.match(
    /^Automated maintenance candidate\. Reviewed before creation; no auto-merge\.\n\nCandidate tree: ([a-f0-9]{40})\nManifest SHA-256: ([a-f0-9]{64})\nBase: ([a-f0-9]{40})\nExact owner approval is required before merging\.$/);
  requireEvidence(m && m[0] === body && m[3] === cmd.base, 'PR_CANDIDATE_BODY_INVALID');
  return { tree: m[1], manifest: m[2], base: m[3] };
}
// A linked Git commit author can be spoofed with commit metadata; PR
// conversation comments identify the actual API actor. Require an exact
// creation receipt issued by the app for this immutable candidate.
const RECEIPT_PREFIX = 'Grace maintainer creation receipt:';
function creationReceiptBody({ head, base, tree, manifest, nonce }) {
  const exactHex = (s, n) => typeof s === 'string' && s.length === n && /^[a-f0-9]+$/.test(s);
  requireEvidence(exactHex(head, 40) && exactHex(base, 40) && exactHex(tree, 40)
    && exactHex(manifest, 64) && exactHex(nonce, 32), 'CREATION_RECEIPT_TUPLE_INVALID');
  return RECEIPT_PREFIX + ' head=' + head + ' base=' + base + ' tree=' + tree
    + ' manifest=' + manifest + ' nonce=' + nonce;
}
function checkCreationReceipt(receipt, prNumber, expectedBody) {
  requireEvidence(receipt?.body === expectedBody && typeof expectedBody === 'string'
    && expectedBody.startsWith(RECEIPT_PREFIX) && bot(receipt.user) && receipt.user.type === 'Bot'
    && Number.isSafeInteger(receipt.id) && receipt.id > 0
    && Number.isSafeInteger(prNumber) && prNumber > 0
    && receipt.issue_url === 'https://api.github.com' + C.ROOT + '/issues/' + prNumber
    && receipt.created_at === receipt.updated_at
    && Number.isFinite(Date.parse(receipt.created_at))
    && (receipt.performed_via_github_app == null || receipt.performed_via_github_app.id === 6373254),
  'CREATION_RECEIPT_INVALID');
  return { id: receipt.id, body: receipt.body, created_at: receipt.created_at, updated_at: receipt.updated_at };
}
async function readCreationReceipt(read, pr, cmd, candidate, approvalComment) {
  const comments = await read('/issues/' + cmd.pr + '/comments?per_page=100');
  requireEvidence(Array.isArray(comments) && comments.length < 100
    && (pr.comments === undefined || (Number.isSafeInteger(pr.comments)
      && pr.comments === comments.length)), 'CREATION_RECEIPT_LIST_INCOMPLETE');
  const receipts = comments.filter(c => typeof c?.body === 'string' && c.body.startsWith(RECEIPT_PREFIX));
  requireEvidence(receipts.length === 1, 'CREATION_RECEIPT_MISSING_OR_DUPLICATED');
  const receipt = checkCreationReceipt(receipts[0], cmd.pr,
    creationReceiptBody({ head: cmd.head, base: cmd.base, tree: candidate.tree,
      manifest: candidate.manifest, nonce: pr.head.ref.slice('grace/candidate-'.length) }));
  requireEvidence(Date.parse(receipt.created_at) <= Date.parse(approvalComment.created_at),
    'CREATION_RECEIPT_INVALID');
  return receipt;
}
// GraphQL createCommitOnBranch derives the author from the authenticated
// caller, while GitHub signs web-style commits. Permit only that known signing
// identity or the bot itself, and require GitHub's REST verification evidence.
function checkCommitAttribution(display) {
  requireEvidence(bot(display?.author) && display.author.type === 'Bot',
    'COMMIT_NOT_BOT_AUTHORED');
  const signer = display.committer;
  requireEvidence((bot(signer) && signer.type === 'Bot')
    || (signer?.id === 19864447 && signer.login === 'web-flow' && signer.type === 'User'),
  'COMMIT_SIGNER_NOT_TRUSTED');
  requireEvidence(display.commit?.verification?.verified === true
    && display.commit.verification.reason === 'valid', 'COMMIT_SIGNATURE_NOT_VALID');
}
function checkBotAuthor(commit, cmd, candidate) {
  requireEvidence(commit?.sha === cmd.head, 'COMMIT_NOT_BOT_AUTHORED');
  checkCommitAttribution(commit);
  requireEvidence(commit.commit?.tree?.sha === candidate.tree, 'HEAD_CANDIDATE_TREE_MISMATCH');
}
function safePath(path) {
  return typeof path === 'string' && !/[\r\n]/.test(path)
    && /^(?:src\/jupyter_live_mcp\/(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_-]+\.py|tests\/(?:[A-Za-z0-9_-]+\/)*test_[A-Za-z0-9_-]+\.py)$/.test(path);
}
function checkSafeFiles(files) {
  const seen = new Set();
  for (const file of files) {
    requireEvidence(safePath(file.filename) && !seen.has(file.filename)
      && ['added','modified'].includes(file.status) && file.previous_filename === undefined,
    'CANDIDATE_PATH_OUTSIDE_SCOPE');
    seen.add(file.filename);
  }
}
async function verifyCandidateTreeProof(get, cmd, candidate, files) {
  const { validateCandidateTree } = require('./grace-candidate-gate.cjs');
  const proof = await validateCandidateTree({ get, base: cmd.base, tree: candidate.tree,
    manifest: candidate.manifest });
  const changes = Array.isArray(proof) ? proof : proof?.changes;
  requireEvidence(Array.isArray(changes) && changes.length === files.length
    && changes.every(([path, previous]) => files.some(f => f.filename === path
      && f.status === (previous === null ? 'added' : 'modified'))),
  'CANDIDATE_COMPARISON_TREE_MISMATCH');
}
function checkRuleDefinitions(rules) {
  requireEvidence(Array.isArray(rules) && rules.length === 4, 'RULES_MISSING_OR_CHANGED');
  const byType = new Map(rules.map(r => [r.type, r]));
  requireEvidence(byType.size === 4 && byType.has('deletion') && byType.has('non_fast_forward')
    && isDeepStrictEqual(byType.get('pull_request')?.parameters, PULL_PARAMETERS),
  'RULES_MISSING_OR_CHANGED');
  const status = byType.get('required_status_checks')?.parameters;
  requireEvidence(status?.strict_required_status_checks_policy === true
    && status.do_not_enforce_on_create === false && Array.isArray(status.required_status_checks)
    && status.required_status_checks.length === REQUIRED.length
    && REQUIRED.every(name => status.required_status_checks.filter(c =>
      c.context === name && c.integration_id === ACTIONS_ID).length === 1),
  'RULES_CHECKS_NOT_STRICT');
}
async function checkRules(read) {
  const set = await read('/rulesets/' + RULESET_ID);
  requireEvidence(set?.id === RULESET_ID && set.target === 'branch'
    && set.source_type === 'Repository' && set.source === REPO && set.enforcement === 'active'
    && Date.parse(set.updated_at) === RULESET_UPDATED
    && isDeepStrictEqual(set.conditions?.ref_name, { include: ['refs/heads/main'], exclude: [] })
    && (set.bypass_actors === undefined || (Array.isArray(set.bypass_actors) && set.bypass_actors.length === 0))
    && (set.current_user_can_bypass === undefined || set.current_user_can_bypass === 'never'),
  'RULESET_NOT_PINNED_OR_BYPASS');
  checkRuleDefinitions(set.rules);
  const effective = await read('/rules/branches/main?per_page=100&page=1');
  requireEvidence(Array.isArray(effective) && effective.every(r => r.ruleset_id === RULESET_ID
    && r.ruleset_source_type === 'Repository' && r.ruleset_source === REPO),
  'EFFECTIVE_RULES_MISMATCH');
  checkRuleDefinitions(effective);
}
async function checkAuthenticChecks(read, cmd, groups) {
  const all = await read('/commits/' + cmd.head + '/check-runs?filter=all&per_page=100');
  requireEvidence(Array.isArray(all?.check_runs) && Number.isSafeInteger(all.total_count)
    && all.total_count === all.check_runs.length && all.total_count <= 100, 'CHECK_RUN_LIST_INCOMPLETE');
  for (const { run, jobs } of groups) {
    requireEvidence(Number.isSafeInteger(run.check_suite_id), 'CHECK_SUITE_ID_MISSING');
    for (const job of jobs) {
      const checks = all.check_runs.filter(c => c.name === job.name);
      const matching = checks.filter(c => c.id === job.id);
      requireEvidence(Number.isSafeInteger(job.id) && matching.length === 1
        && checks.every(c => Number.isSafeInteger(c.id) && c.app?.id === ACTIONS_ID
          && c.head_sha === cmd.head && c.id <= job.id),
      'CHECK_RUN_MISSING_FORGED_OR_NEWER');
      const check = matching[0];
      requireEvidence(check.status === 'completed' && check.conclusion === 'success'
        && check.check_suite?.id === run.check_suite_id
        && check.details_url === 'https://github.com/' + REPO + '/actions/runs/' + run.id + '/job/' + job.id,
      'CHECK_RUN_NOT_AUTHENTIC_SUCCESS');
    }
  }
}
// Always select the merge validation command explicitly; caller cannot turn off
// stricter rules by supplying an alternate verb.
async function validateMerge({ env, event, get, now }) {
  return validate({ env, event, get, now, verb: 'merge' });
}
async function validateMainRules(get) {
  return checkRules(path => get(C.ROOT + path));
}
module.exports = { validateMerge, validateMainRules, checkBotPR, checkBotAuthor, checkCommitAttribution, checkSafeFiles, parseCandidateBody, creationReceiptBody, checkCreationReceipt, readCreationReceipt, verifyCandidateTreeProof, checkRules,
  checkAuthenticChecks, constants: { BOT, ACTIONS_ID, RULESET_ID, RULESET_UPDATED, REQUIRED, PULL_PARAMETERS } };
