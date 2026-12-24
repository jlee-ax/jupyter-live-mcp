'use strict';
const { createHash } = require('node:crypto');
const { TextDecoder } = require('node:util');
const REPO = 'jlee-ax/jupyter-live-mcp';
const ROOT = '/repos/' + REPO;
const OWNER = 298689536, REPO_ID = 1412646681, ISSUE_ID = 7238728226, ISSUE = 6;
const TTL = 15 * 60 * 1000, MAX_BLOB = 256 * 1024, MAX_TOTAL = 512 * 1024;
const sha = s => typeof s === 'string' && s.length === 40 && /^[a-f0-9]{40}$/.test(s);
const digest = (algorithm, bytes) => createHash(algorithm).update(bytes).digest('hex');
const check = (condition, code) => { if (!condition) throw new Error(code); };
function parse(body) {
  const m = typeof body === 'string' && body.length <= 1000 && body.match(/^\/grace-maintainer create repo=jlee-ax\/jupyter-live-mcp base=([a-f0-9]{40}) tree=([a-f0-9]{40}) manifest=([a-f0-9]{64}) nonce=([a-f0-9]{32}) title=([A-Za-z0-9_-]{1,534})$/);
  check(m && m[0] === body, 'COMMAND_INVALID');
  const [, base, tree, manifest, nonce, encoded] = m;
  const bytes = Buffer.from(encoded, 'base64url');
  check(bytes.toString('base64url') === encoded, 'TITLE_NONCANONICAL');
  let title;
  try { title = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
  catch { throw new Error('TITLE_INVALID'); }
  check([...title].length > 0 && [...title].length <= 100 && title === title.trim()
    && !/[^\p{L}\p{M}\p{N}\p{P}\p{S} ]/u.test(title)
    && !/[@#<>]|:\/\//.test(title), 'TITLE_INVALID');
  return { base, tree, manifest, nonce, title, branch: 'grace/candidate-' + nonce };
}
const owner = user => user?.id === OWNER && user.login === 'jlee-ax';
function issueOK(issue) {
  check(issue?.id === ISSUE_ID && issue.number === ISSUE && issue.state === 'open'
    && !Object.hasOwn(issue, 'pull_request'), 'CONTROL_ISSUE_INVALID');
}
function commentOK(comment, original, now) {
  check(Number.isSafeInteger(comment?.id) && comment.id > 0 && comment.id === original.id
    && owner(comment.user) && comment.author_association === 'OWNER'
    && comment.issue_url === 'https://api.github.com' + ROOT + '/issues/' + ISSUE
    && comment.body === original.body && comment.created_at === original.created_at
    && comment.updated_at === original.updated_at && comment.created_at === comment.updated_at,
  'COMMENT_INVALID_OR_CHANGED');
  const created = Date.parse(comment.created_at);
  check(Number.isFinite(now) && Number.isFinite(created) && created <= now && now - created <= TTL, 'COMMENT_EXPIRED_OR_INVALID_TIME');
}
function eventOK(env, event, now) {
  check(env.GITHUB_EVENT_NAME === 'issue_comment' && event?.action === 'created'
    && env.GITHUB_RUN_ATTEMPT === '1' && env.GITHUB_REF === 'refs/heads/main'
    && env.GITHUB_REPOSITORY === REPO && env.GITHUB_REPOSITORY_ID === String(REPO_ID)
    && event.repository?.id === REPO_ID && event.repository.full_name === REPO
    && owner(event.repository.owner) && event.repository.default_branch === 'main'
    && env.GITHUB_ACTOR_ID === String(OWNER) && env.GITHUB_ACTOR === 'jlee-ax'
    && owner(event.sender), 'EVENT_INVALID');
  issueOK(event.issue);
  const command = parse(event.comment?.body);
  check(env.GITHUB_SHA === command.base, 'BASE_MISMATCH');
  commentOK(event.comment, event.comment, now);
  return command;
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
function permitted(path) {
  return typeof path === 'string' && !/[\r\n]/.test(path)
    && /^(?:src\/jupyter_live_mcp\/(?:[A-Za-z0-9_-]+\/)*[A-Za-z0-9_-]+\.py|tests\/(?:[A-Za-z0-9_-]+\/)*test_[A-Za-z0-9_-]+\.py)$/.test(path);
}
function changesFor(oldFiles, newFiles) {
  const changes = [];
  for (const path of oldFiles.keys()) check(newFiles.has(path), 'DELETE_NOT_ALLOWED');
  for (const [path, entry] of newFiles) {
    const previous = oldFiles.get(path);
    if (previous?.sha === entry.sha) { check(previous.size === entry.size, 'TREE_BLOB_SIZE_MISMATCH'); continue; }
    check(permitted(path) && entry.size <= MAX_BLOB, 'CHANGE_NOT_ALLOWED');
    changes.push([path, previous?.sha ?? null, entry.sha, '100644']);
  }
  check(changes.length > 0 && changes.length <= 10, 'CHANGE_COUNT_INVALID');
  check(changes.reduce((total, change) => total + newFiles.get(change[0]).size, 0) <= MAX_TOTAL, 'TOTAL_SIZE_EXCEEDED');
  return changes.sort((a,b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
}
function blobOK(blob, entry) {
  check(blob?.sha === entry.sha && blob.size === entry.size && blob.encoding === 'base64'
    && typeof blob.content === 'string' && blob.content.length <= MAX_BLOB * 2
    && /^[A-Za-z0-9+/=\r\n]*$/.test(blob.content), 'BLOB_INVALID');
  const content = blob.content.replace(/[\r\n]/g, '');
  const bytes = Buffer.from(content, 'base64');
  check(bytes.length === entry.size && bytes.toString('base64') === content
    && digest('sha1', Buffer.concat([Buffer.from('blob ' + bytes.length + '\0'), bytes])) === entry.sha, 'BLOB_CONTENT_MISMATCH');
  return content;
}
async function verifyCandidateContext({ env, event, get, now = Date.now }) {
  const cmd = eventOK(env, event, now());
  const read = path => get(ROOT + path);
  await read('/issues/' + ISSUE).then(issueOK);
  const branch = await read('/branches/main');
  check(branch?.name === 'main' && branch.commit?.sha === cmd.base, 'MAIN_CHANGED');
  commentOK(await read('/issues/comments/' + event.comment.id), event.comment, now());
  return cmd;
}
async function readCandidateTree({ get, base, tree, manifest }) {
  check(sha(base) && sha(tree) && typeof manifest === 'string' && manifest.length === 64
    && /^[a-f0-9]{64}$/.test(manifest), 'TREE_COMMAND_INVALID');
  const read = path => get(ROOT + path);
  const cmd = { base, tree, manifest };
  const commit = await read('/git/commits/' + cmd.base);
  check(commit?.sha === cmd.base && sha(commit.tree?.sha) && commit.tree.sha !== cmd.tree, 'BASE_TREE_INVALID');
  const oldFiles = treeEntries(await read('/git/trees/' + commit.tree.sha + '?recursive=1'), commit.tree.sha);
  const newFiles = treeEntries(await read('/git/trees/' + cmd.tree + '?recursive=1'), cmd.tree);
  const {PROTECTED_BLOBS}=require('./grace-approval-gate.cjs').constants;
  for (const [path, expected] of Object.entries(PROTECTED_BLOBS)) {
    check(oldFiles.get(path)?.sha===expected && newFiles.get(path)?.sha===expected,
      'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED');
  }
  const changes = changesFor(oldFiles, newFiles);
  check(digest('sha256', Buffer.from(JSON.stringify(changes), 'utf8')) === cmd.manifest, 'MANIFEST_MISMATCH');
  const additions = [];
  for (const [path, , newSha] of changes) {
    const contents = blobOK(await read('/git/blobs/' + newSha), newFiles.get(path));
    additions.push({ path, contents });
  }
  return { changes, additions };
}
async function validateCandidateTree(args) {
  return (await readCandidateTree(args)).changes;
}
async function loadCandidateAdditions(args) {
  return (await readCandidateTree(args)).additions;
}
async function validateCandidate({ env, event, get, now = Date.now }) {
  const context = { env, event, get, now };
  const cmd = await verifyCandidateContext(context);
  const read = path => get(ROOT + path);
  const readReplay = async () => {
    const refs = await read('/git/matching-refs/heads/' + cmd.branch);
    check(Array.isArray(refs) && refs.length === 0, 'BRANCH_ALREADY_EXISTS_OR_COLLIDES');
    const pulls = await read('/pulls?state=all&head=' + encodeURIComponent('jlee-ax:' + cmd.branch) + '&per_page=100');
    check(Array.isArray(pulls) && pulls.length === 0, 'BRANCH_PR_HISTORY_EXISTS');
  };
  await readReplay();
  const changes = await validateCandidateTree({ get, base: cmd.base, tree: cmd.tree, manifest: cmd.manifest });
  await readReplay();
  await verifyCandidateContext(context);
  return { ...cmd, changes };
}
module.exports = { validateCandidate, verifyCandidateContext, validateCandidateTree, loadCandidateAdditions, permitted };
