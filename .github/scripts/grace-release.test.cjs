'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { readCandidateProof, validate, NOT_MERGED, constants: C } = require('./grace-approval-gate.cjs');
const { liveFixture } = require('./grace-approval-gate.test.cjs');
const { checkSafeFiles } = require('./grace-merge-gate.cjs');

// Auditable reviewed transition. Tuples are path, prior blob, new blob and new byte length.
// These test data are never loaded by the trusted workflow scripts.
const delta = [
  ["CHANGELOG.ko.md", "f25422c800206f2462a22ae0a648968f545d3a51", "71c6d92b07a2e52e204c8ce239b360c1ded6cf5f", 4333],
  ["CHANGELOG.md", "bfe835b096a1f80168a5d4687c5f54939b249214", "b32793afeeca1c35b1f799d3d2ac72778d17b922", 3868],
  ["README.ko.md", "0b9c6a7b45d1fa7408e663cda0370796f1d6cc1e", "3b47f179b8795b733a411781bc5010916687709e", 50785],
  ["README.md", "6e52ba2fb827fe4e7974b7e09d84d26c4be188e0", "fea5beecc3cb99a12e1ec92ea093ddf068af03c0", 42943],
  ["VERIFICATION.ko.md", "a3eb9c4ae941d7bf313a3b33628472798bc09b08", "1c02bf6d1c94125b3631bf4c4ff0ce876f25bdba", 11420],
  ["VERIFICATION.md", "eb9eea8f66c3d50091804bc378e42e9af3b50bb7", "7f40b7a7add27b88d8f0601a1d97e0eb1aa0c814", 11000],
  ["pyproject.toml", "c29f8856baba7aadcea1cfebebccfbfe511e7cff", "f4214b41cb09946c01db8e1a41b24a74a91b333b", 1436],
  ["src/jupyter_live_mcp/_cell_completion.py", null, "2103df55ed220932208ed9d4a752c4bc76a3673f", 11440],
  ["src/jupyter_live_mcp/backend.py", "9439e759fcb99d3c68ed04bdf5e2ff6077e2179a", "1aed4e4ac10a39acc13ffdde5ed97c2ce559b457", 24041],
  ["src/jupyter_live_mcp/collaboration.py", "b81080001a5da3d77a2a996576f0f861bbf899fe", "7d5c99d15395344d90e87125f13ec0932fea5fd9", 13698],
  ["src/jupyter_live_mcp/controller.py", "45f848e263c3844b4b91d70d51071790d70d7897", "d2e1f160abe512d5204d895cecc665e2cb22aec1", 77606],
  ["src/jupyter_live_mcp/document_profile.py", "660b7e6d0df26188eb0866493f009d5683167bb4", "9bbf4b4115b55363674cbd3f6ff4e7e45d0aa1bd", 16822],
  ["src/jupyter_live_mcp/document_recovery.py", "26392fb4520fb737f02e595ce819a4615b21079e", "bd85b5b9b1982b92d19ec2b7e9175790637e69bc", 47555],
  ["src/jupyter_live_mcp/document_server_runtime.py", "28ec1ef9636f685597969924211994bace003f61", "2f3fd8c06d24296146c80957ce0bf66cd80841ff", 49100],
  ["src/jupyter_live_mcp/environments.py", "5bb6753a39e33c73d5a33f1e1fa8816b997f975b", "9369743d855dd8b2355794bf44bc8ff0f0461522", 9734],
  ["src/jupyter_live_mcp/http_client.py", "2fda4ca19c4ad02e8d5da446849a9191475b5ef8", "019ec034e3d0513dcf8d720ce580d1c4cb75f8dd", 1178],
  ["src/jupyter_live_mcp/kernel_identity.py", "5267c3adb09eb461076d704c6062b329a475874e", "11581f2a0eee839d50c4f4183ccb0db63afc05aa", 23071],
  ["src/jupyter_live_mcp/runtime.py", "e882e4429d07311a3015a32c4cb5de11bbf72c50", "397d7a5cd124aef7993d5bb9a459fc3f8ac0bc91", 29065],
  ["src/jupyter_live_mcp/runtime_models.py", "2aad6f337b2dc52db3035714c03cfc8d949d92c2", "71fd9ef435c32e8813c88be6d761eab91b5b3375", 1661],
  ["src/jupyter_live_mcp/saved_sessions.py", "d922e7391c3c34c1d0f7bdc83881588bfc33545e", "11146b1a673f3294138aa3dba3e624aee607e809", 7284],
  ["src/jupyter_live_mcp/schema_checks.py", null, "2714700648b4a21f141ba28b5a3ba1eb43577b42", 4417],
  ["src/jupyter_live_mcp/server.py", "11592a594eb7ed335f1ebcbb69b93f03fa83b929", "cab737c079d3907a3b28b33c23cea78413c79ce6", 19926],
  ["src/jupyter_live_mcp/tracked_execution.py", "e4d3a94ed5313c90baef4331d3f18763540323b3", "5e9b3c35166c9fd1228b1b53401cf0927136a20b", 18010],
  ["tests/test_backend.py", "d071b863005c8fcc53681c6f707255b4533127a7", "e510cf2e6924a4d0a924a54557c22fb10c0fb546", 11398],
  ["tests/test_cli.py", "2c7e9d52d0b7a0b572918a0835054c27dc8123ba", "ac7ba58fa965bc2245fa57d63e519451b7a53ed1", 15070],
  ["tests/test_combined_cell.py", null, "52f531c6eca8c9c0b08f8bc8adabbfdd3f39bfd9", 18428],
  ["tests/test_continuity_integration.py", "daca1be3be651d1c95faa6fb14a3b8cb5a1ab5fc", "2c45a5dc35f1f627c4f901397a78b383c753df77", 52579],
  ["tests/test_document_binding.py", "99fc6d81986d40396f27c4b4a5a7ff59a2073c85", "1298f640575d0008c1e9d88eee82815ce3dc90bc", 58261],
  ["tests/test_document_profile_runtime.py", "6751c2bc7d5b9b0f6dec7a5dccb09e800f1d147f", "d499f9b2f177241b327c82a1b9f2bdae04e8f0bf", 32698],
  ["tests/test_environments.py", "941acac47b68955f57a3e429fe25a0cc7fbcac75", "765fde659f05cac9f717a6f157de5e975bb9fce1", 10159],
  ["tests/test_execution_receipts.py", "e12be95185c147267e0fcd808b8af2c418692290", "bd826f361dc84bf478f055a63f4d90ac0ef3d706", 68371],
  ["tests/test_kernel_identity.py", "292bc76f3e194b15d748b2473e36127606dd1c1b", "ff4d00947f010f484733477044e0b6a9405d001b", 20841],
  ["tests/test_schema_checks.py", null, "76829117eb80690e71d8e882d0eb30d2fe9ce8ef", 5599],
  ["tests/test_session_registry.py", "d8b5bdd35ea528bca590a26b2fcc6def96854139", "dfc7f8932920bdfc42d01d8774eccb043f6855c3", 16667],
  ["tests/test_tool_journal.py", "3d4b39eabf5778bffe2cd22ef50c39f2acb70f0f", "8c2dabd59dbbdb6a0279f95a39450038de0a1c8f", 26283],
  ["uv.lock", "a948450ec67747fe5f1b418670953f5a5b168562", "ada5026bff52f54135a887e0920959fdfc5b961e", 221967],
];

