'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { validate, parseCommand, makeGithubGet, constants: C, NOT_MERGED } =
  require('./grace-approval-gate.cjs');

const H = 'a'.repeat(40), B = 'b'.repeat(40), X = 'c'.repeat(40);
const NOW = Date.parse('2026-12-24T00:10:00Z');
const BODY = '/grace-maintainer validate repo=jlee-ax/jupyter-live-mcp pr=7 head='
  + H + ' base=' + B + ' method=squash';
const stamp = '2026-12-24T00:00:00Z';
function fixture() {
  const owner = { id: C.OWNER_ID, login: 'jlee-ax' };
  const env = { GITHUB_EVENT_NAME: 'issue_comment', GITHUB_RUN_ATTEMPT: '1',
    GITHUB_REPOSITORY: 'jlee-ax/jupyter-live-mcp', GITHUB_REPOSITORY_ID: String(C.REPO_ID),
    GITHUB_REF: 'refs/heads/main', GITHUB_ACTOR_ID: String(C.OWNER_ID),
    GITHUB_ACTOR: 'jlee-ax', GITHUB_SHA: B };
  const repo = { id: C.REPO_ID, full_name: env.GITHUB_REPOSITORY, owner, default_branch: 'main' };
  const comment = { id: 42, created_at: stamp, updated_at: stamp, body: BODY,
    user: owner, author_association: 'OWNER',
    issue_url: 'https://api.github.com' + C.ROOT + '/issues/7' };
  const event = { action: 'created', sender: { ...owner }, repository: repo, comment,
    issue: { number: 7, state: 'open', pull_request: { url: 'ignored' } } };
  const head = { ref: 'fix/actual-bug', sha: H, repo: { id: C.REPO_ID } };
  const base = { ref: 'main', sha: B, repo: { id: C.REPO_ID } };
  const pr = { id: 77, number: 7, state: 'open', draft: false, merged: false,
    head, base, changed_files: 2 };
  const run = { id: 100, workflow_id: C.CI_ID, run_number: 10, run_attempt: 1,
    repository: { id: C.REPO_ID }, head_repository: { id: C.REPO_ID }, path: C.CI_PATH,
    head_sha: H, event: 'pull_request', status: 'completed', conclusion: 'success',
    pull_requests: [{ number: 7, id: 77, head, base }] };
  const jobs = C.JOBS.map(name => ({ name, head_sha: H, run_id: run.id, run_attempt: 1,
    status: 'completed', conclusion: 'success',
    steps: C.STEPS[name].map(name => ({ name, status: 'completed', conclusion: 'success' })) }));
  const f = {
    env, event, pr: structuredClone(pr), comment: structuredClone(comment),
    branch: { name: 'main', commit: { sha: B } },
    commit: { sha: H, parents: [{ sha: B }] },
    files: [{ filename: 'src/jupyter_live_mcp/actual.py', status: 'modified' },
      { filename: 'tests/test_actual.py', status: 'added' }],
    comparison: { base_commit: { sha: B }, merge_base_commit: { sha: B },
      status: 'ahead', ahead_by: 1, behind_by: 0, total_commits: 1, commits: [{ sha: H }] },
    ciBase: { type: 'file', sha: C.CI_BLOB },
    ciHead: { type: 'file', sha: C.CI_BLOB },
    protectedBase: Object.fromEntries(Object.entries(C.PROTECTED_BLOBS).map(([p,sha])=>[p,{type:'file',sha}])),
    protectedHead: Object.fromEntries(Object.entries(C.PROTECTED_BLOBS).map(([p,sha])=>[p,{type:'file',sha}])),
    runs: { total_count: 1, workflow_runs: [structuredClone(run)] },
    jobs: { total_count: jobs.length, jobs }, calls: [], clock: NOW,
  };
  f.get = async path => {
    f.calls.push(path);
    const p = path.slice(C.ROOT.length);
    assert.ok(path.startsWith(C.ROOT + '/'));
    switch (p) {
      case '/issues/comments/42': return structuredClone(f.comment);
      case '/pulls/7': return structuredClone(f.pr);
      case '/branches/main': return structuredClone(f.branch);
      case '/git/commits/' + H: return structuredClone(f.commit);
      case '/compare/' + B + '...' + H:
        return structuredClone({ ...f.comparison, files: f.files });
      case '/contents/' + C.CI_PATH + '?ref=' + B: return structuredClone(f.ciBase);
      case '/contents/' + C.CI_PATH + '?ref=' + H: return structuredClone(f.ciHead);
      case '/actions/runs?event=pull_request&head_sha=' + H + '&per_page=100':
        return structuredClone(f.runs);
      case '/actions/runs/100/attempts/1/jobs?per_page=100': return structuredClone(f.jobs);
      default: {
        const m=p.match(/^\/contents\/(.+)\?ref=([a-f0-9]{40})$/);
        if(m && Object.hasOwn(C.PROTECTED_BLOBS,m[1]) && (m[2]===H || m[2]===B))
          return structuredClone((m[2]===H?f.protectedHead:f.protectedBase)[m[1]]);
        throw Error('unexpected API read');
      }
    }
  };
  return f;
}
const run = f => validate({ env: f.env, event: f.event, get: f.get, now: () => f.clock });

test('accepts only exact syntax and returns validation receipt, never merger', async () => {
  assert.deepEqual(parseCommand(BODY), { pr: 7, head: H, base: B, method: 'squash' });
  const f = fixture(), result = await run(f);
  assert.equal(result.result, NOT_MERGED);
  assert.equal(result.mergeEnabled, false);
  assert.deepEqual(result.jobs, C.JOBS);
  assert.equal(f.calls.filter(p => p.endsWith('/issues/comments/42')).length, 2);
  assert.equal(f.calls.filter(p => p.endsWith('/branches/main')).length, 2);
  assert.equal(f.calls.filter(p => p.endsWith('/pulls/7')).length, 2);
  assert.equal(f.calls.length, 13+2*(Object.keys(C.PROTECTED_BLOBS).length-1));
  assert.ok(f.calls.includes(C.ROOT + '/compare/' + B + '...' + H));
  assert.ok(f.calls.every(path => !path.includes('/pulls/7/files')));
});

test('standalone trusted read-only loader still handles exact README paths',async()=>{
  const fs=require('node:fs'), os=require('node:os'), path=require('node:path');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'grace-standalone-'));
  try {
    const file=path.join(dir,'standalone.cjs');
    fs.copyFileSync(path.join(__dirname,'grace-approval-gate.cjs'),file);
    const standalone=require(file);
    const f=fixture(); f.files=[{filename:'README.md',status:'modified'},{filename:'README.ko.md',status:'modified'}];
    assert.equal((await standalone.validate({env:f.env,event:f.event,get:f.get,now:()=>f.clock})).result,NOT_MERGED);
    const invalid=fixture();invalid.files[0].filename='docs/README.md';
    await assert.rejects(standalone.validate({env:invalid.env,event:invalid.event,get:invalid.get,now:()=>invalid.clock}),{message:'PROTECTED_PATH_CHANGED'});
    delete require.cache[file];
  } finally { fs.rmSync(dir,{recursive:true,force:true}); }
});

test('read-only validator permits the two exact existing root README modifications',async()=>{
  const f=fixture(); f.files=[{filename:'README.md',status:'modified'},{filename:'README.ko.md',status:'modified'}];
  assert.equal((await run(f)).result,NOT_MERGED);
});

