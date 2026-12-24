'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { validateCandidate, verifyCandidateContext, validateCandidateTree, loadCandidateAdditions } = require('./grace-candidate-gate.cjs');
const ROOT = '/repos/jlee-ax/jupyter-live-mcp';
const {PROTECTED_BLOBS}=require('./grace-approval-gate.cjs').constants;
const OWNER = { id: 298689536, login: 'jlee-ax' };
const BASE = 'a'.repeat(40), OLD = 'b'.repeat(40), TREE = 'c'.repeat(40), NONCE = 'd'.repeat(32);
const BRANCH = 'grace/candidate-' + NONCE;
const NOW = 1800000000000, STAMP = new Date(NOW - 1000).toISOString();
const hash = (alg, bytes) => createHash(alg).update(bytes).digest('hex');
const bytes = Buffer.from('test\n');
const NEW_BLOB = hash('sha1', Buffer.concat([Buffer.from('blob ' + bytes.length + '\0'), bytes]));
const PATH = 'tests/test_new.py';
const CHANGES = [[PATH, null, NEW_BLOB, '100644']];
const MANIFEST = hash('sha256', JSON.stringify(CHANGES));
function fixture() {
  const title = Buffer.from('Candidate review').toString('base64url');
  const comment = { id: 20, user: {...OWNER}, author_association: 'OWNER', issue_url: 'https://api.github.com' + ROOT + '/issues/6',
    body: '/grace-maintainer create repo=jlee-ax/jupyter-live-mcp base=' + BASE + ' tree=' + TREE + ' manifest=' + MANIFEST + ' nonce=' + NONCE + ' title=' + title,
    created_at: STAMP, updated_at: STAMP };
  const issue = { id: 7238728226, number: 6, state: 'open' };
  const env = { GITHUB_EVENT_NAME: 'issue_comment', GITHUB_RUN_ATTEMPT: '1', GITHUB_REF: 'refs/heads/main',
    GITHUB_REPOSITORY: 'jlee-ax/jupyter-live-mcp', GITHUB_REPOSITORY_ID: '1412646681', GITHUB_ACTOR_ID: '298689536', GITHUB_ACTOR: 'jlee-ax', GITHUB_SHA: BASE };
  const event = { action: 'created', repository: { id: 1412646681, full_name: 'jlee-ax/jupyter-live-mcp', owner: {...OWNER}, default_branch: 'main' },
    sender: {...OWNER}, issue: {...issue}, comment: structuredClone(comment) };
  const dir = { path: 'tests', type: 'tree', mode: '040000', sha: '1'.repeat(40) };
  const existing = { path: 'tests/test_old.py', type: 'blob', mode: '100644', sha: '2'.repeat(40), size: 10 };
  const added = { path: PATH, type: 'blob', mode: '100644', sha: NEW_BLOB, size: bytes.length };
  const pinnedDirs=['.github','.github/workflows','ci'].map(path=>({path,type:'tree',mode:'040000',sha:'6'.repeat(40)}));
  const pinnedFiles=Object.entries(PROTECTED_BLOBS).map(([path,sha])=>({path,sha,type:'blob',mode:'100644',size:50}));
  const routes = {
    '/issues/6': issue, '/issues/comments/20': comment,
    '/branches/main': { name: 'main', commit: { sha: BASE } },
    ['/git/matching-refs/heads/' + BRANCH]: [],
    ['/pulls?state=all&head=' + encodeURIComponent('jlee-ax:' + BRANCH) + '&per_page=100']: [],
    ['/git/commits/' + BASE]: { sha: BASE, tree: { sha: OLD } },
    ['/git/trees/' + OLD + '?recursive=1']: { sha: OLD, truncated: false, tree: [dir, existing,...pinnedDirs,...pinnedFiles] },
    ['/git/trees/' + TREE + '?recursive=1']: { sha: TREE, truncated: false, tree: [{...dir, sha: '3'.repeat(40)}, {...existing}, ...structuredClone(pinnedDirs),...structuredClone(pinnedFiles),added] },
    ['/git/blobs/' + NEW_BLOB]: { sha: NEW_BLOB, size: bytes.length, encoding: 'base64', content: bytes.toString('base64') },
  };
  const reads = [];
  const get = async path => {
    assert.ok(path.startsWith(ROOT)); path = path.slice(ROOT.length);
    assert.ok(Object.hasOwn(routes, path), 'unexpected GET path');
    reads.push(path);
    const value = routes[path];
    return structuredClone(typeof value === 'function' ? value() : value);
  };
  return { env, event, routes, reads, get, now: () => NOW };
}
const oldTree = f => f.routes['/git/trees/' + OLD + '?recursive=1'];
const newTree = f => f.routes['/git/trees/' + TREE + '?recursive=1'];
const blob = f => f.routes['/git/blobs/' + NEW_BLOB];
// Fixture exports env,event,get,now, mutable mock routes, and recorded reads.
module.exports = { fixture };
test('returns exact candidate receipt without writes', async () => {
  const f = fixture();
  assert.deepEqual(await validateCandidate(f), { base: BASE, tree: TREE, manifest: MANIFEST, nonce: NONCE,
    title: 'Candidate review', branch: BRANCH, changes: CHANGES });
  assert.equal(f.reads.filter(p => p === '/issues/comments/20').length, 2);
  assert.equal(f.reads.filter(p => p.startsWith('/git/matching-refs/')).length, 2);
});
test('context-only proof has no candidate or replay reads', async () => {
  const f = fixture();
  assert.equal((await verifyCandidateContext(f)).base, BASE);
  assert.deepEqual(f.reads, ['/issues/6', '/branches/main', '/issues/comments/20']);
});
for (const [name, mutate, code] of [
  ['owner', f => f.event.sender.id++, 'EVENT_INVALID'],
  ['fork', f => f.event.repository.id++, 'EVENT_INVALID'],
  ['rerun', f => f.env.GITHUB_RUN_ATTEMPT = '2', 'EVENT_INVALID'],
  ['wrong issue', f => f.event.issue.number++, 'CONTROL_ISSUE_INVALID'],
  ['closed current issue', f => f.routes['/issues/6'].state = 'closed', 'CONTROL_ISSUE_INVALID'],
  ['edited comment', f => f.routes['/issues/comments/20'].updated_at = new Date(NOW).toISOString(), 'COMMENT_INVALID_OR_CHANGED'],
  ['stale comment', f => f.now = () => NOW + 16 * 60 * 1000, 'COMMENT_EXPIRED_OR_INVALID_TIME'],
  ['current main', f => f.routes['/branches/main'].commit.sha = OLD, 'MAIN_CHANGED'],
  ['prefix ref collision', f => f.routes['/git/matching-refs/heads/' + BRANCH] = [{ref:'refs/heads/' + BRANCH + '-old'}], 'BRANCH_ALREADY_EXISTS_OR_COLLIDES'],
  ['prior PR', f => f.routes['/pulls?state=all&head=' + encodeURIComponent('jlee-ax:' + BRANCH) + '&per_page=100'] = [{number: 12}], 'BRANCH_PR_HISTORY_EXISTS'],
  ['truncated tree', f => newTree(f).truncated = true, 'TREE_INCOMPLETE'],
  ['incorrect tree SHA', f => newTree(f).sha = OLD, 'TREE_INCOMPLETE'],
  ['duplicate path', f => newTree(f).tree.push({...newTree(f).tree.at(-1)}), 'TREE_ENTRY_INVALID'],
  ['symlink mode', f => newTree(f).tree.at(-1).mode = '120000', 'TREE_MODE_INVALID'],
  ['dotted changed basename', f => newTree(f).tree.at(-1).path = 'tests/test.new.py', 'CHANGE_NOT_ALLOWED'],
  ['forbidden test harness configuration', f => newTree(f).tree.at(-1).path = 'tests/conftest.py', 'CHANGE_NOT_ALLOWED'],
  ['pinned base workflow changed', f=>oldTree(f).tree.find(e=>e.path==='.github/workflows/ci.yml').sha='9'.repeat(40),'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['pinned dependency lock changed', f=>newTree(f).tree.find(e=>e.path==='uv.lock').sha='9'.repeat(40),'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['path outside scope', f => newTree(f).tree.at(-1).path = 'config.py', 'CHANGE_NOT_ALLOWED'],
  ['removed file', f => newTree(f).tree.splice(1, 1), 'DELETE_NOT_ALLOWED'],
  ['oversize blob', f => newTree(f).tree.at(-1).size = 256*1024+1, 'CHANGE_NOT_ALLOWED'],
  ['manifest mismatch', f => newTree(f).tree.at(-1).sha = '9'.repeat(40), 'MANIFEST_MISMATCH'],
  ['blob content mismatch', f => blob(f).content = Buffer.from('abcde').toString('base64'), 'BLOB_CONTENT_MISMATCH'],
  ['malformed base tree', f => oldTree(f).tree = null, 'TREE_INCOMPLETE'],
]) test('reject: ' + name, async () => {
  const f = fixture(); mutate(f); await assert.rejects(validateCandidate(f), { message: code });
});
test('rejects branch created during reads', async () => {
  const f = fixture(); let n = 0;
  f.routes['/git/matching-refs/heads/' + BRANCH] = () => ++n === 1 ? [] : [{ref:'refs/heads/' + BRANCH}];
  await assert.rejects(validateCandidate(f), {message: 'BRANCH_ALREADY_EXISTS_OR_COLLIDES'});
});
test('rejects main change during reads', async () => {
  const f = fixture(); let n = 0;
  f.routes['/branches/main'] = () => ({name:'main', commit:{sha:++n === 1 ? BASE : OLD}});
  await assert.rejects(validateCandidate(f), {message: 'MAIN_CHANGED'});
});

test('immutable candidate tree proof is available without create command or replay state', async () => {
  const f = fixture();
  assert.deepEqual(await validateCandidateTree({ get: f.get, base: BASE, tree: TREE, manifest: MANIFEST }), CHANGES);
  assert.equal(f.reads.length, 4);
});

for (const title of ['Review @example', 'Fix #123', 'Review <markup>', 'Review https://example.invalid']) {
  test('rejects title with contact or reference syntax: ' + title, async () => {
    const f = fixture();
    const body = f.event.comment.body.replace(/ title=[A-Za-z0-9_-]+$/, ' title=' + Buffer.from(title).toString('base64url'));
    f.event.comment.body = body;
    f.routes['/issues/comments/20'].body = body;
    await assert.rejects(validateCandidate(f), { message: 'TITLE_INVALID' });
  });
}

test('immutable additions return exact bytes as canonical standard base64', async () => {
  const f = fixture();
  const canonical = bytes.toString('base64');
  blob(f).content = canonical.slice(0,4) + '\n' + canonical.slice(4) + '\n';
  assert.deepEqual(await loadCandidateAdditions({ get: f.get, base: BASE, tree: TREE, manifest: MANIFEST }),
    [{ path: PATH, contents: canonical }]);
  assert.equal(f.reads.length, 4);
});
for (const [name, mutate, manifest, code] of [
  ['noncanonical blob', f => blob(f).content += '=', MANIFEST, 'BLOB_CONTENT_MISMATCH'],
  ['changed blob', f => blob(f).content = Buffer.from('abcde').toString('base64'), MANIFEST, 'BLOB_CONTENT_MISMATCH'],
  ['changed manifest', () => {}, 'f'.repeat(64), 'MANIFEST_MISMATCH'],
  ['out-of-scope path', f => newTree(f).tree.at(-1).path = 'config.py', MANIFEST, 'CHANGE_NOT_ALLOWED'],
]) test('additions fail closed: ' + name, async () => {
  const f = fixture();
  mutate(f);
  await assert.rejects(loadCandidateAdditions({ get:f.get, base:BASE, tree:TREE, manifest }), { message:code });
});
