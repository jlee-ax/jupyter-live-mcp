'use strict';

// Evidence validator only. This module cannot mint tokens or merge PRs.
const fs = require('node:fs');
const { createHash } = require('node:crypto');

const REPO = 'jlee-ax/jupyter-live-mcp';
const REPO_ID = 1412646681;
const OWNER_ID = 298689536;
const ROOT = '/repos/' + REPO;
const CI_ID = 466436409;
const CI_PATH = '.github/workflows/ci.yml';
// Audited CI definition. A deliberate CI change requires separate review.
const CI_BLOB = 'c6b91e0f27002ecd84fe9e6fe5e28c886c5d67b7';
const TTL_MS = 15 * 60 * 1000;
const SHA = /^[a-f0-9]{40}$/;
const JOBS = ['quality', 'integration'];
const STEPS = Object.freeze({
  quality: Object.freeze([
    'Run actions/checkout@11d5960a326750d5838078e36cf38b85af677262',
    'Run astral-sh/setup-uv@d0cc045d04ccac9d8b7881df0226f9e82c39688e',
    'Run uv sync --locked --group dev',
    'Run uv run --locked --no-sync ruff check .',
    'Run uv run --locked --no-sync ruff format --check .',
    'Run uv run --locked --no-sync basedpyright',
    "Run uv run --locked --no-sync pytest -m 'not integration' --junitxml=test-results/unit.xml",
    'Run uv build --wheel --no-sources',
  ]),
  integration: Object.freeze([
    'Run actions/checkout@11d5960a326750d5838078e36cf38b85af677262',
    'Run astral-sh/setup-uv@d0cc045d04ccac9d8b7881df0226f9e82c39688e',
    'Run uv sync --locked --group dev',
    'Install locked Jupyter test dependencies',
    'Exercise all real MCP and Jupyter integration tests',
  ]),
});
const NOT_MERGED = 'VALIDATED_BUT_NOT_MERGED';
// Observed on discovery PR #7, exact successful hosted validator run 51528331974.
const VALIDATOR_ID = 466485166;
const VALIDATOR_PATH = '.github/workflows/grace-approval-validator-tests.yml';
const VALIDATOR_BLOB = '29166fe7a5d962be2769d34ae7bbac4a31cb0732';
const VALIDATOR_JOBS = ['test-validator'];
const VALIDATOR_STEPS = [
  'Run actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683',
  'Run actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020',
  'Run node --version && node --test .github/scripts/grace-approval-gate.test.cjs',
];
const PROTECTED_BLOBS = Object.freeze({
  ".github/workflows/ci.yml": "c6b91e0f27002ecd84fe9e6fe5e28c886c5d67b7",
  "uv.lock": "ada5026bff52f54135a887e0920959fdfc5b961e",
  "ci/integration-requirements.in": "d6458a2294ea63ffee432b0d23e1ae434b95a6fa",
  "ci/test_integration_inventory.py": "8062645b354e9964ecdd5e062627e9554ebf28b5",
  "ci/integration-requirements.txt": "4ea4a1fe8fffdeeaf510a4d4f29c97078a87ab3f",
  "pyproject.toml": "f4214b41cb09946c01db8e1a41b24a74a91b333b",
  ".github/workflows/grace-approval-validator-tests.yml": "29166fe7a5d962be2769d34ae7bbac4a31cb0732"
});
const VALIDATOR_FILENAME = VALIDATOR_PATH.split('/').pop();


class GateError extends Error {}
function requireEvidence(condition, code) {
  if (!condition) throw new GateError(code);
}

// Shared with the single-file standalone validator and the publisher,
// where the candidate loader is intentionally unavailable.
const MAX_BLOB = 256 * 1024, MAX_TOTAL = 512 * 1024;
const README_PATHS = Object.freeze(['README.md', 'README.ko.md']);
const MAX_README = 64 * 1024;
const sha = s => typeof s === 'string' && s.length === 40 && SHA.test(s);
const digest = (algorithm, bytes) => createHash(algorithm).update(bytes).digest('hex');
const check = requireEvidence;