function releaseFixture() {
  const f = liveFixture();
  f.baseCommit.parents = [{sha: C.RELEASE.beforeSetup}];
  f.files = delta.map(([filename, prior, sha]) => ({filename, sha, status: prior ? 'modified' : 'added'}));
  f.pr.changed_files = f.files.length;
  f.event.comment.body = f.comment.body = f.comment.body.replace(' merge ', ' validate ');
  for (const [path, sha] of Object.entries(C.RELEASE.previous)) f.protectedBase[path].sha = sha;
  for (const [target, pins, before] of [
    [f.oldTree, C.RELEASE.previous, true], [f.newTree, C.PROTECTED_BLOBS, false],
  ]) {
    const files = new Map(), dirs = new Set();
    for (const [path, sha] of Object.entries(pins)) files.set(path, [sha, 1]);
    for (const [path, prior, sha, size] of delta) {
      if (before && !prior) continue;
      files.set(path, before ? [prior, 1] : [sha, size]);
    }
    target.tree = [];
    for (const [path, [sha, size]] of files) {
      for (let i = path.indexOf('/'); i >= 0; i = path.indexOf('/', i + 1)) dirs.add(path.slice(0, i));
      target.tree.push({path, sha, size, type: 'blob', mode: '100644'});
    }
    for (const path of dirs) target.tree.push({path, sha: '6'.repeat(40), mode: '040000', type: 'tree'});
  }
  return f;
}

const read = (f, manifest = C.RELEASE.manifest) => readCandidateProof({
  get: f.get, base: f.pr.base.sha, tree: f.commit.tree.sha, manifest,
});
const standalone = f => validate({env: f.env, event: f.event, get: f.get, now: () => f.clock});
const entry = (t, path) => t.tree.find(e => e.path === path);