const invalid = [
  ['README added rather than modified', f=>Object.assign(f.files[0],{filename:'README.md',status:'added'}), 'PROTECTED_PATH_CHANGED'],
  ['nested README', f=>f.files[0].filename='docs/README.md', 'PROTECTED_PATH_CHANGED'],
  ['other root Markdown', f=>f.files[0].filename='CHANGELOG.md', 'PROTECTED_PATH_CHANGED'],
  ['edited event', f => f.event.action = 'edited', 'EVENT_INVALID_OR_RERUN'],
  ['rerun', f => f.env.GITHUB_RUN_ATTEMPT = '2', 'EVENT_INVALID_OR_RERUN'],
  ['non-comment trigger', f => f.env.GITHUB_EVENT_NAME = 'push', 'EVENT_INVALID_OR_RERUN'],
  ['wrong repository ID', f => f.env.GITHUB_REPOSITORY_ID = '12', 'REPOSITORY_MISMATCH'],
  ['wrong payload repository name', f => f.event.repository.full_name = 'elsewhere/repo', 'REPOSITORY_MISMATCH'],
  ['wrong owner', f => f.event.repository.owner.id = 9, 'REPOSITORY_MISMATCH'],
  ['wrong ref', f => f.env.GITHUB_REF = 'refs/heads/topic', 'REPOSITORY_MISMATCH'],
  ['secondary account', f => f.env.GITHUB_ACTOR_ID = '39295904', 'NOT_OWNER'],
  ['forged sender ID', f => f.event.sender.id = 9, 'NOT_OWNER'],
  ['not PR', f => delete f.event.issue.pull_request, 'NOT_OPEN_PR_EVENT'],
  ['closed issue event', f => f.event.issue.state = 'closed', 'NOT_OPEN_PR_EVENT'],
  ['extra newline', f => f.event.comment.body += '\n', 'COMMAND_INVALID'],
  ['extra suffix or shell syntax', f => f.event.comment.body += '; env', 'COMMAND_INVALID'],
  ['merge rather than validate', f => f.event.comment.body = BODY.replace('validate', 'merge'), 'COMMAND_INVALID'],
  ['short hash', f => f.event.comment.body = BODY.replace(H, H.slice(1)), 'COMMAND_INVALID'],
  ['uppercase hash', f => f.event.comment.body = BODY.replace(H, H.toUpperCase()), 'COMMAND_INVALID'],
  ['wrong repo name in command', f => f.event.comment.body = BODY.replace('jupyter-live-mcp', 'elsewhere'), 'COMMAND_INVALID'],
  ['other merge method', f => f.event.comment.body = BODY.replace('squash', 'merge'), 'COMMAND_INVALID'],
  ['wrong issue number', f => f.event.issue.number = 8, 'APPROVAL_TUPLE_MISMATCH'],
  ['stale workflow SHA', f => f.env.GITHUB_SHA = X, 'APPROVAL_TUPLE_MISMATCH'],
  ['wrong issue URL', f => f.event.comment.issue_url += '0', 'COMMENT_IDENTITY_MISMATCH'],
  ['comment not owner-associated', f => f.event.comment.author_association = 'COLLABORATOR', 'COMMENT_IDENTITY_MISMATCH'],
  ['edited original', f => f.event.comment.updated_at = '2026-12-24T00:01:00Z', 'COMMENT_EDITED'],
  ['expired comment', f => f.clock += C.TTL_MS, 'COMMENT_EXPIRED_OR_INVALID_TIME'],
  ['future comment', f => f.clock -= C.TTL_MS, 'COMMENT_EXPIRED_OR_INVALID_TIME'],
  ['deleted comment', f => f.comment = null, 'COMMENT_IDENTITY_MISMATCH'],
  ['current comment body edited', f => f.comment.body += 'x', 'COMMENT_CHANGED'],
  ['current comment timestamp edited', f => f.comment.updated_at = '2026-12-24T00:02:00Z', 'COMMENT_CHANGED'],
  ['draft PR', f => f.pr.draft = true, 'PR_STATE_OR_SHA_MISMATCH'],
  ['merged PR', f => f.pr.merged = true, 'PR_STATE_OR_SHA_MISMATCH'],
  ['closed PR', f => f.pr.state = 'closed', 'PR_STATE_OR_SHA_MISMATCH'],
  ['fork PR', f => f.pr.head.repo.id = 12, 'PR_STATE_OR_SHA_MISMATCH'],
  ['base SHA mismatch', f => f.pr.base.sha = X, 'PR_STATE_OR_SHA_MISMATCH'],
  ['head SHA mismatch', f => f.pr.head.sha = X, 'PR_STATE_OR_SHA_MISMATCH'],
  ['base branch mismatch', f => f.pr.base.ref = 'release', 'PR_STATE_OR_SHA_MISMATCH'],
  ['main concurrently moved', f => f.branch.commit.sha = X, 'BRANCH_SHA_MISMATCH'],
  ['head has multiple parents', f => f.commit.parents.push({ sha: X }), 'HEAD_NOT_SINGLE_COMMIT_ON_BASE'],
  ['head parent mismatch', f => f.commit.parents[0].sha = X, 'HEAD_NOT_SINGLE_COMMIT_ON_BASE'],
  ['wrong comparison base', f => f.comparison.base_commit.sha = X, 'COMPARISON_TUPLE_MISMATCH'],
  ['wrong comparison merge base', f => f.comparison.merge_base_commit.sha = X, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison not ahead', f => f.comparison.status = 'diverged', 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison multiple ahead', f => f.comparison.ahead_by = 2, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison behind', f => f.comparison.behind_by = 1, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison total commits wrong', f => f.comparison.total_commits = 2, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison commits incomplete', f => f.comparison.commits = [], 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison head wrong', f => f.comparison.commits[0].sha = X, 'COMPARISON_TUPLE_MISMATCH'],
  ['incomplete changed files', f => f.files.pop(), 'CHANGED_FILES_INCOMPLETE'],
  ['workflow file modified', f => f.files[0].filename = '.github/workflows/ci.yml', 'PROTECTED_PATH_CHANGED'],
  ['workflow renamed away', f => Object.assign(f.files[0], { status: 'renamed', previous_filename: '.github/workflows/ci.yml' }), 'PROTECTED_PATH_CHANGED'],
  ['controller docs modified', f => f.files[0].filename = 'docs/grace-maintainer-gate.md', 'PROTECTED_PATH_CHANGED'],
  ['CI blob changed on head', f => f.ciHead.sha = X, 'CI_DEFINITION_CHANGED'],
  ['CI blob changed on base', f => f.ciBase.sha = X, 'CI_DEFINITION_CHANGED'],
  ['CI list truncated', f => f.runs.total_count = 101, 'CI_LIST_INCOMPLETE'],
  ['CI absent', f => f.runs = { total_count: 0, workflow_runs: [] }, 'CI_MISSING'],
  ['wrong CI workflow', f => f.runs.workflow_runs[0].workflow_id = 999, 'CI_MISSING'],
  ['CI pending', f => f.runs.workflow_runs[0].status = 'in_progress', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI neutral', f => f.runs.workflow_runs[0].conclusion = 'neutral', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI skipped', f => f.runs.workflow_runs[0].conclusion = 'skipped', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI wrong repo', f => f.runs.workflow_runs[0].head_repository.id = 99, 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI wrong path', f => f.runs.workflow_runs[0].path = '.github/workflows/evil.yml', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI wrong PR tuple', f => f.runs.workflow_runs[0].pull_requests[0].number = 8, 'CI_TUPLE_MISMATCH'],
  ['CI wrong base tuple', f => f.runs.workflow_runs[0].pull_requests[0].base.sha = X, 'CI_TUPLE_MISMATCH'],
  ['CI no PR tuple', f => f.runs.workflow_runs[0].pull_requests = [], 'CI_PR_AMBIGUOUS'],
  ['latest run fails after old success', f => {
    f.runs.workflow_runs.push({ ...f.runs.workflow_runs[0], id: 101, run_number: 11, conclusion: 'failure' });
    f.runs.total_count = 2;
  }, 'CI_LATEST_NOT_SUCCESSFUL'],
  ['matrix missing integration', f => f.jobs.jobs.pop(), 'CI_MATRIX_INCOMPLETE'],
  ['matrix duplicate', f => f.jobs.jobs[1].name = f.jobs.jobs[0].name, 'CI_MATRIX_AMBIGUOUS'],
  ['matrix attempt mismatched', f => f.jobs.jobs[0].run_attempt = 2, 'CI_JOB_NOT_SUCCESSFUL'],
  ['matrix job skipped', f => f.jobs.jobs[0].conclusion = 'skipped', 'CI_JOB_NOT_SUCCESSFUL'],
  ['pytest skipped', f => f.jobs.jobs[0].steps.find(x=>x.name.includes('pytest')).conclusion = 'skipped', 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['build missing', f => f.jobs.jobs[0].steps.pop(), 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['integration real execution skipped', f => f.jobs.jobs[1].steps.find(x=>x.name==='Exercise all real MCP and Jupyter integration tests').conclusion='skipped', 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['integration lock install missing', f => f.jobs.jobs[1].steps=f.jobs.jobs[1].steps.filter(x=>x.name!=='Install locked Jupyter test dependencies'), 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['integration job impersonates quality steps', f => f.jobs.jobs[1].steps=structuredClone(f.jobs.jobs[0].steps), 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['quality job impersonates integration steps', f => f.jobs.jobs[0].steps=structuredClone(f.jobs.jobs[1].steps), 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['read-only config changed', f => f.files[0].filename='uv.lock', 'PROTECTED_PATH_CHANGED'],
  ['read-only CRLF path', f=>f.files[0].filename+='\n','PROTECTED_PATH_CHANGED'],
  ['read-only >10 files', f=>{f.pr.changed_files=11;f.files=Array.from({length:11},(_,i)=>({filename:'tests/test_'+i+'.py',status:'added'}));},'CHANGED_FILES_INCOMPLETE'],
  ['read-only deletion', f=>f.files[0].status='removed','PROTECTED_PATH_CHANGED'],
  ['read-only rename', f=>Object.assign(f.files[0],{status:'renamed',previous_filename:'src/jupyter_live_mcp/old.py'}),'PROTECTED_PATH_CHANGED'],
  ['read-only base lock pin changed',f=>f.protectedBase['uv.lock'].sha=X,'PROTECTED_DEFINITION_CHANGED'],
  ['read-only head integration lock changed',f=>f.protectedHead['ci/integration-requirements.txt'].sha=X,'PROTECTED_DEFINITION_CHANGED'],
];
for (const [name, mutate, expected] of invalid) {
  test('reject: ' + name, async () => {
    const f = fixture();
    mutate(f);
    await assert.rejects(run(f), { message: expected });
    assert.ok(f.calls.every(p => p.startsWith(C.ROOT + '/')));
  });
}

for (const [name, suffix, mutate, code] of [
  ['comment edited late', '/issues/comments/42', f => f.comment.body += '!', 'COMMENT_CHANGED'],
  ['base moves late', '/branches/main', f => f.branch.commit.sha = X, 'BRANCH_SHA_MISMATCH'],
  ['PR updated late', '/pulls/7', f => f.pr.head.sha = X, 'PR_STATE_OR_SHA_MISMATCH'],
  ['CI rerun starts late', '/actions/runs?event=pull_request&head_sha=' + H + '&per_page=100',
    f => f.runs.workflow_runs[0].run_attempt++, 'CI_CHANGED_DURING_VALIDATION'],
]) {
  test('last read catches: ' + name, async () => {
    const f = fixture(), get = f.get;
    let reads = 0;
    f.get = async path => {
      if (path.endsWith(suffix) && ++reads === 2) mutate(f);
      return get(path);
    };
    await assert.rejects(run(f), { message: code });
  });
}

test('API adapter only performs GET against fixed HTTPS host with read token; no redirects', async () => {
  const calls = [];
  const get = makeGithubGet('mock-read-token', async (url, options) => {
    calls.push({ url, options });
    return { ok: true, headers:new Headers(), json: async () => ({ result: 'mock' }) };
  });
  assert.deepEqual(await get(C.ROOT + '/pulls/7'), { result: 'mock' });
  assert.equal(calls[0].url, 'https://api.github.com' + C.ROOT + '/pulls/7');
  assert.equal(calls[0].options.method, 'GET');
  assert.equal(calls[0].options.redirect, 'error');
  await assert.rejects(get('/repos/any/other/pulls/7'), { message: 'API_PATH_INVALID' });
  await assert.rejects(get(C.ROOT + '/../../other'), { message: 'API_PATH_INVALID' });
  await assert.rejects(get(C.ROOT + '/compare/' + B + '...' + H + '?per_page=100&page=2'), { message: 'API_PATH_INVALID' });
  await assert.rejects(get(C.ROOT + '/compare/../../other'), { message: 'API_PATH_INVALID' });
  await get(C.ROOT + '/compare/' + B + '...' + H);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].options.method, 'GET');
});
// Observed on #34 via both pinned GitHub API versions. The optional page
// query returned only a self-first Link with a one-commit complete body;
// the actual unpaged comparison returned identical bytes with no Link.
const observedB='3285d41262dba0ef01dbae1252471292f17d5b8f';
const observedH='312b480b2ee0e517f5dc57b5fa0c7139aa26d662';
const observedCompare=C.ROOT+'/compare/'+observedB+'...'+observedH;
const observedFirst='<https://api.github.com/repositories/1412646681/compare/'+observedB+'...'+observedH+'?per_page=100&page=1>; rel="first"';
const badComparePaths=[
  observedCompare+'?per_page=100&page=1',observedCompare+'?page=1',observedCompare+'?',
  C.ROOT+'/compare/main...'+observedH,C.ROOT+'/compare/'+observedB.toUpperCase()+'...'+observedH,
  C.ROOT+'/compare/'+observedB,C.ROOT+'/compare',C.ROOT+'/Compare/'+observedB+'...'+observedH,
  C.ROOT+'/%63ompare/'+observedB+'...'+observedH,C.ROOT+'/anything/../compare/'+observedB+'...'+observedH,
];
test('read-only immutable compare uses exact unpaged route and rejects variants before network',async()=>{
  const requests=[];const get=makeGithubGet('mock-read-token',async(url,options)=>{
    requests.push({url,method:options.method,redirect:options.redirect});
    return {ok:true,headers:new Headers(),json:async()=>({total_commits:1,commits:[{sha:observedH}]})};
  });
  assert.deepEqual(await get(observedCompare),{total_commits:1,commits:[{sha:observedH}]});
  for(const path of badComparePaths)await assert.rejects(get(path),{message:'API_PATH_INVALID'});
  assert.deepEqual(requests,[{url:'https://api.github.com'+observedCompare,method:'GET',redirect:'error'}]);
});
test('read-only unpaged comparison refuses every Link including actual self-first and empty',async()=>{
  for(const value of [observedFirst,'','<https://api.github.com'+observedCompare+'?page=2>; rel="next"',
    '<https://example.invalid/compare?page=1>; rel="first"',observedFirst+', '+observedFirst]){
    let reads=0;const get=makeGithubGet('mock-read-token',async()=>{
      reads++;return {ok:true,headers:new Headers({Link:value}),json:async()=>{throw Error('must not parse');}};
    });
    await assert.rejects(get(observedCompare),{message:'API_COMPARE_PAGINATED'});assert.equal(reads,1);
  }
});

test('API error fails closed instead of printing the response', async () => {
  const get = makeGithubGet('mock-read-token', async () => ({
    ok: false, json: async () => { throw Error('must not read error body'); },
  }));
  await assert.rejects(get(C.ROOT + '/pulls/7'), { message: 'API_READ_FAILED' });
});

// The controller's wiring is part of the security boundary. Exact audited
// snapshots deliberately require a corresponding review if either workflow
// changes. Also parse and exercise the loader using local command stubs only.
const fs = require('node:fs');
const { spawnSync } = require('node:child_process');

test('validator workflow is pinned to the audited read-only owner event and immutable loader', () => {
  const actual = fs.readFileSync('.github/workflows/grace-approval-validator.yml', 'utf8');
  const expected = "name: Grace maintainer evidence validator\non:\n  issue_comment:\n    types: [created]\n\npermissions:\n  contents: read\n  pull-requests: read\n  issues: read\n  actions: read\n\njobs:\n  validate:\n    # Fast reject before allocating a runner. Full parsing happens in the trusted script.\n    if: >-\n      github.repository_id == '1412646681' &&\n      github.event.repository.owner.id == 298689536 &&\n      github.event.sender.id == 298689536 &&\n      github.run_attempt == '1' &&\n      github.event.issue.pull_request &&\n      startsWith(github.event.comment.body, '/grace-maintainer validate ')\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - name: Validate exact PR evidence (never merge)\n        env:\n          GH_TOKEN: ${{ github.token }}\n        shell: bash\n        run: |\n          set -euo pipefail\n          [[ \"$GITHUB_SHA\" =~ ^[a-f0-9]{40}$ ]]\n          [[ \"$GITHUB_REF\" == refs/heads/main ]]\n          [[ \"$GITHUB_REPOSITORY\" == jlee-ax/jupyter-live-mcp ]]\n          script=$(mktemp --suffix=.cjs)\n          trap 'rm -f -- \"$script\"' EXIT\n          curl --fail --silent --show-error --max-time 30 \\\n            --header \"Authorization: Bearer $GH_TOKEN\" \\\n            --header \"Accept: application/vnd.github.raw+json\" \\\n            --header \"X-GitHub-Api-Version: 2022-11-28\" \\\n            --output \"$script\" \\\n            \"https://api.github.com/repos/jlee-ax/jupyter-live-mcp/contents/.github/scripts/grace-approval-gate.cjs?ref=$GITHUB_SHA\"\n          # The loader retrieves only the validator at the event's trusted default-branch commit.\n          node \"$script\"\n";
  assert.equal(actual, expected, 'Workflow wiring changed; review the full trust boundary');
});

test('unprivileged tests workflow is pinned to the audited read-only checkout and test command', () => {
  const actual = fs.readFileSync('.github/workflows/grace-approval-validator-tests.yml', 'utf8');
  const expected = "name: Grace maintainer validator tests\non:\n  pull_request:\n    branches: [main]\n  push:\n    branches: [main]\n\npermissions:\n  contents: read\n\njobs:\n  test-validator:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2\n        with:\n          persist-credentials: false\n      - uses: actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020 # v4\n        with:\n          node-version: '24'\n      - run: node --version && node --test .github/scripts/grace-approval-gate.test.cjs\n";
  assert.equal(actual, expected, 'Test workflow wiring changed; review permissions and checkout');
});

function loaderScript() {
  const workflow = fs.readFileSync('.github/workflows/grace-approval-validator.yml', 'utf8');
  const lines = workflow.split('\n');
  const start = lines.indexOf('        run: |');
  assert.ok(start >= 0);
  const block = [];
  for (const line of lines.slice(start + 1)) {
    if (line.length && !line.startsWith('          ')) break;
    block.push(line.slice(10));
  }
  return block.join('\n');
}

test('immutable loader is syntactically valid bash', () => {
  const result = spawnSync('bash', ['-n'], { input: loaderScript(), encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
});

function exerciseLoader(overrides = {}) {
  // Override curl and node in the same shell, never call the network or run
  // downloaded code. Keep the child environment minimal and credential-free.
  const stub = `
curl() {
  [[ "$#" == 14 ]] || return 91
  [[ "$1 $2 $3 $4 $5" == "--fail --silent --show-error --max-time 30" ]] || return 92
  [[ "$6" == --header && "$7" == "Authorization: Bearer fixture-read-token" ]] || return 93
  [[ "$8" == --header && "$9" == "Accept: application/vnd.github.raw+json" ]] || return 94
  [[ "\${10}" == --header && "\${11}" == "X-GitHub-Api-Version: 2022-11-28" ]] || return 95
  [[ "\${12}" == --output && "\${14}" == "https://api.github.com/repos/jlee-ax/jupyter-live-mcp/contents/.github/scripts/grace-approval-gate.cjs?ref=$GITHUB_SHA" ]] || return 96
  printf 'mock validator' > "\${13}"
  printf 'GET_IMMUTABLE_LOADER\n'
}
node() {
  [[ "$#" == 1 && "$(cat -- "$1")" == "mock validator" ]] || return 97
  printf 'EXECUTE_TRUSTED_LOADER\n'
}
`;
  return spawnSync('bash', ['--noprofile', '--norc'], {
    env: { PATH: process.env.PATH, GITHUB_SHA: B, GITHUB_REF: 'refs/heads/main',
      GITHUB_REPOSITORY: 'jlee-ax/jupyter-live-mcp', GH_TOKEN: 'fixture-read-token',
      ...overrides },
    input: stub + loaderScript(), encoding: 'utf8', timeout: 5000,
  });
}

test('loader passes only audited immutable URL and read-only fixture token to local curl stub', () => {
  const result = exerciseLoader();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, 'GET_IMMUTABLE_LOADER\nEXECUTE_TRUSTED_LOADER\n');
});

for (const [name, overrides] of [
  ['non-default ref', { GITHUB_REF: 'refs/pull/7/merge' }],
  ['wrong repository', { GITHUB_REPOSITORY: 'other/repo' }],
  ['malformed SHA', { GITHUB_SHA: B + '/evil' }],
]) {
  test('loader rejects ' + name + ' before any API read', () => {
    const result = exerciseLoader(overrides);
    assert.notEqual(result.status, 0);
    assert.equal(result.stdout, '');
  });
}

// Live merge preflight uses the original validator contract plus strict
// bot attribution, path allowlist, authentic CI and pinned branch rules.
const { validateMerge, validateMainRules, checkCommitAttribution, constants: M } = require('./grace-merge-gate.cjs');
const MERGE_BODY = BODY.replace('validate', 'merge');
const { createHash } = require('node:crypto');
const BASE_TREE = 'd'.repeat(40), CANDIDATE_TREE = 'e'.repeat(40);
const blobHash = bytes => createHash('sha1').update(Buffer.concat([
  Buffer.from('blob ' + bytes.length + '\0'), bytes,
])).digest('hex');
const manifestHash = changes => createHash('sha256').update(JSON.stringify(changes)).digest('hex');
function blobFixture(path, content) {
  const bytes = Buffer.from(content);
  const sha = blobHash(bytes);
  return {
    entry: { path, mode: '100644', type: 'blob', sha, size: bytes.length },
    response: { sha, size: bytes.length, encoding: 'base64', content: bytes.toString('base64') },
  };
}
function candidateBody(tree, manifest, base = B) {
  return 'Automated maintenance candidate. Reviewed before creation; no auto-merge.\n\nCandidate tree: '
    + tree + '\nManifest SHA-256: ' + manifest + '\nBase: ' + base
    + '\nExact owner approval is required before merging.';
}
function liveFixture() {
  const f = fixture();
  f.event.comment.body = MERGE_BODY;
  f.comment.body = MERGE_BODY;
  f.pr.user = { ...M.BOT, type: 'Bot' };
  f.pr.mergeable = true;
  f.pr.mergeable_state = 'clean';
  f.pr.head.ref = 'grace/candidate-' + 'f'.repeat(32);
  f.files[0].filename = 'src/jupyter_live_mcp/actual.py';
  const primary = f.runs.workflow_runs[0];
  primary.pull_requests[0].head.ref = f.pr.head.ref;
  primary.check_suite_id = 500;
  const validator = structuredClone(primary);
  Object.assign(validator, { id: 101, workflow_id: C.VALIDATOR_ID, path: C.VALIDATOR_PATH,
    check_suite_id: 501 });
  f.runs.workflow_runs.push(validator);
  f.runs.total_count = 2;
  f.jobs.jobs.forEach((j, i) => { j.id = 201 + i; });
  f.validatorJobs = { total_count: 1, jobs: [{ name: 'test-validator', id: 204, head_sha: H,
    run_id: 101, run_attempt: 1, status: 'completed', conclusion: 'success',
    steps: C.VALIDATOR_STEPS.map(name => ({ name, status: 'completed', conclusion: 'success' })) }] };
  f.validatorWorkflow = {id:validator.workflow_id,path:C.VALIDATOR_PATH,name:'Grace maintainer validator tests',state:'active'};
  f.validatorBlob = { type: 'file', sha: C.VALIDATOR_BLOB };
  const oldSource = blobFixture(f.files[0].filename, 'x = 1\n');
  const newSource = blobFixture(f.files[0].filename, 'x = 2\n');
  const newTest = blobFixture(f.files[1].filename, 'assert 2 == 2\n');
  const folders = ['src','src/jupyter_live_mcp'].map(path => ({
    path, type: 'tree', mode: '040000', sha: '1'.repeat(40),
  }));
  const pinnedDirs = ['.github','.github/workflows','ci'].map(path=>({path,type:'tree',mode:'040000',sha:'6'.repeat(40)}));
  const pinnedFiles = Object.entries(C.PROTECTED_BLOBS).map(([path,sha])=>({path,sha,type:'blob',mode:'100644',size:50}));
  f.baseCommit = { sha: B, tree: { sha: BASE_TREE } };
  f.commit.tree = { sha: CANDIDATE_TREE };
  f.oldTree = { sha: BASE_TREE, truncated: false, tree: [...folders, ...pinnedDirs,...pinnedFiles,oldSource.entry] };
  f.newTree = { sha: CANDIDATE_TREE, truncated: false,
    tree: [...folders,...structuredClone(pinnedDirs),...structuredClone(pinnedFiles), { path: 'tests', type: 'tree', mode: '040000', sha: '2'.repeat(40) },
      newSource.entry, newTest.entry] };
  f.blobs = { [newSource.entry.sha]: newSource.response, [newTest.entry.sha]: newTest.response };
  f.changes = [[newSource.entry.path, oldSource.entry.sha, newSource.entry.sha, '100644'],
    [newTest.entry.path, null, newTest.entry.sha, '100644']];
  f.manifest = manifestHash(f.changes);
  f.pr.body = candidateBody(CANDIDATE_TREE, f.manifest);
  f.creationReceipt = {
    id: 55, user: { ...M.BOT, type: 'Bot' },
    issue_url: 'https://api.github.com' + C.ROOT + '/issues/7',
    body: 'Grace maintainer creation receipt: head=' + H + ' base=' + B + ' tree=' + CANDIDATE_TREE
      + ' manifest=' + f.manifest + ' nonce=' + 'f'.repeat(32),
    created_at: '2026-12-23T23:58:00Z', updated_at: '2026-12-23T23:58:00Z',
    performed_via_github_app: { id: 6373254 },
  };
  f.creationComments = [f.creationReceipt, f.comment];
  f.pr.comments = f.creationComments.length;
  f.commitAuthor = { sha: H, author: { ...M.BOT, type: 'Bot' }, committer: { ...M.BOT, type: 'Bot' },
    commit: { tree: { sha: CANDIDATE_TREE }, verification: { verified: true, reason: 'valid' } } };
  const rules = [{ type: 'deletion' }, { type: 'non_fast_forward' },
    { type: 'pull_request', parameters: structuredClone(M.PULL_PARAMETERS) },
    { type: 'required_status_checks', parameters: { strict_required_status_checks_policy: true,
      do_not_enforce_on_create: false, required_status_checks: M.REQUIRED.map(context =>
        ({ context, integration_id: M.ACTIONS_ID })) } }];
  f.ruleset = { id: M.RULESET_ID, source: 'jlee-ax/jupyter-live-mcp',
    source_type: 'Repository', target: 'branch', enforcement: 'active',
    updated_at: new Date(M.RULESET_UPDATED).toISOString(),
    conditions: { ref_name: { include: ['refs/heads/main'], exclude: [] } },
    bypass_actors: [], current_user_can_bypass: 'never', rules };
  f.effective = structuredClone(rules).map(r => ({ ...r, ruleset_id: M.RULESET_ID,
    ruleset_source_type: 'Repository', ruleset_source: 'jlee-ax/jupyter-live-mcp' }));
  f.checkRuns = { total_count: f.jobs.jobs.length + f.validatorJobs.jobs.length, check_runs: [...f.jobs.jobs, ...f.validatorJobs.jobs].map(j => ({
    id: j.id, name: j.name, head_sha: H, app: { id: M.ACTIONS_ID },
    status: 'completed', conclusion: 'success', check_suite: { id: j.run_id === 100 ? 500 : 501 },
    details_url: 'https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/' + j.run_id + '/job/' + j.id,
  })) };
  // Independent, canonical owner-authorized reviewer evidence. This fixture
  // models real GitHub read-only resources; no credential or external writes.
  const P=require('./grace-reviewer-publisher.cjs');
  const reviewTime='2026-12-23T23:58:20.000Z', dispatchTime='2026-12-23T23:58:30Z';
  f.jobs.jobs.forEach(j=>j.completed_at='2026-12-23T23:58:10Z');
  f.validatorJobs.jobs.forEach(j=>j.completed_at='2026-12-23T23:58:11Z');
  f.synthetic={sha:'3'.repeat(40),tree:{sha:CANDIDATE_TREE},parents:[{sha:B},{sha:H}]};
  f.pr.merge_commit_sha=f.synthetic.sha;
  f.reviewPacket={schema:3,repo:'jlee-ax/jupyter-live-mcp',pr:7,head:H,base:B,tree:CANDIDATE_TREE,
    reviewer:'gpt-6.2-astra-ultra',mode:'routine',verdict:'APPROVE',reviewed_at:reviewTime,
    evidence_sha256:'1'.repeat(64),findings:[],body:'Independent exact candidate and hosted tests verified.',
    workflow_runs:{ci:100,validator:101},nonce:'2'.repeat(32),registration_policy_sha256:P.constants.REGISTRATION_POLICY_SHA256};
  f.reviewComment={id:56,user:f.comment.user,author_association:'OWNER',issue_url:f.comment.issue_url,
    created_at:dispatchTime,updated_at:dispatchTime};
  f.review={id:650,commit_id:H,state:'APPROVED',user:{id:P.constants.BOT_ID,login:P.constants.BOT_LOGIN,type:'Bot'},
    submitted_at:'2026-12-23T23:58:48Z'};
  f.refreshReview=()=>{
    const raw=Buffer.from(P.encode(f.reviewPacket));const digest=P.hash(raw);
    f.reviewComment.body='/grace-reviewer publish digest='+digest+' packet='+raw.toString('base64url');
    f.review.body=P.body({...f.reviewPacket,digest});
  };
  f.refreshReview();
  f.creationComments.push(f.reviewComment);
  f.pr.comments=f.creationComments.length;
  f.reviews=[f.review];
  f.publisherRun={id:700,workflow_id:P.constants.REVIEW_WORKFLOW_ID,path:P.constants.REVIEW_WORKFLOW_PATH,
    display_title:'Grace reviewer PR 7 comment 56',event:'issue_comment',head_sha:B,head_branch:'main',
    repository:{id:C.REPO_ID},head_repository:{id:C.REPO_ID},actor:f.comment.user,triggering_actor:f.comment.user,
    status:'completed',conclusion:'success',run_attempt:1,run_started_at:'2026-12-23T23:58:35Z',updated_at:'2026-12-23T23:58:55Z'};
  const step=name=>({name,status:'completed',conclusion:'success'});
  f.publisherJobs={total_count:2,jobs:[
    {id:701,name:'preflight',run_id:700,run_attempt:1,head_sha:B,status:'completed',conclusion:'success',
      started_at:'2026-12-23T23:58:36Z',completed_at:'2026-12-23T23:58:40Z',steps:[
        step('Load trusted immutable main reviewer only (no candidate checkout)'),
        step('Validate exact independent review dispatch and public visibility without key')]},
    {id:702,name:'publish',run_id:700,run_attempt:1,head_sha:B,status:'completed',conclusion:'success',
      started_at:'2026-12-23T23:58:42Z',completed_at:'2026-12-23T23:58:52Z',steps:[
        step('Independently reload exact trusted main reviewer'),step('Revalidate without reviewer key'),
        step('Publish at most one exact-head review and revoke token')]}]};
  f.publisherHistory={total_count:1,workflow_runs:[f.publisherRun]};
  const oldGet = f.get;
  f.get = async path => {
    const suffix = path.slice(C.ROOT.length);
    let value;
    switch (suffix) {
      case '/commits/' + H: value = f.commitAuthor; break;
      case '/git/commits/' + f.synthetic.sha: value=f.synthetic;break;
      case '/pulls/7/reviews?per_page=100': value=f.reviews;break;
      case '/pulls/7/reviews/650': value=f.review;break;
      case '/issues/comments/56': value=f.reviewComment;break;
      case '/actions/workflows/467087077/runs?event=issue_comment&head_sha='+B+'&per_page=100&page=1': value=f.publisherHistory;break;
      case '/actions/runs/700': value=f.publisherRun;break;
      case '/actions/runs/700/attempts/1/jobs?per_page=100': value=f.publisherJobs;break;
      case '/issues/7/comments?per_page=100': value = f.creationComments; break;
      case '/git/commits/' + B: value = f.baseCommit; break;
      case '/git/trees/' + BASE_TREE + '?recursive=1': value = f.oldTree; break;
      case '/git/trees/' + CANDIDATE_TREE + '?recursive=1': value = f.newTree; break;
      case '/actions/workflows/' + C.VALIDATOR_FILENAME: value = f.validatorWorkflow; break;
      case '/contents/' + C.VALIDATOR_PATH + '?ref=' + H:
      case '/contents/' + C.VALIDATOR_PATH + '?ref=' + B: value = f.validatorBlob; break;
      case '/actions/runs/101/attempts/1/jobs?per_page=100': value = f.validatorJobs; break;
      case '/rulesets/' + M.RULESET_ID: value = f.ruleset; break;
      case '/rules/branches/main?per_page=100&page=1': value = f.effective; break;
      case '/commits/' + H + '/check-runs?filter=all&per_page=100': value = f.checkRuns; break;
      default: {
        const hash = suffix.match(/^\/git\/blobs\/([a-f0-9]{40})$/)?.[1];
        if (!hash || !Object.hasOwn(f.blobs, hash)) return oldGet(path);
        value = f.blobs[hash];
      }
    }
    f.calls.push(path);
    return structuredClone(value);
  };
  return f;
}
const runMerge = f => validateMerge({ env: f.env, event: f.event, get: f.get, now: () => f.clock });
test('live preflight validates bot-authored candidate, exact SHA, three authentic checks and active pinned rules', async () => {
  const f = liveFixture();
  const result = await runMerge(f);
  assert.equal(result.result, NOT_MERGED);
  assert.ok(!result.mergeEnabled);
  assert.equal(result.head, H);
  assert.equal(result.base, B);
  assert.equal(result.candidateBranch, f.pr.head.ref);
  assert.deepEqual(result.jobs, M.REQUIRED);
  assert.equal(result.validatorRunId, 101);
  assert.equal(result.tree, CANDIDATE_TREE);
  assert.equal(result.manifest, f.manifest);
  assert.equal(result.creationReceiptId, f.creationReceipt.id);
  assert.equal(f.calls.filter(p => p.endsWith('/issues/7/comments?per_page=100')).length, 3);
  assert.equal(f.calls.filter(p => p.endsWith('/rulesets/' + M.RULESET_ID)).length, 2);
  assert.equal(f.calls.filter(p => p.includes('/check-runs?')).length, 2);
  // Rules-only gate is also reusable by the candidate creator.
  await validateMainRules(f.get);
});

test('merge parser is explicitly opt-in; original validation cannot accept merge command', () => {
  assert.throws(() => parseCommand(MERGE_BODY), { message: 'COMMAND_INVALID' });
  assert.throws(() => parseCommand(BODY, 'merge'), { message: 'COMMAND_INVALID' });
  assert.throws(() => parseCommand(MERGE_BODY, 'create'), { message: 'VERB_INVALID' });
  assert.equal(parseCommand(MERGE_BODY, 'merge').head, H);
});

for (const [name, mutate, code] of [
  ['human PR creator', f => f.pr.user = { id: C.OWNER_ID, login: 'jlee-ax' }, 'PR_NOT_BOT_CANDIDATE'],
  ['wrong bot ID', f => f.pr.user.id = 1, 'PR_NOT_BOT_CANDIDATE'],
  ['candidate branch wrong namespace', f => f.pr.head.ref = 'fix/candidate', 'PR_NOT_BOT_CANDIDATE'],
  ['candidate branch invalid nonce', f => f.pr.head.ref += 'x', 'PR_NOT_BOT_CANDIDATE'],
  ['candidate branch newline', f => f.pr.head.ref += '\n', 'PR_NOT_BOT_CANDIDATE'],
  ['human commit author', f => f.commitAuthor.author.id = C.OWNER_ID, 'COMMIT_NOT_BOT_AUTHORED'],
  ['no linked commit author', f => f.commitAuthor.author = null, 'COMMIT_NOT_BOT_AUTHORED'],
  ['commit SHA mismatch', f => f.commitAuthor.sha = X, 'COMMIT_NOT_BOT_AUTHORED'],
  ['human commit committer', f => f.commitAuthor.committer.id = C.OWNER_ID, 'COMMIT_SIGNER_NOT_TRUSTED'],
  ['wrong signing web-flow ID', f => f.commitAuthor.committer = { id: 19864448, login:'web-flow', type:'User' }, 'COMMIT_SIGNER_NOT_TRUSTED'],
  ['wrong signing web-flow login', f => f.commitAuthor.committer = { id: 19864447, login:'other', type:'User' }, 'COMMIT_SIGNER_NOT_TRUSTED'],
  ['wrong signing web-flow type', f => f.commitAuthor.committer = { id: 19864447, login:'web-flow', type:'Bot' }, 'COMMIT_SIGNER_NOT_TRUSTED'],
  ['unverified commit', f => f.commitAuthor.commit.verification.verified = false, 'COMMIT_SIGNATURE_NOT_VALID'],
  ['missing signature metadata', f => delete f.commitAuthor.commit.verification, 'COMMIT_SIGNATURE_NOT_VALID'],
  ['invalid signature reason', f => f.commitAuthor.commit.verification.reason = 'unsigned', 'COMMIT_SIGNATURE_NOT_VALID'],
  ['missing author type', f => delete f.commitAuthor.author.type, 'COMMIT_NOT_BOT_AUTHORED'],
  ['bot type mismatch', f => f.commitAuthor.author.type = 'User', 'COMMIT_NOT_BOT_AUTHORED'],
  ['PR mergeability unknown', f => f.pr.mergeable = null, 'PR_MERGEABLE_NOT_CLEAN'],
  ['PR not clean', f => f.pr.mergeable_state = 'blocked', 'PR_MERGEABLE_NOT_CLEAN'],
  ['PR dirty', f => f.pr.mergeable_state = 'dirty', 'PR_MERGEABLE_NOT_CLEAN'],
  ['PR body arbitrary suffix', f => f.pr.body += '\nextra', 'PR_CANDIDATE_BODY_INVALID'],
  ['PR body wrong base', f => f.pr.body = candidateBody(CANDIDATE_TREE, f.manifest, X), 'PR_CANDIDATE_BODY_INVALID'],
  ['PR body wrong tree', f => f.pr.body = candidateBody(X, f.manifest), 'HEAD_CANDIDATE_TREE_MISMATCH'],
  ['actual Git commit tree replaced', f => f.commit.tree.sha = X, 'HEAD_CANDIDATE_TREE_MISMATCH'],
  ['REST head tree mismatch', f => f.commitAuthor.commit.tree.sha = X, 'HEAD_CANDIDATE_TREE_MISMATCH'],
  ['PR manifest mismatch', f => { f.pr.body = candidateBody(CANDIDATE_TREE, '0'.repeat(64));
    f.creationReceipt.body = f.creationReceipt.body.replace(f.manifest, '0'.repeat(64)); }, 'MANIFEST_MISMATCH'],
  ['candidate symlink mode', f => f.newTree.tree.find(e => e.path === f.files[0].filename).mode = '120000', 'TREE_MODE_INVALID'],
  ['candidate executable mode', f => f.newTree.tree.find(e => e.path === f.files[0].filename).mode = '100755', 'TREE_MODE_INVALID'],
  ['candidate deleted file', f => f.oldTree.tree.push(blobFixture('src/jupyter_live_mcp/deleted.py', 'a').entry), 'DELETE_NOT_ALLOWED'],
  ['candidate oversized blob', f => f.newTree.tree.find(e => e.path === f.files[0].filename).size = 999999, 'CHANGE_NOT_ALLOWED'],
  ['candidate changed blob content', f => f.blobs[Object.keys(f.blobs)[0]].content = 'AAAAAA==', 'BLOB_CONTENT_MISMATCH'],
  ['comparison status inconsistent with tree', f => f.files[1].status = 'modified', 'CANDIDATE_COMPARISON_TREE_MISMATCH'],
  ['comparison deletion', f => f.files[0].status = 'removed', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['comparison rename', f => Object.assign(f.files[0], { status: 'renamed', previous_filename: 'src/jupyter_live_mcp/previous.py' }), 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['missing creation receipt', f => { f.creationComments.shift(); f.pr.comments--; }, 'CREATION_RECEIPT_MISSING_OR_DUPLICATED'],
  ['forged owner creation receipt', f => f.creationReceipt.user = { id: C.OWNER_ID, login: 'jlee-ax', type: 'User' }, 'CREATION_RECEIPT_INVALID'],
  ['receipt wrong bot ID', f => f.creationReceipt.user.id = 2, 'CREATION_RECEIPT_INVALID'],
  ['receipt wrong actor type', f => f.creationReceipt.user.type = 'User', 'CREATION_RECEIPT_INVALID'],
  ['receipt altered body', f => f.creationReceipt.body += 'x', 'CREATION_RECEIPT_INVALID'],
  ['receipt wrong manifest', f => f.creationReceipt.body = f.creationReceipt.body.replace(f.manifest, '0'.repeat(64)), 'CREATION_RECEIPT_INVALID'],
  ['receipt wrong nonce', f => f.creationReceipt.body += 'f', 'CREATION_RECEIPT_INVALID'],
  ['receipt edited timestamp', f => f.creationReceipt.updated_at = '2026-12-23T23:59:00Z', 'CREATION_RECEIPT_INVALID'],
  ['receipt invalid timestamp', f => f.creationReceipt.created_at = f.creationReceipt.updated_at = 'invalid', 'CREATION_RECEIPT_INVALID'],
  ['receipt newer than approval', f => f.creationReceipt.created_at = f.creationReceipt.updated_at = '2026-12-24T00:01:00Z', 'CREATION_RECEIPT_INVALID'],
  ['receipt wrong issue', f => f.creationReceipt.issue_url += '0', 'CREATION_RECEIPT_INVALID'],
  ['receipt wrong app', f => f.creationReceipt.performed_via_github_app.id = 1, 'CREATION_RECEIPT_INVALID'],
  ['receipt invalid ID', f => f.creationReceipt.id = 0, 'CREATION_RECEIPT_INVALID'],
  ['duplicate receipt', f => { f.creationComments.push({ ...f.creationReceipt, id: 56 }); f.pr.comments++; }, 'CREATION_RECEIPT_MISSING_OR_DUPLICATED'],
  ['truncated receipt list', f => f.pr.comments += 1, 'CREATION_RECEIPT_LIST_INCOMPLETE'],
  ['receipt list page limit', f => { while(f.creationComments.length < 100) f.creationComments.push({ body: 'other' }); f.pr.comments = 100; }, 'CREATION_RECEIPT_LIST_INCOMPLETE'],
  ['config change', f => f.files[0].filename = 'pyproject.toml', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['arbitrary src package', f => f.files[0].filename = 'src/other/evil.py', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['docs executable', f => f.files[0].filename = 'docs/evil.py', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['path traversal', f => f.files[0].filename = 'tests/../hidden.py', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['path newline', f => f.files[0].filename += '\n', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['rename from config', f => Object.assign(f.files[0], { status:'renamed', previous_filename:'pyproject.toml' }), 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['duplicate immutable paths', f => f.files[1].filename = f.files[0].filename, 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['pinned base lock altered', f => f.oldTree.tree.find(x=>x.path==='uv.lock').sha=X, 'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['pinned candidate lock altered', f => f.newTree.tree.find(x=>x.path==='ci/integration-requirements.txt').sha=X, 'PROTECTED_BASE_OR_CANDIDATE_BLOB_CHANGED'],
  ['test configuration source changed', f => f.files[0].filename='tests/conftest.py', 'CANDIDATE_PATH_OUTSIDE_SCOPE'],
  ['validator workflow blob altered', f => f.validatorBlob.sha = X, 'VALIDATOR_DEFINITION_CHANGED'],
  ['validator missing', f => { f.runs.workflow_runs.pop(); f.runs.total_count--; }, 'CI_MISSING'],
  ['validator workflow disabled', f => f.validatorWorkflow.state='disabled_manually', 'VALIDATOR_IDENTITY_MISMATCH'],
  ['validator workflow path forged', f => f.validatorWorkflow.path='.github/workflows/other.yml', 'VALIDATOR_IDENTITY_MISMATCH'],
  ['validator workflow ID replaced with positive ID', f => f.validatorWorkflow.id=C.VALIDATOR_ID+1, 'VALIDATOR_IDENTITY_MISMATCH'],
  ['validator workflow ID invalid', f => f.validatorWorkflow.id=0, 'VALIDATOR_IDENTITY_MISMATCH'],
  ['validator pending', f => f.runs.workflow_runs[1].status = 'queued', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['validator bad tuple', f => f.runs.workflow_runs[1].pull_requests[0].base.sha = X, 'CI_TUPLE_MISMATCH'],
  ['validator job missing', f => f.validatorJobs.jobs = [], 'CI_MATRIX_INCOMPLETE'],
  ['validator test skipped', f => f.validatorJobs.jobs[0].steps[0].conclusion = 'skipped', 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['missing authenticated check', f => { f.checkRuns.check_runs.pop(); f.checkRuns.total_count--; }, 'CHECK_RUN_MISSING_FORGED_OR_NEWER'],
  ['fake GitHub Actions app', f => f.checkRuns.check_runs[0].app.id = 1, 'CHECK_RUN_MISSING_FORGED_OR_NEWER'],
  ['wrong check suite', f => f.checkRuns.check_runs[0].check_suite.id = 1, 'CHECK_RUN_NOT_AUTHENTIC_SUCCESS'],
  ['forged details URL', f => f.checkRuns.check_runs[0].details_url += '/fake', 'CHECK_RUN_NOT_AUTHENTIC_SUCCESS'],
  ['check pending', f => f.checkRuns.check_runs[0].status = 'queued', 'CHECK_RUN_NOT_AUTHENTIC_SUCCESS'],
  ['check latest unsuccessful', f => {
    f.checkRuns.check_runs.push({ ...f.checkRuns.check_runs[0], id: 205, conclusion: 'failure' });
    f.checkRuns.total_count++;
  }, 'CHECK_RUN_MISSING_FORGED_OR_NEWER'],
  ['truncated check run listing', f => f.checkRuns.total_count++, 'CHECK_RUN_LIST_INCOMPLETE'],
  ['changed ruleset timestamp', f => f.ruleset.updated_at = '2026-12-24T14:21:57Z', 'RULESET_NOT_PINNED_OR_BYPASS'],
  ['bypass list nonempty', f => f.ruleset.bypass_actors.push({ actor_id: M.BOT.id }), 'RULESET_NOT_PINNED_OR_BYPASS'],
  ['bypass permitted', f => f.ruleset.current_user_can_bypass = 'always', 'RULESET_NOT_PINNED_OR_BYPASS'],
  ['inactive ruleset', f => f.ruleset.enforcement = 'evaluate', 'RULESET_NOT_PINNED_OR_BYPASS'],
  ['ruleset wrong branch', f => f.ruleset.conditions.ref_name.include = ['refs/heads/dev'], 'RULESET_NOT_PINNED_OR_BYPASS'],
  ['bootstrap rules missing validator', f=>f.ruleset.rules[3].parameters.required_status_checks.pop(), 'RULES_CHECKS_NOT_STRICT'],
  ['strict check disabled in ruleset', f => f.ruleset.rules[3].parameters.strict_required_status_checks_policy = false, 'RULES_CHECKS_NOT_STRICT'],
  ['check source unpinned', f => f.ruleset.rules[3].parameters.required_status_checks[0].integration_id = 0, 'RULES_CHECKS_NOT_STRICT'],
  ['deletion rule removed', f => f.ruleset.rules.shift(), 'RULES_MISSING_OR_CHANGED'],
  ['pull request rule missing', f => f.effective.splice(2, 1), 'RULES_MISSING_OR_CHANGED'],
  ['effective rules not from pinned ID', f => f.effective[0].ruleset_id = 2, 'EFFECTIVE_RULES_MISMATCH'],
  ['effective checks not strict', f => f.effective[3].parameters.strict_required_status_checks_policy = false, 'RULES_CHECKS_NOT_STRICT'],
]) {
  test('merge preflight rejects ' + name, async () => {
    const f = liveFixture();
    mutate(f);
    await assert.rejects(runMerge(f), { message: code });
  });
}
test('verified web-flow committer with exact authenticated bot author passes merge preflight', async () => {
  const f = liveFixture();
  f.commitAuthor.committer = { id: 19864447, login: 'web-flow', type: 'User' };
  assert.doesNotThrow(() => checkCommitAttribution(f.commitAuthor));
  const receipt = await runMerge(f);
  assert.equal(receipt.result, NOT_MERGED);
  assert.equal(receipt.head, H);
});
test('verified bot committer passes shared attribution check', () => {
  const f = liveFixture();
  assert.doesNotThrow(() => checkCommitAttribution(f.commitAuthor));
});
test('merge preflight accepts absent bypass fields only with exact pinned rules and timestamp', async () => {
  const f = liveFixture();
  delete f.ruleset.bypass_actors;
  delete f.ruleset.current_user_can_bypass;
  assert.equal((await runMerge(f)).result, NOT_MERGED);
});
for (const [name, suffix, mutate, code] of [
  ['late PR body replaced', '/pulls/7',
    f => f.pr.body = candidateBody(CANDIDATE_TREE, '0'.repeat(64)), 'PR_CANDIDATE_BODY_CHANGED'],
  ['late PR no longer clean', '/pulls/7',
    f => f.pr.mergeable_state = 'blocked', 'PR_MERGEABLE_NOT_CLEAN'],
  ['late creation receipt replacement', '/issues/7/comments?per_page=100',
    f => f.creationReceipt.id = 56, 'CREATION_RECEIPT_CHANGED'],
  ['late creation receipt deletion', '/issues/7/comments?per_page=100',
    f => f.creationComments.shift(), 'CREATION_RECEIPT_LIST_INCOMPLETE'],
  ['late creation receipt edit', '/issues/7/comments?per_page=100',
    f => f.creationReceipt.updated_at = '2026-12-24T00:01:00Z', 'CREATION_RECEIPT_INVALID'],
  ['late validator identity changed', '/actions/workflows/' + C.VALIDATOR_FILENAME,
    f => f.validatorWorkflow.id += 1, 'VALIDATOR_IDENTITY_MISMATCH'],
  ['late ruleset update', '/rulesets/' + M.RULESET_ID,
    f => f.ruleset.updated_at = '2026-12-24T14:22:00+09:00', 'RULESET_NOT_PINNED_OR_BYPASS'],
  ['late effective rule removed', '/rules/branches/main?per_page=100&page=1',
    f => f.effective.pop(), 'RULES_MISSING_OR_CHANGED'],
  ['late new failed check', '/commits/' + H + '/check-runs?filter=all&per_page=100',
    f => { f.checkRuns.check_runs.push({ ...f.checkRuns.check_runs[0], id: 205, status: 'queued' }); f.checkRuns.total_count++; },
    'CHECK_RUN_MISSING_FORGED_OR_NEWER'],
]) {
  test('merge preflight rejects ' + name, async () => {
    const f = liveFixture(), oldGet = f.get;
    let reads = 0;
    f.get = path => {
      if (path.endsWith(suffix) && ++reads === 2) mutate(f);
      return oldGet(path);
    };
    await assert.rejects(runMerge(f), { message: code });
  });
}

for(const [name,mutate,code] of [
  ['missing approval',f=>f.reviews=[],'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'],
  ['dismissed approval',f=>f.review.state='DISMISSED','INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'],
  ['wrong official actor',f=>f.review.user.id=1,'INDEPENDENT_REVIEW_ACTOR_INVALID'],
  ['wrong actor login',f=>f.review.user.login='other[bot]','INDEPENDENT_REVIEW_ACTOR_INVALID'],
  ['wrong official head',f=>f.review.commit_id=X,'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'],
  ['duplicate approval',f=>f.reviews.push({...f.review,id:651}),'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'],
  ['duplicate review ID',f=>f.reviews.push({...f.review}),'INDEPENDENT_REVIEW_HISTORY_INCOMPLETE'],
  ['wrong review body',f=>f.review.body='APPROVED','INDEPENDENT_REVIEW_BODY_INVALID'],
  ['tampered owner packet',f=>f.reviewComment.body+='x','INDEPENDENT_REVIEW_PACKET_INVALID'],
  ['wrong owner packet actor',f=>f.reviewComment.user={id:1,login:'other'},'INDEPENDENT_REVIEW_OWNER_PACKET_MISSING'],
  ['edited owner packet',f=>f.reviewComment.updated_at=stamp,'INDEPENDENT_REVIEW_OWNER_PACKET_MISSING'],
  ['wrong packet tree',f=>{f.reviewPacket.tree=X;f.refreshReview();},'INDEPENDENT_REVIEW_PACKET_TUPLE_MISMATCH'],
  ['wrong packet base',f=>{f.reviewPacket.base=X;f.refreshReview();},'INDEPENDENT_REVIEW_PACKET_TUPLE_MISMATCH'],
  ['wrong packet mode',f=>{f.reviewPacket.mode='setup';f.refreshReview();},'INDEPENDENT_REVIEW_PACKET_TUPLE_MISMATCH'],
  ['wrong CI run',f=>{f.reviewPacket.workflow_runs.ci=199;f.refreshReview();},'INDEPENDENT_REVIEW_PACKET_TUPLE_MISMATCH'],
  ['CI attempt after decision',f=>f.jobs.jobs[0].completed_at=stamp,'INDEPENDENT_REVIEW_CAUSAL_TIME'],
  ['malformed timestamp array',f=>f.review.submitted_at=[f.review.submitted_at],'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'],
  ['wrong synthetic tree',f=>f.synthetic.tree.sha=X,'SYNTHETIC_MERGE_TUPLE_MISMATCH'],
  ['wrong synthetic parents',f=>f.synthetic.parents.reverse(),'SYNTHETIC_MERGE_TUPLE_MISMATCH'],
  ['missing publisher',f=>{f.publisherHistory.workflow_runs=[];f.publisherHistory.total_count=0;},'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'],
  ['ambiguous publisher',f=>{f.publisherHistory.workflow_runs.push({...f.publisherRun,id:710});f.publisherHistory.total_count++;},'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'],
  ['failed publisher',f=>f.publisherRun.conclusion='failure','INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'],
  ['wrong publisher actor',f=>f.publisherRun.actor={id:9,login:'other'},'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'],
  ['wrong publisher attempt',f=>f.publisherRun.run_attempt=2,'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'],
  ['wrong publisher step',f=>f.publisherJobs.jobs[1].steps[2].conclusion='failure','INDEPENDENT_PUBLISHER_JOB_FAILED'],
  ['old approval outside publication',f=>f.review.submitted_at='2026-12-23T23:58:30Z','INDEPENDENT_REVIEW_PUBLICATION_TIME'],
]) test('merge gate blocks '+name,async()=>{const f=liveFixture();mutate(f);await assert.rejects(runMerge(f),{message:code});});

test('unrelated public review does not replace or conflict with the trusted reviewer',async()=>{
  const f=liveFixture();f.reviews.push({id:651,commit_id:H,state:'CHANGES_REQUESTED',user:{id:9,login:'reader',type:'User'}});
  assert.equal((await runMerge(f)).reviewProof.reviewId,650);
});
test('direct review readback conflict fails closed',async()=>{
  const f=liveFixture(),get=f.get;
  f.get=async path=>path.endsWith('/pulls/7/reviews/650')?{...f.review,state:'DISMISSED'}:get(path);
  await assert.rejects(runMerge(f),{message:'INDEPENDENT_REVIEW_CHANGED'});
});
function addSafeResume(f){
  const P=require('./grace-reviewer-publisher.cjs'),get=f.get;
  const original=f.reviewComment;
  const digest=f.reviewComment.body.split(' ')[2].slice(7);
  const resumePacket={schema:2,repo:'jlee-ax/jupyter-live-mcp',pr:7,original_comment:56,original_digest:digest,
    prior_run:710,nonce:'4'.repeat(32),registration_policy_sha256:P.constants.REGISTRATION_POLICY_SHA256};
  const raw=Buffer.from(P.encode(resumePacket));const resume={...original,id:57,
    body:'/grace-reviewer resume digest='+P.hash(raw)+' packet='+raw.toString('base64url'),
    created_at:'2026-12-23T23:58:34Z',updated_at:'2026-12-23T23:58:34Z'};
  const prior={...f.publisherRun,id:710,run_started_at:'2026-12-23T23:58:30Z',updated_at:'2026-12-23T23:58:33Z',conclusion:'failure'};
  const priorJobs={total_count:2,jobs:[
    {...f.publisherJobs.jobs[0],id:711,run_id:710,conclusion:'failure',started_at:'2026-12-23T23:58:31Z',completed_at:'2026-12-23T23:58:32Z'},
    {...f.publisherJobs.jobs[1],id:712,run_id:710,conclusion:'skipped',steps:[],runner_id:null,runner_name:null}]};
  f.publisherRun.display_title='Grace reviewer PR 7 comment 57';f.publisherHistory.workflow_runs.push(prior);f.publisherHistory.total_count++;
  f.creationComments.push(resume);f.pr.comments++;
  f.get=async path=>path.endsWith('/actions/runs/710')?prior:path.endsWith('/actions/runs/710/attempts/1/jobs?per_page=100')?priorJobs:path.endsWith('/issues/comments/57')?resume:get(path);
  return {resume,packet:resumePacket,priorJobs};
}
test('approved owner review resume proves prior publisher never started',async()=>{
  const f=liveFixture(),{priorJobs}=addSafeResume(f);
  const proof=(await runMerge(f)).reviewProof;assert.equal(proof.priorRunId,710);assert.equal(proof.dispatchId,57);
  priorJobs.jobs[1].runner_id=1;
  await assert.rejects(runMerge(f),{message:'INDEPENDENT_PRIOR_PUBLISHER_MAY_HAVE_STARTED'});
});

test('read-only complete proof refuses contradictory Link',async()=>{
  const get=makeGithubGet('mock-read-token',async()=>({ok:true,headers:new Headers({Link:'<next>; rel="next"'}),json:async()=>{throw Error('must not parse');}}));
  await assert.rejects(get(C.ROOT+'/pulls/7/reviews?per_page=100'),{message:'API_COMPLETE_LIST_PAGINATED'});
});

// Shared with the integrated local live runner tests.
module.exports = { liveFixture, addSafeResume };

// Required CI entrypoint also executes live controller and candidate suites.
require("./grace-candidate-gate.test.cjs");
require("./grace-live-runner.test.cjs");
require("./grace-readme-policy.test.cjs");
require("./grace-reviewer-publisher.test.cjs");

test('merge gate rejects a current-head official review referencing a different registration policy',async()=>{
  const f=liveFixture();f.reviewPacket.registration_policy_sha256='0'.repeat(64);f.refreshReview();
  await assert.rejects(runMerge(f),{message:'INDEPENDENT_REVIEW_PACKET_INVALID'});
});
test('merge gate rejects an otherwise proven resume referencing a different current policy',async()=>{
  const f=liveFixture(),{resume,packet}=addSafeResume(f),P=require('./grace-reviewer-publisher.cjs');
  packet.registration_policy_sha256='0'.repeat(64);const raw=Buffer.from(P.encode(packet));
  resume.body='/grace-reviewer resume digest='+P.hash(raw)+' packet='+raw.toString('base64url');
  await assert.rejects(runMerge(f),{message:'INDEPENDENT_RESUME_POLICY_INVALID'});
});
test('merge gate rejects a real exact APPROVED review when post-revoke publication detects scope drift and fails',async()=>{
  const f=liveFixture();f.publisherRun.conclusion='failure';f.publisherJobs.jobs[1].conclusion='failure';
  assert.equal(f.review.state,'APPROVED');
  await assert.rejects(runMerge(f),{message:'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'});
});