// The future setup squash is the product base. Its SHA is bound at dispatch.
const RELEASE = Object.freeze({
  beforeSetup: 'ecea95e2ef426f8d61f41584cfba01349fcfead1',
  manifest: 'b53dc9484faa795d7721b9cff11693d09dbe6d251666a6070bedbd743b137ecf',
  payload: '7ee22ad9fdfff19063efd5e38c73f61499f93a5a26092a04f6e108474b65920e',
  count: 36,
  bytes: 1038714,
  extra: Object.freeze(['CHANGELOG.ko.md', 'CHANGELOG.md', 'VERIFICATION.ko.md', 'VERIFICATION.md', 'pyproject.toml', 'uv.lock']),
  previous: Object.freeze({
    ...PROTECTED_BLOBS,
    'uv.lock': 'a948450ec67747fe5f1b418670953f5a5b168562',
    'pyproject.toml': 'c29f8856baba7aadcea1cfebebccfbfe511e7cff',
  }),
});
// An ordinary candidate must keep the complete base pin set unchanged.
// Select the set by the lock, then verify every file on both sides.
function pinsForBase(lock) {
  return lock === RELEASE.previous['uv.lock'] ? RELEASE.previous : PROTECTED_BLOBS;
}
function releaseExtra(path) {
  return RELEASE.extra.includes(path);
}
function treeEntries(result, expected) {
  check(result?.sha === expected && result.truncated === false && Array.isArray(result.tree)
    && result.tree.length > 0 && result.tree.length <= 1000, 'TREE_INCOMPLETE');
  const all = new Map(), folded = new Set(), files = new Map();
  for (const entry of result.tree) {
    const path = entry?.path;
    check(typeof path === 'string' && path.length <= 240 && path.split('/').every(p =>
      p.length > 0 && p.length <= 100 && p !== '.' && p !== '..' && p.toLowerCase() !== '.git'
      && !/[^A-Za-z0-9._-]/.test(p) && !p.endsWith('.')) && !folded.has(path.toLowerCase()) && sha(entry.sha), 'TREE_ENTRY_INVALID');
    check((entry.type === 'tree' && entry.mode === '040000') ||
      (entry.type === 'blob' && entry.mode === '100644' && Number.isSafeInteger(entry.size) && entry.size >= 0), 'TREE_MODE_INVALID');
    all.set(path, entry); folded.add(path.toLowerCase());
    if (entry.type === 'blob') files.set(path, entry);
  }
  const parents = new Set();
  for (const path of all.keys()) {
    const slash = path.lastIndexOf('/');
    if (slash >= 0) {
      const parent = path.slice(0, slash);
      check(all.get(parent)?.type === 'tree', 'TREE_TOPOLOGY_INVALID');
      parents.add(parent);
    }
  }
  for (const [path, entry] of all) if (entry.type === 'tree') check(parents.has(path), 'EMPTY_TREE_INVALID');
  return files;
}
function isReadmePath(path) {
  return README_PATHS.includes(path);
}
function permitted(path) {
  return typeof path === 'string' && !/[\r\n]/.test(path)
    && (isReadmePath(path) || /^(?:src\/jupyter_live_mcp\/(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_-]+\.py|tests\/(?:[A-Za-z0-9_-]+\/)*test_[A-Za-z0-9_-]+\.py)$/.test(path));
}
function changesFor(oldFiles, newFiles, release) {
  const changes = [];
  for (const path of oldFiles.keys()) check(newFiles.has(path), 'DELETE_NOT_ALLOWED');
  for (const [path, entry] of newFiles) {
    const previous = oldFiles.get(path);
    if (previous?.sha === entry.sha) { check(previous.size === entry.size, 'TREE_BLOB_SIZE_MISMATCH'); continue; }
    check((permitted(path) || (release && previous && releaseExtra(path))) && entry.size <= MAX_BLOB, 'CHANGE_NOT_ALLOWED');
    if (isReadmePath(path)) check(previous && entry.size > 0 && entry.size <= MAX_README, 'README_CHANGE_NOT_ALLOWED');
    changes.push([path, previous?.sha ?? null, entry.sha, '100644']);
  }
  check(release ? changes.length === RELEASE.count : changes.length > 0 && changes.length <= 10, 'CHANGE_COUNT_INVALID');
  const size = changes.reduce((total, change) => total + newFiles.get(change[0]).size, 0);
  check(release ? size === RELEASE.bytes : size <= MAX_TOTAL, 'TOTAL_SIZE_EXCEEDED');
  return changes.sort((a,b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
}
async function readCandidateProof({ get, base, tree, manifest }) {
  check(sha(base) && sha(tree) && typeof manifest === 'string' && manifest.length === 64
    && /^[a-f0-9]{64}$/.test(manifest), 'TREE_COMMAND_INVALID');
  const read = path => get(ROOT + path);
  const cmd = { base, tree, manifest };
  const commit = await read('/git/commits/' + cmd.base);
  check(commit?.sha === cmd.base && sha(commit.tree?.sha) && commit.tree.sha !== cmd.tree, 'BASE_TREE_INVALID');
  const oldFiles = treeEntries(await read('/git/trees/' + commit.tree.sha + '?recursive=1'), commit.tree.sha);
  const newFiles = treeEntries(await read('/git/trees/' + cmd.tree + '?recursive=1'), cmd.tree);
  const release = manifest === RELEASE.manifest;
  const before = pinsForBase(oldFiles.get('uv.lock')?.sha);
  if (release) {
    check(before === RELEASE.previous && Array.isArray(commit.parents)
      && commit.parents.length === 1 && commit.parents[0].sha === RELEASE.beforeSetup,
      'RELEASE_BASE_INVALID');
  }
  const after = release ? PROTECTED_BLOBS : before;
  for (const [path, expected] of Object.entries(after)) {
    check(oldFiles.get(path)?.sha===before[path] && newFiles.get(path)?.sha===expected,
      'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED');
  }
  const changes = changesFor(oldFiles, newFiles, release);
  check(digest('sha256', Buffer.from(JSON.stringify(changes), 'utf8')) === cmd.manifest, 'MANIFEST_MISMATCH');
  return { changes, oldFiles, newFiles };
}

function parseCommand(body, verb = 'validate') {
  requireEvidence(verb === 'validate' || verb === 'merge', 'VERB_INVALID');
  const m = typeof body === 'string' && body.match(
    /^\/grace-maintainer (validate|merge) repo=jlee-ax\/jupyter-live-mcp pr=([1-9][0-9]{0,9}) head=([a-f0-9]{40}) base=([a-f0-9]{40}) method=squash$/,
  );
  requireEvidence(m && m[0] === body && m[1] === verb, 'COMMAND_INVALID');
  return { pr: Number(m[2]), head: m[3], base: m[4], method: 'squash' };
}

function fresh(comment, now) {
  const stamp = Date.parse(comment.created_at);
  requireEvidence(Number.isFinite(stamp) && stamp <= now && now - stamp <= TTL_MS,
    'COMMENT_EXPIRED_OR_INVALID_TIME');
  requireEvidence(comment.created_at === comment.updated_at, 'COMMENT_EDITED');
}
function checkComment(comment, original, cmd, now) {
  requireEvidence(comment?.id === original.id && Number.isSafeInteger(comment.id)
    && comment.id > 0 && comment.user?.id === OWNER_ID && comment.user.login === 'jlee-ax'
    && comment.author_association === 'OWNER'
    && comment.issue_url === 'https://api.github.com' + ROOT + '/issues/' + cmd.pr,
  'COMMENT_IDENTITY_MISMATCH');
  requireEvidence(comment.body === original.body && comment.created_at === original.created_at
    && comment.updated_at === original.updated_at, 'COMMENT_CHANGED');
  fresh(comment, now);
}

function checkEvent(env, event, now, verb) {
  requireEvidence(env.GITHUB_EVENT_NAME === 'issue_comment' && event?.action === 'created'
    && env.GITHUB_RUN_ATTEMPT === '1', 'EVENT_INVALID_OR_RERUN');
  requireEvidence(env.GITHUB_REPOSITORY === REPO && env.GITHUB_REPOSITORY_ID === String(REPO_ID)
    && event.repository?.id === REPO_ID && event.repository?.full_name === REPO
    && event.repository.owner?.id === OWNER_ID && event.repository.default_branch === 'main'
    && env.GITHUB_REF === 'refs/heads/main', 'REPOSITORY_MISMATCH');
  requireEvidence(env.GITHUB_ACTOR_ID === String(OWNER_ID) && event.sender?.id === OWNER_ID
    && event.sender.login === 'jlee-ax' && env.GITHUB_ACTOR === 'jlee-ax', 'NOT_OWNER');
  requireEvidence(event.issue?.pull_request && event.issue?.state === 'open', 'NOT_OPEN_PR_EVENT');
  const cmd = parseCommand(event.comment?.body, verb);
  requireEvidence(event.issue.number === cmd.pr && SHA.test(env.GITHUB_SHA)
    && env.GITHUB_SHA === cmd.base && cmd.head !== cmd.base, 'APPROVAL_TUPLE_MISMATCH');
  checkComment(event.comment, event.comment, cmd, now);
  return cmd;
}

function checkPR(pr, cmd) {
  requireEvidence(pr?.number === cmd.pr && Number.isSafeInteger(pr.id) && pr.id > 0 && pr.state === 'open' && pr.draft === false
    && pr.merged === false && pr.base?.ref === 'main'
    && pr.base.repo?.id === REPO_ID && pr.head?.repo?.id === REPO_ID
    && typeof pr.head.ref === 'string' && pr.head.ref.length > 0
    && pr.head.ref !== 'main' && pr.head.sha === cmd.head && pr.base.sha === cmd.base,
  'PR_STATE_OR_SHA_MISMATCH');
}
function checkBranch(branch, sha, name) {
  requireEvidence(branch?.name === name && branch.commit?.sha === sha, 'BRANCH_SHA_MISMATCH');
}

function checkChanges(comparison, pr, cmd, merge, release) {
  // Immutable SHA comparison, not the mutable PR-number files endpoint.
  requireEvidence(comparison?.base_commit?.sha === cmd.base
    && comparison.merge_base_commit?.sha === cmd.base && comparison.status === 'ahead'
    && comparison.ahead_by === 1 && comparison.behind_by === 0
    && comparison.total_commits === 1 && Array.isArray(comparison.commits)
    && comparison.commits.length === 1 && comparison.commits[0].sha === cmd.head,
  'COMPARISON_TUPLE_MISMATCH');
  const files = comparison.files;
  requireEvidence(Array.isArray(files) && Number.isSafeInteger(pr.changed_files)
    && pr.changed_files > 0 && (release || pr.changed_files <= (merge ? 100 : 10))
    && files.length === pr.changed_files, 'CHANGED_FILES_INCOMPLETE');
  const blocked = path => typeof path !== 'string' || !path || (!merge && /[\r\n]/.test(path))
    || path === '.github' || path.startsWith('.github/')
    || path === 'docs/grace-maintainer-gate.md'
    || (!merge && !permitted(path) && !(release && releaseExtra(path)));
  for (const file of files) {
    requireEvidence(!blocked(file.filename)
      && (file.status !== 'renamed' || (typeof file.previous_filename === 'string'
      && !blocked(file.previous_filename)))
      && (file.previous_filename === undefined || !blocked(file.previous_filename))
      && (merge || (['added','modified'].includes(file.status) && file.previous_filename === undefined
        && (!isReadmePath(file.filename) || file.status === 'modified'))),
    'PROTECTED_PATH_CHANGED');
  }
}

function checkCIRun(result, cmd, pr, workflowId = CI_ID, workflowPath = CI_PATH) {
  requireEvidence(Array.isArray(result?.workflow_runs) && Number.isSafeInteger(result.total_count)
    && result.total_count === result.workflow_runs.length && result.total_count <= 100,
  'CI_LIST_INCOMPLETE');
  const runs = result.workflow_runs.filter(r => r.workflow_id === workflowId);
  requireEvidence(runs.length > 0 && runs.every(r => Number.isSafeInteger(r.id)
    && Number.isSafeInteger(r.run_number)), 'CI_MISSING');
  runs.sort((a, b) => b.run_number - a.run_number);
  requireEvidence(runs.length === 1 || runs[0].run_number > runs[1].run_number,
    'CI_RUN_AMBIGUOUS');
  const run = runs[0];
  requireEvidence(run.repository?.id === REPO_ID && run.head_repository?.id === REPO_ID
    && run.path === workflowPath && run.head_sha === cmd.head && run.event === 'pull_request'
    && run.status === 'completed' && run.conclusion === 'success'
    && Number.isSafeInteger(run.run_attempt) && run.run_attempt > 0,
  'CI_LATEST_NOT_SUCCESSFUL');
  requireEvidence(Array.isArray(run.pull_requests) && run.pull_requests.length === 1,
    'CI_PR_AMBIGUOUS');
  const tuple = run.pull_requests[0];
  requireEvidence(tuple.number === cmd.pr && tuple.id === pr.id
    && tuple.head?.repo?.id === REPO_ID && tuple.base?.repo?.id === REPO_ID
    && tuple.head.sha === cmd.head && tuple.base.sha === cmd.base
    && tuple.head.ref === pr.head.ref && tuple.base.ref === 'main', 'CI_TUPLE_MISMATCH');
  return run;
}

function checkCIJobs(result, run, cmd, jobNames = JOBS, steps = STEPS) {
  const selected = [];
  requireEvidence(Array.isArray(result?.jobs) && result.total_count === jobNames.length
    && result.jobs.length === jobNames.length, 'CI_MATRIX_INCOMPLETE');
  for (const name of jobNames) {
    const matches = result.jobs.filter(job => job.name === name);
    requireEvidence(matches.length === 1, 'CI_MATRIX_AMBIGUOUS');
    const job = matches[0];
    requireEvidence(job.head_sha === cmd.head && job.run_id === run.id
      && job.run_attempt === run.run_attempt && job.status === 'completed'
      && job.conclusion === 'success' && Array.isArray(job.steps), 'CI_JOB_NOT_SUCCESSFUL');
    selected.push(job);
    const requiredSteps = Array.isArray(steps) ? steps : steps[name];
    requireEvidence(Array.isArray(requiredSteps) && requiredSteps.length > 0, 'CI_STEP_POLICY_MISSING');
    for (const stepName of requiredSteps) {
      const matches = job.steps.filter(step => step.name === stepName);
      requireEvidence(matches.length === 1 && matches[0].status === 'completed'
        && matches[0].conclusion === 'success', 'CI_REQUIRED_STEP_NOT_SUCCESSFUL');
    }
  }
  return selected;
}

// Resolve only the fixed workflow filename on this repository. Production
// activation pins the observed numeric ID; lookup also catches disabled/recreated workflows.
async function validatorIdentity(read) {
  const workflow = await read('/actions/workflows/' + VALIDATOR_FILENAME);
  requireEvidence(Number.isSafeInteger(workflow?.id) && workflow.id > 0 &&
    workflow.path === VALIDATOR_PATH && workflow.name === 'Grace maintainer validator tests' &&
    workflow.state === 'active' && workflow.id === VALIDATOR_ID,
  'VALIDATOR_IDENTITY_MISMATCH');
  return workflow.id;
}

async function validate({ env, event, get, now = Date.now, verb = 'validate' }) {
  const cmd = checkEvent(env, event, now(), verb);
  const merge = verb === 'merge';
  const mergeChecks = merge ? require('./grace-merge-gate.cjs') : null;
  const read = path => get(ROOT + path);
  const commentPath = '/issues/comments/' + event.comment.id;
  const prPath = '/pulls/' + cmd.pr;
  const readComment = async () => checkComment(await read(commentPath), event.comment, cmd, now());
  await readComment();
  const pr = await read(prPath);
  checkPR(pr, cmd);
  let candidate, creationReceipt, synthetic, reviewProof;
  if (merge) {
    mergeChecks.checkBotPR(pr);
    candidate = mergeChecks.parseCandidateBody(pr.body, cmd);
  }
  await checkBranch(await read('/branches/main'), cmd.base, 'main');
  const commit = await read('/git/commits/' + cmd.head);
  requireEvidence(commit.sha === cmd.head && Array.isArray(commit.parents)
    && commit.parents.length === 1 && commit.parents[0].sha === cmd.base,
  'HEAD_NOT_SINGLE_COMMIT_ON_BASE');
  // Exact one-commit routine/validation comparisons do not need pagination.
  // GitHub emits a self-first Link for the optional paging query even when
  // the complete response contains one commit. Keep the explicit no-Link
  // guard on the unpaged route; the existing exact body and tree checks follow.
  const comparison = await read('/compare/' + cmd.base + '...' + cmd.head);
  const release = !merge && pr.changed_files === RELEASE.count;
  checkChanges(comparison, pr, cmd, merge, release);
  if (release) {
    const { changes } = await readCandidateProof({ get, base: cmd.base, tree: commit.tree?.sha, manifest: RELEASE.manifest });
    requireEvidence(changes.every(([path, previous, next]) => comparison.files.some(file =>
      file.filename === path && file.sha === next && file.status === (previous === null ? 'added' : 'modified'))),
    'RELEASE_COMPARISON_MISMATCH');
  }
  if (merge) {
    mergeChecks.checkSafeFiles(comparison.files, candidate.manifest);
    requireEvidence(commit.tree?.sha === candidate.tree, 'HEAD_CANDIDATE_TREE_MISMATCH');
    mergeChecks.checkBotAuthor(await read('/commits/' + cmd.head), cmd, candidate);
    await mergeChecks.verifyCandidateTreeProof(get, cmd, candidate, comparison.files);
    creationReceipt = await mergeChecks.readCreationReceipt(read, pr, cmd, candidate, event.comment);
    synthetic = await mergeChecks.verifySynthetic(read, pr, cmd, candidate.tree);
    await mergeChecks.checkRules(read);
  }
  let pins = PROTECTED_BLOBS;
  for (const sha of [cmd.base, cmd.head]) {
    const ci = await read('/contents/' + CI_PATH + '?ref=' + sha);
    requireEvidence(ci?.type === 'file' && ci.sha === CI_BLOB, 'CI_DEFINITION_CHANGED');
    if (!merge) {
      // The standalone read-only lane also binds the actual reviewed lock/config
      // definitions. The full path/mode/manifest proof remains mandatory for live.
      const files = new Map([[CI_PATH, ci.sha]]);
      for (const path of Object.keys(PROTECTED_BLOBS)) {
        if (path===CI_PATH) continue;
        const pinned=await read('/contents/'+path+'?ref='+sha);
        requireEvidence(pinned?.type==='file','PROTECTED_DEFINITION_CHANGED');
        files.set(path, pinned.sha);
      }
      if (sha === cmd.base) pins = release ? RELEASE.previous : pinsForBase(files.get('uv.lock'));
      else if (release) pins = PROTECTED_BLOBS;
      requireEvidence(Object.entries(pins).every(([path, expected]) => files.get(path) === expected),
        'PROTECTED_DEFINITION_CHANGED');
    }
    if (merge) {
      const validator = await read('/contents/' + VALIDATOR_PATH + '?ref=' + sha);
      requireEvidence(validator?.type === 'file' && validator.sha === VALIDATOR_BLOB,
        'VALIDATOR_DEFINITION_CHANGED');
    }
  }
  const runsPath = '/actions/runs?event=pull_request&head_sha=' + cmd.head + '&per_page=100';
  const runs = await read(runsPath);
  const run = checkCIRun(runs, cmd, pr);
  const getJobs = (r, names, steps) => read('/actions/runs/' + r.id + '/attempts/' + r.run_attempt
    + '/jobs?per_page=100').then(result => checkCIJobs(result, r, cmd, names, steps));
  const jobs = await getJobs(run, JOBS, STEPS);
  let validatorRun, checkedJobs, validatorId;
  if (merge) {
    validatorId = await validatorIdentity(read);
    validatorRun = checkCIRun(runs, cmd, pr, validatorId, VALIDATOR_PATH);
    const validatorJobs = await getJobs(validatorRun, VALIDATOR_JOBS, VALIDATOR_STEPS);
    checkedJobs = [{ run, jobs }, { run: validatorRun, jobs: validatorJobs }];
    await mergeChecks.checkAuthenticChecks(read, cmd, checkedJobs);
  }
  // Re-read all mutable evidence. This is still NOT an atomic merge authorization.
  const lastRuns = await read(runsPath);
  const lastRun = checkCIRun(lastRuns, cmd, pr);
  requireEvidence(lastRun.id === run.id && lastRun.run_attempt === run.run_attempt,
    'CI_CHANGED_DURING_VALIDATION');
  if (merge) {
    requireEvidence(await validatorIdentity(read) === validatorId, 'VALIDATOR_IDENTITY_CHANGED');
    const lastValidator = checkCIRun(lastRuns, cmd, pr, validatorId, VALIDATOR_PATH);
    requireEvidence(lastValidator.id === validatorRun.id && lastValidator.run_attempt === validatorRun.run_attempt,
      'VALIDATOR_CHANGED_DURING_VALIDATION');
    await mergeChecks.checkAuthenticChecks(read, cmd, checkedJobs);
    await mergeChecks.checkRules(read);
  }
  const lastPR = await read(prPath);
  checkPR(lastPR, cmd);
  if (merge) {
    mergeChecks.checkBotPR(lastPR);
    requireEvidence(lastPR.body === pr.body, 'PR_CANDIDATE_BODY_CHANGED');
    const lastReceipt = await mergeChecks.readCreationReceipt(read, lastPR, cmd, candidate, event.comment);
    requireEvidence(lastReceipt.id === creationReceipt.id && lastReceipt.body === creationReceipt.body
      && lastReceipt.created_at === creationReceipt.created_at
      && lastReceipt.updated_at === creationReceipt.updated_at, 'CREATION_RECEIPT_CHANGED');
    requireEvidence(await mergeChecks.verifySynthetic(read, lastPR, cmd, candidate.tree)===synthetic,'SYNTHETIC_MERGE_CHANGED');
    reviewProof = await mergeChecks.readIndependentReview(read,lastPR,cmd,candidate,event.comment,checkedJobs,now);
  }
  requireEvidence(lastPR.id === pr.id && lastPR.head.ref === pr.head.ref, 'PR_CHANGED');
  await checkBranch(await read('/branches/main'), cmd.base, 'main');
  await readComment();
  if(merge)mergeChecks.freshMergeReview(reviewProof,event.comment,now());
  return { result: NOT_MERGED, repo: REPO, pr: cmd.pr, head: cmd.head, base: cmd.base,
    method: cmd.method, ciRunId: run.id, ciRunAttempt: run.run_attempt,
    jobs: merge ? [...JOBS, ...VALIDATOR_JOBS] : JOBS, mergeEnabled: false,
    ...(merge ? { validatorRunId: validatorRun.id, validatorRunAttempt: validatorRun.run_attempt,
      candidateBranch: pr.head.ref, commentId: event.comment.id,
      tree: candidate.tree, manifest: candidate.manifest, synthetic, reviewProof, creationReceiptId: creationReceipt.id, validatorWorkflowId: validatorId } : {}) };
}

// Both the standalone and live transports must admit only this immutable
// unpaged comparison, never refs, an alternate page, or an encoded alias.
function isImmutableComparePath(path) {
  return typeof path === 'string'
    && /^\/repos\/jlee-ax\/jupyter-live-mcp\/compare\/[a-f0-9]{40}\.\.\.[a-f0-9]{40}$/.test(path)
    && !/[\r\n]/.test(path);
}
function isCompareApiPath(path) {
  if (typeof path !== 'string') return false;
  const prefix=ROOT+'/compare';
  const matches=value => value.toLowerCase()===prefix || value.toLowerCase().startsWith(prefix+'/');
  if (matches(path.split(/[?#]/,1)[0])) return true;
  try {
    return matches(decodeURIComponent(new URL('https://api.github.com'+path).pathname));
  } catch { return false; }
}
function makeGithubGet(token, request = fetch) {
  requireEvidence(typeof token === 'string' && token.length > 0, 'READ_TOKEN_MISSING');
  return async path => {
    const immutableCompare=isImmutableComparePath(path), compareRoute=isCompareApiPath(path);
    requireEvidence(typeof path === 'string' && path.startsWith(ROOT + '/')
      && (!compareRoute || immutableCompare) && (!path.includes('..') || immutableCompare)
      && !/[\\\r\n#]/.test(path), 'API_PATH_INVALID');
    const response = await request('https://api.github.com' + path, {
      method: 'GET',
      redirect: 'error',
      headers: {
        Authorization: 'Bearer ' + token,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
      },
      signal: AbortSignal.timeout(15000),
    });
    requireEvidence(response.ok, 'API_READ_FAILED');
    if (immutableCompare)
      requireEvidence(response.headers?.get('link')===null,'API_COMPARE_PAGINATED');
    else if (new URL('https://api.github.com'+path).searchParams.get('per_page')==='100')
      requireEvidence(response.headers?.get('link')===null,'API_COMPLETE_LIST_PAGINATED');
    return response.json();
  };
}

async function main() {
  try {
    const event = JSON.parse(fs.readFileSync(process.env.GITHUB_EVENT_PATH, 'utf8'));
    const result = await validate({ env: process.env, event, get: makeGithubGet(process.env.GH_TOKEN) });
    console.log(JSON.stringify(result));
  } catch (error) {
    // Never emit API body, credentials, comment text, or attacker-controlled stack.
    console.error(error instanceof GateError ? error.message : 'VALIDATION_FAILED');
    process.exitCode = 1;
  }
}

module.exports = { validate, parseCommand, makeGithubGet, isImmutableComparePath, isCompareApiPath, GateError, requireEvidence, NOT_MERGED,
  readCandidateProof, pinsForBase, releaseExtra, permitted, isReadmePath,
  checkPR, checkBranch, checkCIRun, checkCIJobs, validatorIdentity,
  constants: { RELEASE, MAX_BLOB, MAX_README, README_PATHS, ROOT, REPO_ID, OWNER_ID, CI_ID, CI_PATH, CI_BLOB, JOBS, STEPS, TTL_MS, VALIDATOR_ID, VALIDATOR_PATH, VALIDATOR_BLOB, VALIDATOR_JOBS, VALIDATOR_STEPS, PROTECTED_BLOBS, VALIDATOR_FILENAME } };
if (require.main === module) main();