test('release: exact immutable transition passes metadata, standalone validation and merge path checks', async () => {
  const f = releaseFixture();
  assert.deepEqual((await read(f)).changes, delta.map(([path, prior, sha]) => [path, prior, sha, '100644']));
  assert.equal((await standalone(f)).result, NOT_MERGED);
  checkSafeFiles(f.files, C.RELEASE.manifest);
  assert.throws(() => checkSafeFiles(f.files, 'e'.repeat(64)), /CANDIDATE_PATH_OUTSIDE_SCOPE/);
});
for (const [label, mutate, error] of [
  ['wrong setup parent', f => f.baseCommit.parents[0].sha = '7'.repeat(40), 'RELEASE_BASE_INVALID'],
  ['multiple setup parents', f => f.baseCommit.parents.push({sha: '7'.repeat(40)}), 'RELEASE_BASE_INVALID'],
  ['wrong prior package', f => entry(f.oldTree, 'pyproject.toml').sha = C.PROTECTED_BLOBS['pyproject.toml'], 'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['wrong target lock', f => entry(f.newTree, 'uv.lock').sha = '7'.repeat(40), 'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['workflow replaced', f => entry(f.newTree, C.CI_PATH).sha = '7'.repeat(40), 'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['same-size substitute', f => entry(f.newTree, 'CHANGELOG.md').sha = '7'.repeat(40), 'MANIFEST_MISMATCH'],
  ['changed prior blob', f => entry(f.oldTree, 'CHANGELOG.md').sha = '7'.repeat(40), 'MANIFEST_MISMATCH'],
  ['incorrect size', f => entry(f.newTree, 'CHANGELOG.md').size++, 'TOTAL_SIZE_EXCEEDED'],
  ['mode change', f => entry(f.newTree, 'CHANGELOG.md').mode = '100755', 'TREE_MODE_INVALID'],
  ['candidate truncated', f => f.newTree.truncated = true, 'TREE_INCOMPLETE'],
  ['deleted file', f => f.newTree.tree.splice(f.newTree.tree.indexOf(entry(f.newTree, 'CHANGELOG.md')), 1), 'DELETE_NOT_ALLOWED'],
  ['extra file', f => f.newTree.tree.push({...entry(f.newTree, 'CHANGELOG.md'), path: 'tests/test_extra.py'}), 'CHANGE_COUNT_INVALID'],
]) test('release: rejects ' + label, async () => {
  const f = releaseFixture();
  mutate(f);
  await assert.rejects(read(f), {message: error});
});
test('release: unapproved manifest cannot opt in by count or paths', async () => {
  await assert.rejects(read(releaseFixture(), 'e'.repeat(64)), /PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED/);
});
test('release: comparison must match every immutable path, status and blob', async () => {
  const f = releaseFixture();
  f.files[0].sha = '7'.repeat(40);
  await assert.rejects(standalone(f), /RELEASE_COMPARISON_MISMATCH/);
});
test('release: prior pair may remain unchanged in routine work after an intervening merge', async () => {
  const f = liveFixture();
  f.baseCommit.parents = [{sha: '8'.repeat(40)}];
  for (const path of ['uv.lock', 'pyproject.toml']) {
    for (const t of [f.oldTree, f.newTree]) entry(t, path).sha = C.RELEASE.previous[path];
  }
  assert.deepEqual((await read(f, f.manifest)).changes, f.changes);
  f.event.comment.body = f.comment.body = f.comment.body.replace(' merge ', ' validate ');
  for (const [path, sha] of Object.entries(C.RELEASE.previous)) {
    f.protectedBase[path].sha = sha;
    f.protectedHead[path].sha = sha;
  }
  assert.equal((await standalone(f)).result, NOT_MERGED);
  entry(f.newTree, 'pyproject.toml').sha = C.PROTECTED_BLOBS['pyproject.toml'];
  await assert.rejects(read(f, f.manifest), /PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED/);
});
test('release: post-release routine proof refuses a rollback to the prior pair', async () => {
  const f = liveFixture();
  for (const path of ['uv.lock', 'pyproject.toml']) entry(f.newTree, path).sha = C.RELEASE.previous[path];
  await assert.rejects(read(f, f.manifest), /PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED/);
});
test('release: GraphQL count and byte size alone cannot authorize unreviewed bytes', async () => {
  const {makeRequest, constants: L} = require('./grace-live-runner.cjs');
  const nonce = '1'.repeat(32);
  const additions = delta.map(([path, , , size], i) => ({
    path: path.startsWith('README') ? 'tests/test_placeholder_' + i + '.py' : path,
    contents: Buffer.alloc(size, 65).toString('base64'),
  }));
  const body = {query: L.CREATE_COMMIT, variables: {input: {
    branch: {repositoryNameWithOwner: L.REPO, branchName: 'grace/candidate-' + nonce},
    expectedHeadOid: '5'.repeat(40), clientMutationId: nonce, fileChanges: {additions},
    message: {headline: 'Candidate review', body: 'Co-authored-by: jlee-ax <298689536+jlee-ax@users.noreply.github.com>'},
  }}};
  let writes = 0;
  const request = makeRequest(async () => { writes++; });
  await assert.rejects(request('mock-token', 'POST', L.GRAPHQL, body), /LIVE_GRAPHQL_RELEASE_PAYLOAD_INVALID/);
  assert.equal(writes, 0);
});
module.exports = { releaseFixture };
