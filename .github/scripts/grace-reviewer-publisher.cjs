'use strict';

// Dedicated Grace Reviewer publisher. This code must only run from trusted main.
// No code, executable or workflow from the reviewed PR is ever loaded here.
const fs = require('node:fs');
const crypto = require('node:crypto');
const { constants: C, GateError } = require('./grace-approval-gate.cjs');
const { checkAuthenticChecks, validateMainRules, constants: M } = require('./grace-merge-gate.cjs');

const REPO = 'jlee-ax/jupyter-live-mcp';
const ROOT = '/repos/' + REPO;
const RID = 1412646681;
const OWNER = 'jlee-ax';
const OWNER_ID = 298689536;
const APP_ID = 6380609;
const APP_SLUG = 'grace-reviewer';
// Observed owner-approved exact installation and separate reviewer actor.
const INSTALLATION_ID = 197035607;
const BOT_ID = 373222178;
const BOT_LOGIN = APP_SLUG + '[bot]';
// Explicit versioned owner-governed registration policy. The recorded UI
// observation is historical intent, not a current machine-verifiable claim.
const PERMISSIONS = Object.freeze({ contents:'read', pull_requests:'write', metadata:'read' });
const MEMBERSHIP_PERMISSIONS = Object.freeze({metadata:'read'});
const POLICY_REPOSITORIES = Object.freeze([
  Object.freeze({id:RID,full_name:REPO}),
  Object.freeze({id:1428589405,full_name:'jlee-ax/codex-memory-agent'}),
  Object.freeze({id:1452998752,full_name:'jlee-ax/AI-Olympiad'})
]);
const REGISTRATION_POLICY = Object.freeze({schema:1,epoch:1,observed_at:'2026-12-25T13:48:00Z',
  app_id:APP_ID,app_slug:APP_SLUG,owner_id:OWNER_ID,owner_login:OWNER,
  installation_id:INSTALLATION_ID,bot_id:BOT_ID,visibility:'private',webhook_active:false,
  oauth_on_install:false,device_flow_enabled:false,repository_selection:'selected',
  repository_permissions:PERMISSIONS,repositories:POLICY_REPOSITORIES});
const MEMBERSHIP_REPOSITORIES = '/installation/repositories?per_page=100';
const MEMBERSHIP_AMBIGUOUS=Symbol('ambiguous-membership-mint');
const TOKEN_MAX_AGE=65*60*1000;
const APP_INSTALLATIONS = '/app/installations?per_page=100&page=1';
const PUBLIC_CONTROL = '/apps/github-actions';
const PUBLIC_LOOKUP = '/apps/'+APP_SLUG;
const REVIEW_WORKFLOW_ID = 467087077;
const REVIEW_WORKFLOW_PATH = '.github/workflows/grace-reviewer-live.yml';
const PROOF_TTL = 2 * 60 * 1000;
const MODE = { APPROVE: 'APPROVED', REQUEST_CHANGES: 'CHANGES_REQUESTED' };
const TTL = 15 * 60 * 1000;
const REVIEW_TTL = 24 * 60 * 60 * 1000;
const SHA = /^[a-f0-9]{40}$/;
const DIGEST = /^[a-f0-9]{64}$/;
const NONCE = /^[a-f0-9]{32}$/;
const PACKET_KEYS = ['schema','repo','pr','head','base','tree','reviewer','mode','verdict',
  'reviewed_at','evidence_sha256','findings','body','workflow_runs','nonce','registration_policy_sha256'];
const COMMAND = /^\/grace-reviewer publish digest=([a-f0-9]{64}) packet=([A-Za-z0-9_-]{1,20000})$/;
const RESUME = /^\/grace-reviewer resume digest=([a-f0-9]{64}) packet=([A-Za-z0-9_-]{1,4000})$/;
const RESUME_KEYS=['schema','repo','pr','original_comment','original_digest','prior_run','nonce','registration_policy_sha256'];
const LEGACY_RESUME_KEYS=RESUME_KEYS.map(k=>k==='registration_policy_sha256'?'registration':k);
const SAFE_TEXT = text => typeof text === 'string' && !/[\x00-\x08\x0b-\x1f\x7f]/.test(text) &&
  !/-----BEGIN [A-Z ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{24,}|\bgithub_pat_[A-Za-z0-9_]{24,}|\bghs_[0-9]{1,20}_[A-Za-z0-9_.-]{20,}/.test(text);
class ReviewError extends Error {
  constructor(code,diagnostic){super(code);if(diagnostic)this.diagnostic=diagnostic;}
}
const wrap=(code,error)=>new ReviewError(code,error instanceof ReviewError?error.diagnostic:undefined);
function requireReview(ok, code) { if (!ok) throw new ReviewError(code); }
const id = n => Number.isSafeInteger(n) && n > 0;
const exact = (obj, fields) => obj && typeof obj === 'object' && !Array.isArray(obj) &&
  Object.keys(obj).sort().join(',') === [...fields].sort().join(',');
const hex = (s, re) => typeof s === 'string' && re.test(s);
function canonical(obj) {
  if (Array.isArray(obj)) return obj.map(canonical);
  if (obj && typeof obj === 'object') {
    return Object.fromEntries(Object.keys(obj).sort().map(k => [k, canonical(obj[k])]));
  }
  return obj;
}
const encode = obj => JSON.stringify(canonical(obj));
const hash = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
const REGISTRATION_POLICY_SHA256=hash(Buffer.from(encode(REGISTRATION_POLICY),'utf8'));
function requirePolicyReference(p){
  requireReview(hex(p?.registration_policy_sha256,DIGEST)&&
    p.registration_policy_sha256===REGISTRATION_POLICY_SHA256,'REGISTRATION_POLICY_CONFLICT');
}
function sameMembershipPermissions(p){return exact(p,['metadata'])&&p.metadata==='read';}
function opaqueToken(t){return typeof t==='string'&&t.length>0&&t.length<=4096&&/^[!-~]+$/.test(t);}
function samePermissions(p) {
  return exact(p, Object.keys(PERMISSIONS)) && Object.keys(PERMISSIONS).every(k => p[k] === PERMISSIONS[k]);
}
function validatePacket(p, commandTimestamp, now) {
  requireReview(exact(p, PACKET_KEYS) && p.schema === 3 && p.repo === REPO && id(p.pr) &&
    hex(p.head,SHA) && hex(p.base,SHA) && p.head !== p.base && hex(p.tree,SHA) &&
    p.reviewer === 'gpt-6.2-astra-ultra' && ['routine','setup'].includes(p.mode) &&
    Object.hasOwn(MODE,p.verdict) && hex(p.evidence_sha256,DIGEST) && hex(p.nonce,NONCE),
  'PACKET_FIELDS_OR_IDENTITY');
  // The owner dispatch references the immutable reviewed registration policy;
  // it does not assert that a fresh security-settings UI was inspected.
  requirePolicyReference(p);
  const stamp = Date.parse(p.reviewed_at);
  requireReview(typeof p.reviewed_at === 'string' && Number.isFinite(stamp) &&
    new Date(stamp).toISOString() === p.reviewed_at &&
    stamp <= commandTimestamp && stamp <= now && now - stamp <= REVIEW_TTL, 'REVIEW_STALE_OR_FUTURE');
  requireReview(SAFE_TEXT(p.body) && Buffer.byteLength(p.body) >= 20 &&
    Buffer.byteLength(p.body) <= 8192 && Array.isArray(p.findings) && p.findings.length <= 12 &&
    p.findings.every(x=> SAFE_TEXT(x) && Buffer.byteLength(x) >= 10 && Buffer.byteLength(x) <= 1024),
  'REVIEW_TEXT_INVALID');
  requireReview(p.verdict === 'APPROVE' ? p.findings.length === 0 : p.findings.length > 0,
    'VERDICT_BLOCKER_CONFLICT');
  requireReview(exact(p.workflow_runs,['ci','validator']) &&
    (p.verdict === 'APPROVE' ? id(p.workflow_runs.ci) && id(p.workflow_runs.validator) :
      p.workflow_runs.ci === null && p.workflow_runs.validator === null), 'RUN_IDS_INVALID');
}
function decodeCommand(body,pattern) {
  const m = typeof body === 'string' && body.match(pattern);
  requireReview(m && m[0] === body, 'COMMAND_INVALID');
  const raw = Buffer.from(m[2], 'base64url');
  requireReview(raw.toString('base64url') === m[2] && hash(raw) === m[1] &&
    Buffer.byteLength(raw) <= 15000, 'COMMAND_DIGEST_INVALID');
  let p;
  try { p = JSON.parse(raw.toString('utf8')); } catch { throw new ReviewError('PACKET_JSON_INVALID'); }
  // Reject duplicate keys (JSON parse would collapse them), noncanonical text,
  // non-UTF8 replacement, and alternate normalization/spaces/keys/ordering.
  requireReview(Buffer.from(encode(p),'utf8').equals(raw), 'PACKET_NOT_CANONICAL');
  return { object:p, digest:m[1] };
}
function parse(body,createdAt,now){
  const d=decodeCommand(body,COMMAND);validatePacket(d.object,githubStamp(createdAt),now);
  return {...d.object,digest:d.digest};
}
// Legacy/cross-policy canonical resume packets remain evidence of previous
// authorization attempts. They must never be executed under a new policy.
function parseHistoricalResume(body){
  const d=decodeCommand(body,RESUME),p=d.object;
  requireReview(((p?.schema===2&&exact(p,RESUME_KEYS)&&hex(p.registration_policy_sha256,DIGEST))||
    (p?.schema===1&&exact(p,LEGACY_RESUME_KEYS)&&p.registration&&typeof p.registration==='object'&&!Array.isArray(p.registration)))&&
    p.repo===REPO&&id(p.pr)&&id(p.original_comment)&&hex(p.original_digest,DIGEST)&&id(p.prior_run)&&hex(p.nonce,NONCE),
    'RESUME_FIELDS_OR_IDENTITY');
  return {...p,digest:d.digest};
}
function parseResume(body){
  const p=parseHistoricalResume(body);
  requireReview(p.schema===2,'RESUME_FIELDS_OR_IDENTITY');
  requirePolicyReference(p);
  return p;
}
function owner(u) { return u?.id === OWNER_ID && u.login === OWNER; }
function githubStamp(s){
  if(typeof s!=='string'||!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$/.test(s))return NaN;
  const t=Date.parse(s),canonical=s.length===20?s.slice(0,-1)+'.000Z':s;
  return Number.isFinite(t)&&new Date(t).toISOString()===canonical?t:NaN;
}
function fresh(c, now, maxAge=TTL) {
  const t=githubStamp(c?.created_at);
  requireReview(Number.isFinite(t) && t <= now && now - t <= maxAge, 'COMMAND_EXPIRED');
  requireReview(owner(c.user) && c.author_association === 'OWNER' && id(c.id) &&
    c.updated_at === c.created_at, 'COMMAND_NOT_OWNER_OR_EDITED');
}
function eventContext(env,event,now) {
  requireReview(env.GITHUB_EVENT_NAME === 'issue_comment' && event?.action === 'created' &&
    env.GITHUB_REPOSITORY === REPO && env.GITHUB_REPOSITORY_ID === String(RID) &&
    env.GITHUB_REF === 'refs/heads/main' && hex(env.GITHUB_SHA,SHA) &&
    env.GITHUB_RUN_ATTEMPT === '1' && env.GITHUB_ACTOR === OWNER &&
    env.GITHUB_ACTOR_ID === String(OWNER_ID) && owner(event.sender) &&
    event.repository?.id === RID && event.repository.full_name === REPO &&
    owner(event.repository.owner) && event.repository.default_branch === 'main' &&
    event.issue?.pull_request && id(event.issue.number) && id(event.issue.id),
    'EVENT_OWNER_REPO_OR_REF');
  fresh(event.comment,now);
}
function eventTuple(env,event,p){
  requireReview(event.issue.number === p.pr &&
    event.issue.pull_request.url === 'https://api.github.com'+ROOT+'/pulls/'+p.pr &&
    event.comment.issue_url === 'https://api.github.com'+ROOT+'/issues/'+p.pr &&
    env.GITHUB_SHA === p.base,'EVENT_TUPLE_CONFLICT');
}
function verifyComment(c,event,p,now,context) {
  fresh(c,now);
  const orig=event.comment;
  requireReview(c.id === orig.id && c.body === orig.body && c.created_at === orig.created_at &&
    c.updated_at === orig.updated_at && c.issue_url === orig.issue_url &&
    (context.recovery?parseResume(c.body).digest===context.recovery.digest:
      parse(c.body,c.created_at,now).digest===p.digest), 'COMMAND_CHANGED');
}
// No new network read: the exact immutable current/original comments and
// decision were already verified by preflight. Revalidate their time windows
// synchronously after awaited work, at each privileged boundary.
function requireFreshContext(env,event,context,now){
  eventContext(env,event,now);
  const {p,recovery,original}=context;
  if(!recovery){
    const current=parse(event.comment.body,event.comment.created_at,now);
    requireReview(current.digest===p.digest,'COMMAND_CHANGED');
  }else{
    const current=parseResume(event.comment.body);
    requireReview(current.digest===recovery.digest&&current.original_digest===p.digest&&
      original.id===current.original_comment&&original.issue_url===issueURL(p.pr),
      'RESUME_ORIGINAL_DECISION_CONFLICT');
    fresh(original,now,REVIEW_TTL);
    const decision=parse(original.body,original.created_at,now);
    requireReview(decision.digest===p.digest,'RESUME_ORIGINAL_DECISION_CONFLICT');
  }
  eventTuple(env,event,p);
}
function issueURL(pr){return 'https://api.github.com'+ROOT+'/issues/'+pr;}
async function readOriginal(read,recovery,p,now){
  const c=await read('/issues/comments/'+recovery.original_comment);
  fresh(c,now,REVIEW_TTL);
  requireReview(c.id===recovery.original_comment&&c.issue_url===issueURL(recovery.pr),
    'RESUME_ORIGINAL_COMMENT_CONFLICT');
  const original=parse(c.body,c.created_at,now);
  requireReview(original.digest===recovery.original_digest&&original.pr===recovery.pr&&
    (!p||original.digest===p.digest),'RESUME_ORIGINAL_DECISION_CONFLICT');
  return {c,p:original};
}
const runTitle=(pr,comment)=>'Grace reviewer PR '+pr+' comment '+comment;
const runMatches=(run,runId,p,comment)=>run?.id===runId&&run.workflow_id===REVIEW_WORKFLOW_ID&&
  run.path===REVIEW_WORKFLOW_PATH&&run.display_title===runTitle(p.pr,comment)&&
  run.event==='issue_comment'&&run.head_sha===p.base&&run.head_branch==='main'&&
  run.repository?.id===RID&&run.head_repository?.id===RID&&owner(run.actor)&&owner(run.triggering_actor)&&
  run.run_attempt===1;
async function completeRunHistory(read,p){
  const history=await read('/actions/workflows/'+REVIEW_WORKFLOW_ID+'/runs?event=issue_comment&head_sha='+p.base+'&per_page=100&page=1');
  requireReview(Array.isArray(history?.workflow_runs)&&history.total_count===history.workflow_runs.length&&
    history.total_count<100,'REVIEWER_RUN_HISTORY_INCOMPLETE');
  return history.workflow_runs;
}
async function verifyCurrentRun(read,env,event,p,now){
  // Concurrency alone is not idempotence: distinct run IDs for one immutable
  // comment could be delivered serially, with an earlier review still hidden.
  const raw=env.GITHUB_RUN_ID,runId=Number(raw);
  requireReview(typeof raw==='string'&&/^[1-9]\d{0,15}$/.test(raw)&&id(runId)&&env.GITHUB_RUN_ATTEMPT==='1',
    'CURRENT_RUN_ID_INVALID');
  const run=await read('/actions/runs/'+runId);
  const began=githubStamp(run?.run_started_at),created=githubStamp(event.comment.created_at);
  requireReview(runMatches(run,runId,p,event.comment.id)&&run.status==='in_progress'&&run.conclusion===null&&
    Number.isFinite(began)&&created<=began&&began<=now,'CURRENT_RUN_IDENTITY_UNPROVEN');
  const history=await completeRunHistory(read,p);
  const matches=history.filter(r=>r.display_title===runTitle(p.pr,event.comment.id));
  requireReview(matches.length===1&&runMatches(matches[0],runId,p,event.comment.id)&&
    matches[0].status==='in_progress'&&matches[0].conclusion===null,'CURRENT_RUN_NOT_UNIQUE');
}
async function verifyPriorNeverPublished(read,recovery,original,event,p){
  // Require an actual failed protected run bound by trusted workflow run-name
  // to this original immutable owner comment. A started/uncertain publisher,
  // legacy run without a bound title, rerun, or missing evidence is never eligible.
  const run=await read('/actions/runs/'+recovery.prior_run);
  const began=githubStamp(run?.run_started_at),created=githubStamp(original.created_at),end=githubStamp(run?.updated_at),
    resumed=githubStamp(event.comment.created_at);
  requireReview(runMatches(run,recovery.prior_run,p,original.id)&&run.status==='completed'&&run.conclusion==='failure'&&
    Number.isFinite(began)&&Number.isFinite(end)&&created<=began&&began<=end&&end<=resumed,
    'RESUME_PRIOR_RUN_NOT_PROVEN');
  // The exact comment should have generated one workflow run, not several
  // different run IDs through duplicated delivery. Prove complete first-page
  // history from this workflow/event/main tuple before accepting a prior run.
  const history=await completeRunHistory(read,p);
  const matches=history.filter(r=>r.display_title===runTitle(p.pr,original.id));
  requireReview(matches.length===1&&runMatches(matches[0],run.id,p,original.id)&&
    matches[0].status==='completed'&&matches[0].conclusion==='failure','RESUME_PRIOR_RUN_NOT_UNIQUE');
  const result=await read('/actions/runs/'+recovery.prior_run+'/attempts/1/jobs?per_page=100');
  requireReview(result?.total_count===2&&Array.isArray(result.jobs)&&result.jobs.length===2,
    'RESUME_PRIOR_JOBS_INCOMPLETE');
  const pre=result.jobs.find(j=>j.name==='preflight'),pub=result.jobs.find(j=>j.name==='publish');
  requireReview(pre&&pub&&pre.id!==pub.id&&[pre,pub].every(j=>id(j.id)&&j.run_id===run.id&&
    j.run_attempt===1&&j.head_sha===p.base&&j.status==='completed')&&pre.conclusion==='failure'&&
    pub.conclusion==='skipped'&&Array.isArray(pub.steps)&&pub.steps.length===0&&
    (pub.runner_id===null||pub.runner_id===0)&&(pub.runner_name===null||pub.runner_name===''),
    'RESUME_PUBLISHER_MAY_HAVE_STARTED');
}
async function eventPacket(env,event,now,read){
  eventContext(env,event,now);
  requireReview(typeof event.comment.body==='string','COMMAND_INVALID');
  if(!event.comment.body.startsWith('/grace-reviewer resume ')){
    const p=parse(event.comment.body,event.comment.created_at,now);eventTuple(env,event,p);
    return {p,recovery:null,original:null};
  }
  const recovery=parseResume(event.comment.body);
  const {c:original,p}=await readOriginal(read,recovery,null,now);
  requireReview(original.id!==event.comment.id&&Date.parse(original.created_at)<Date.parse(event.comment.created_at)&&
    recovery.nonce!==p.nonce,'RESUME_AUTHORIZATION_CONFLICT');
  eventTuple(env,event,p);
  await verifyPriorNeverPublished(read,recovery,original,event,p);
  return {p,recovery,original};
}
function verifyPR(pr,p,config) {
  const author=pr?.user;
  const authorOK=p.mode==='routine'
    ? author?.id === M.BOT.id && author.login === M.BOT.login &&
      /^grace\/candidate-[a-f0-9]{32}$/.test(pr?.head?.ref ?? '')
    : owner(author);
  requireReview(pr?.number === p.pr && id(pr.id) && pr.state === 'open' && pr.merged === false &&
    authorOK && author?.login !== BOT_LOGIN && (!config || author.id !== config.botId) &&
    pr.head?.repo?.id === RID && pr.base?.repo?.id === RID && pr.head.sha === p.head &&
    pr.base.sha === p.base && pr.base.ref === 'main' && pr.head.ref !== 'main',
    'PR_TUPLE_OR_AUTHOR');
  if (p.verdict === 'APPROVE')
    requireReview(pr.mergeable === true && hex(pr.merge_commit_sha,SHA),'PR_MERGE_TREE_UNAVAILABLE');
}
function verifyBranch(branch,p) {
  requireReview(branch?.name === 'main' && branch.protected === true &&
    branch.commit?.sha === p.base,'MAIN_CHANGED_OR_UNPROTECTED');
}
function verifyCommit(commit,p) {
  requireReview(commit?.sha === p.head && commit.tree?.sha === p.tree &&
    Array.isArray(commit.parents) && commit.parents.length === 1 && commit.parents[0].sha === p.base,
    'HEAD_TREE_OR_PARENT');
}
function verifySynthetic(commit,pr,p) {
  requireReview(commit?.sha === pr.merge_commit_sha && commit.tree?.sha === p.tree &&
    Array.isArray(commit.parents) && commit.parents.length === 2 &&
    commit.parents[0].sha === p.base && commit.parents[1].sha === p.head,
    'TESTED_MERGE_TREE_CONFLICT');
}
function chooseRun(result,pr,p,wid,path,expectedId) {
  requireReview(Array.isArray(result?.workflow_runs) && result.total_count === result.workflow_runs.length &&
    result.total_count <= 100, 'CI_LIST_INCOMPLETE');
  const matches=result.workflow_runs.filter(r=>r.workflow_id===wid);
  requireReview(matches.length>0 && matches.every(r=>id(r.id)&&id(r.run_number)&&id(r.run_attempt)),
    'CI_RUN_MISSING_OR_INVALID');
  matches.sort((a,b)=>b.run_number-a.run_number);
  const r=matches[0];
  requireReview((matches.length===1 || r.run_number>matches[1].run_number) &&
    r.id===expectedId && r.repository?.id===RID && r.head_repository?.id===RID &&
    r.path===path && r.head_sha===p.head && r.event==='pull_request' && r.status==='completed' &&
    r.conclusion==='success' && id(r.check_suite_id) && Array.isArray(r.pull_requests) &&
    r.pull_requests.length===1,'CI_RUN_NOT_EXACT_SUCCESS');
  const t=r.pull_requests[0];
  requireReview(t.number===p.pr && t.id===pr.id && t.head?.repo?.id===RID && t.base?.repo?.id===RID &&
    t.head.sha===p.head && t.base.sha===p.base && t.head.ref===pr.head.ref && t.base.ref==='main',
    'CI_RUN_TUPLE_CONFLICT');
  return r;
}
function verifyJobs(result,run,p,names,steps) {
  requireReview(result?.total_count===names.length && Array.isArray(result.jobs) &&
    result.jobs.length===names.length,'CI_JOB_MATRIX');
  return names.map(name=>{
    const matches=result.jobs.filter(j=>j.name===name);
    requireReview(matches.length===1,'CI_JOB_DUPLICATE');
    const j=matches[0];
    requireReview(id(j.id)&&j.head_sha===p.head&&j.run_id===run.id&&j.run_attempt===run.run_attempt&&
      j.status==='completed'&&j.conclusion==='success'&&Array.isArray(j.steps),'CI_JOB_FAILED');
    const required=Array.isArray(steps)?steps:steps[name];
    requireReview(Array.isArray(required)&&required.length>0,'CI_STEP_POLICY_MISSING');
    for(const step of required){
      const matched=j.steps.filter(s=>s.name===step);
      requireReview(matched.length===1&&matched[0].status==='completed'&&matched[0].conclusion==='success',
        'CI_REQUIRED_STEP_FAILED_OR_SKIPPED');
    }
    return j;
  });
}
async function verifyCI(read,p,pr) {
  for(const ref of [p.base,p.head]) {
    // Reviewed trusted base, not candidate's policy. This setup deliberately
    // does not change CI workflow, pyproject, lockfile or integration requirements.
    for(const [path,blob] of Object.entries(C.PROTECTED_BLOBS)){
      const entry=await read('/contents/'+path+'?ref='+ref);
      requireReview(entry?.type==='file' && entry.sha===blob,'CI_DEFINITION_OR_LOCK_CHANGED');
    }
  }
  const checkWorkflow=async(wid,path,name)=>{
    const w=await read('/actions/workflows/'+wid);
    requireReview(w?.id===wid&&w.path===path&&w.name===name&&w.state==='active','WORKFLOW_IDENTITY');
  };
  await checkWorkflow(C.CI_ID,C.CI_PATH,'CI');
  await checkWorkflow(C.VALIDATOR_ID,C.VALIDATOR_PATH,'Grace maintainer validator tests');
  const runsPath='/actions/runs?event=pull_request&head_sha='+p.head+'&per_page=100';
  const choose=results=>[
    chooseRun(results,pr,p,C.CI_ID,C.CI_PATH,p.workflow_runs.ci),
    chooseRun(results,pr,p,C.VALIDATOR_ID,C.VALIDATOR_PATH,p.workflow_runs.validator)
  ];
  const initial=choose(await read(runsPath));
  const groups=[];
  for(const [index,r] of initial.entries()){
    const result=await read('/actions/runs/'+r.id+'/attempts/'+r.run_attempt+'/jobs?per_page=100');
    groups.push({run:r,jobs:verifyJobs(result,r,p,index===0?C.JOBS:C.VALIDATOR_JOBS,
      index===0?C.STEPS:C.VALIDATOR_STEPS)});
  }
  await checkAuthenticChecks(read,p,groups);
  const last=choose(await read(runsPath));
  requireReview(last.every((r,i)=>r.id===initial[i].id&&r.run_attempt===initial[i].run_attempt),
    'CI_CHANGED_DURING_REVIEW');
  await checkAuthenticChecks(read,p,groups);
}
function configFromEnv() {
  // Deliberately fixed, not operator-supplied mutable environment variables.
  return { installationId:INSTALLATION_ID, botId:BOT_ID };
}
async function verifyDispatchHistory(read,event,p,context) {
  // New owner dispatch cannot blindly repeat an earlier issue comment for the
  // same head, even if a previous POST's response was lost. A different head
  // requires a new review nonce. Refuse incomplete history rather than guess.
  const comments=await read('/issues/'+p.pr+'/comments?per_page=100&page=1');
  requireReview(Array.isArray(comments)&&comments.length<100&&
    comments.filter(c=>c?.id===event.comment.id&&c.body===event.comment.body).length===1,
    'DISPATCH_HISTORY_INCOMPLETE');
  if(context.recovery)requireReview(comments.filter(c=>c.id===context.original.id&&c.body===context.original.body&&
    c.created_at===context.original.created_at&&c.updated_at===context.original.updated_at).length===1,
    'RESUME_ORIGINAL_HISTORY_INCOMPLETE');
  for(const c of comments){
    if(c.id===event.comment.id||!owner(c.user)||typeof c.body!=='string')continue;
    if(context.recovery&&c.id===context.original.id)continue;
    if(c.body.startsWith('/grace-reviewer resume ')){
      let prior;try{prior=parseHistoricalResume(c.body);}catch{if(context.recovery)throw new ReviewError('RESUME_HISTORY_UNCERTAIN');continue;}
      requireReview(prior.original_digest!==p.digest&&(!context.recovery||
        (prior.original_comment!==context.original.id&&prior.nonce!==context.recovery.nonce)),
        'EARLIER_RESUME_DO_NOT_REPEAT');
      continue;
    }
    const m=c.body.match(COMMAND);
    if(!m||m[0]!==c.body)continue;
    let prior;
    try {
      const raw=Buffer.from(m[2],'base64url');
      if(hash(raw)!==m[1]||raw.toString('base64url')!==m[2])continue;
      prior=JSON.parse(raw.toString('utf8'));
      if(!Buffer.from(encode(prior)).equals(raw))continue;
    }catch{continue;}
    if(prior?.repo===REPO&&prior.pr===p.pr)
      requireReview(prior.nonce!==p.nonce&&prior.head!==p.head,'EARLIER_DISPATCH_DO_NOT_REPEAT');
  }
}
async function preflightContext({env,event,get,now=Date.now,config=configFromEnv(),confirmedReviewId=null}) {
  const read=path=>get(ROOT+path);
  const context=await eventPacket(env,event,now(),read),p=context.p;
  const readComment=async()=>{
    verifyComment(await read('/issues/comments/'+event.comment.id),event,p,now(),context);
    if(context.recovery){
      const {c}=await readOriginal(read,context.recovery,p,now());
      requireReview(c.body===context.original.body&&c.created_at===context.original.created_at&&
        c.updated_at===context.original.updated_at,'RESUME_ORIGINAL_CHANGED');
    }
  };
  const core=async()=>{
    const pr=await read('/pulls/'+p.pr);
    verifyPR(pr,p,config);
    verifyBranch(await read('/branches/main'),p);
    verifyCommit(await read('/git/commits/'+p.head),p);
    if(p.verdict==='APPROVE')verifySynthetic(await read('/git/commits/'+pr.merge_commit_sha),pr,p);
    return pr;
  };
  await readComment();
  await verifyDispatchHistory(read,event,p,context);
  const pr=await core();
  if(p.verdict==='APPROVE'){
    await validateMainRules(get);
    await verifyCI(read,p,pr);
    await validateMainRules(get);
  }
  const last=await core();
  requireReview(last.id===pr.id&&last.head.ref===pr.head.ref&&
    (p.verdict!=='APPROVE'||last.merge_commit_sha===pr.merge_commit_sha),'PR_CHANGED_DURING_REVIEW');
  await readComment();
  await verifyDispatchHistory(read,event,p,context);
  if(context.recovery){
    // No prior exact review is allowed on the resume path, even if it matches.
    const v=await verifiedHistory(get,p,config);
    requireReview(confirmedReviewId===null?v===null:v?.id===confirmedReviewId,'RESUME_ALREADY_REVIEWED');
    await verifyPriorNeverPublished(read,context.recovery,context.original,event,p);
  }
  await verifyCurrentRun(read,env,event,p,now());
  requireFreshContext(env,event,context,now());
  return context;
}
async function preflight(options){return (await preflightContext(options)).p;}
const body=p=>[
  'Independent release-candidate review — GPT-6.2 Astra Ultra.',
  'Head: '+p.head,'Base: '+p.base,'Tree: '+p.tree,
  'Independent evidence SHA-256: '+p.evidence_sha256,
  '',p.body,
  ...(p.findings.length?['','Blocking findings:',...p.findings.map(x=>'- '+x)]:[]),
  '',"This technical review is not the owner's authorization to merge.",
  'Review decision digest: '+p.digest,'Review nonce: '+p.nonce
].join('\n');
function sameReview(r,p,config) {
  return id(r?.id)&&r.commit_id===p.head&&r.state===MODE[p.verdict]&&r.body===body(p)&&
    r.user?.id===config.botId&&r.user.login===BOT_LOGIN&&r.user.type==='Bot'&&
    Number.isFinite(githubStamp(r.submitted_at));
}
function jwtForKey(key, now) {
  const t=Math.floor(now/1000), enc=x=>Buffer.from(JSON.stringify(x)).toString('base64url');
  const message=enc({alg:'RS256',typ:'JWT'})+'.'+enc({iat:t-60,exp:t+540,iss:String(APP_ID)});
  requireReview(typeof key==='string'&&key.length>0,'REVIEWER_PRIVATE_KEY_MISSING');
  try{const privateKey=crypto.createPrivateKey(key);
    requireReview(privateKey.asymmetricKeyType==='rsa'&&privateKey.asymmetricKeyDetails?.modulusLength>=2048,'REVIEWER_KEY_INVALID');
    return message+'.'+crypto.sign('RSA-SHA256',Buffer.from(message),privateKey).toString('base64url');}
  catch{throw new ReviewError('REVIEWER_KEY_INVALID');}
}
function routeClass(method,path){
  if(path===PUBLIC_CONTROL)return 'PUBLIC_CONTROL';if(path===PUBLIC_LOOKUP)return 'PUBLIC_LOOKUP';
  if(path==='/app')return 'APP_IDENTITY';if(path===APP_INSTALLATIONS)return 'APP_INSTALLATIONS';
  if(path==='/app/installations/'+INSTALLATION_ID)return 'APP_INSTALLATION';
  if(path==='/app/installations/'+INSTALLATION_ID+'/access_tokens')return 'TOKEN_MINT';
  if(path==='/installation/repositories?per_page=100')return 'TOKEN_REPOSITORIES';
  if(path==='/installation/token')return 'TOKEN_REVOKE';
  if(method==='POST')return 'REVIEW_POST';
  const sub=path.slice(ROOT.length);
  for(const [pattern,name] of [
    [/^\/issues\/comments\//,'OWNER_COMMENT'],[/^\/issues\/\d+\/comments\?/,'COMMENT_HISTORY'],
    [/^\/pulls\/\d+\/reviews\//,'REVIEW_READBACK'],[/^\/pulls\/\d+\/reviews/,'REVIEW_HISTORY'],
    [/^\/pulls\//,'PULL_REQUEST'],[/^\/branches\//,'MAIN_BRANCH'],[/^\/git\/commits\//,'COMMIT_TREE'],
    [/^\/contents\//,'PROTECTED_CONTENT'],[/^\/actions\/workflows\/\d+\/runs\?/,'REVIEWER_RUN_HISTORY'],[/^\/actions\/workflows\//,'WORKFLOW_IDENTITY'],
    [/^\/actions\/runs\/\d+\/attempts\//,'RUN_JOBS'],[/^\/actions\/runs\//,'REVIEWER_RUN_IDENTITY'],
    [/^\/actions\/runs\?/,'CI_RUN_LIST'],[/^\/commits\/[^/]+\/check-runs\?/,'CHECK_RUNS'],
    [/^\/rules\/branches\//,'EFFECTIVE_RULES'],[/^\/rulesets/,'RULESET']
  ])if(pattern.test(sub))return name;
  return 'REPOSITORY_READ';
}
function rateNumber(headers,name,max){
  const value=headers.get(name);
  if(typeof value!=='string'||!/^\d{1,12}$/.test(value))return null;
  const n=Number(value);return Number.isSafeInteger(n)&&n<=max?n:null;
}
function diagnostic(method,path,status,headers){
  const route=routeClass(method,path);
  const remaining=headers?rateNumber(headers,'x-ratelimit-remaining',100000000):null,
    reset=headers?rateNumber(headers,'x-ratelimit-reset',9999999999):null,
    retryAfter=headers?rateNumber(headers,'retry-after',86400):null,
    limit=headers?rateNumber(headers,'x-ratelimit-limit',100000000):null;
  const throttle=(status===403||status===429)&&(remaining===0||retryAfter!==null);
  return {route,status,rateLimited:throttle,rateLimit:limit,remaining,reset,retryAfter};
}
// Inspect keys in a JSON document already validated by JSON.parse. Decoding
// key strings catches escape-equivalent duplicates; never regex across JSON
// strings. Limit nested depth and body bytes separately; an uninspectable mint
// is uncertain, not authorization to invent a token.
function inspectMembershipKeys(text){
  let i=0,duplicate=false,duplicateToken=false;
  const ws=()=>{while(i<text.length&&/[ \t\r\n]/.test(text[i]))i++;};
  function string(){
    const start=i++;
    while(i<text.length){const ch=text[i++];if(ch==='\\'){i++;continue;}
      if(ch==='"')return JSON.parse(text.slice(start,i));}
    throw new ReviewError('MEMBERSHIP_JSON_UNINSPECTABLE');
  }
  function value(depth){
    requireReview(depth<=64,'MEMBERSHIP_JSON_UNINSPECTABLE');ws();
    const ch=text[i];
    if(ch==='{'){
      i++;ws();const keys=new Set();
      if(text[i]==='}'){i++;return;}
      for(;;){
        requireReview(text[i]==='"','MEMBERSHIP_JSON_UNINSPECTABLE');
        const key=string();
        if(keys.has(key)){duplicate=true;if(depth===0&&key==='token')duplicateToken=true;}
        keys.add(key);ws();requireReview(text[i++]===':','MEMBERSHIP_JSON_UNINSPECTABLE');
        value(depth+1);ws();if(text[i]==='}'){i++;return;}
        requireReview(text[i++]===',','MEMBERSHIP_JSON_UNINSPECTABLE');ws();
      }
    }
    if(ch==='['){
      i++;ws();if(text[i]===']'){i++;return;}
      for(;;){value(depth+1);ws();if(text[i]===']'){i++;return;}
        requireReview(text[i++]===',','MEMBERSHIP_JSON_UNINSPECTABLE');}
    }
    if(ch==='"'){string();return;}
    const start=i;while(i<text.length&&!/[\t\r\n ,}\]]/.test(text[i]))i++;
    requireReview(i>start,'MEMBERSHIP_JSON_UNINSPECTABLE');
  }
  value(0);ws();requireReview(i===text.length,'MEMBERSHIP_JSON_UNINSPECTABLE');
  return {duplicate,duplicateToken};
}
function makeRequest(http=fetch,phaseProvider=()=>'UNSPECIFIED') {
  const deadline=Date.now()+4*60*1000;
  // Tokens observed from the metadata mint remain classified for this
  // process, including after revocation: no fall-through to a generic route.
  const membershipTokens=new Set(),retiredMembershipTokens=new Set();
  let membershipMintPending=false;
  return async(method,path,token,data,role)=>{
    const memberRoute=(method==='GET'&&path===MEMBERSHIP_REPOSITORIES)||
      (method==='DELETE'&&path==='/installation/token');
    const credentialDigest=opaqueToken(token)?hash(Buffer.from(token,'utf8')):null;
    const membership=membershipTokens.has(credentialDigest)||retiredMembershipTokens.has(credentialDigest)||role==='membership';
    if(role!==undefined||membership)requireReview(role==='membership'&&memberRoute&&
      membershipTokens.has(credentialDigest)&&!retiredMembershipTokens.has(credentialDigest),'MEMBERSHIP_TOKEN_ROUTE_DENIED');
    const anonymous=method==='GET'&&(path===PUBLIC_CONTROL||path===PUBLIC_LOOKUP);
    const allowedGet=method==='GET' && (
      path==='/app' || path===APP_INSTALLATIONS || path==='/app/installations/'+INSTALLATION_ID ||
      path==='/installation/repositories?per_page=100' ||
      (path.startsWith(ROOT+'/')&&!/[\\\r\n#]/.test(path)&&!path.includes('..')&&
       /^\/(?:issues\/comments\/[1-9]\d*|issues\/[1-9]\d*\/comments\?per_page=100&page=1|pulls\/[1-9]\d*(?:\/reviews(?:\/[1-9]\d*|\?per_page=100)?)?|branches\/main|git\/commits\/[a-f0-9]{40}|contents\/[A-Za-z0-9._/-]+\?ref=[a-f0-9]{40}|actions\/workflows\/[1-9]\d*|actions\/workflows\/467087077\/runs\?event=issue_comment&head_sha=[a-f0-9]{40}&per_page=100&page=1|actions\/runs\/[1-9]\d*|actions\/runs\?event=pull_request&head_sha=[a-f0-9]{40}&per_page=100|actions\/runs\/[1-9]\d*\/attempts\/[1-9]\d*\/jobs\?per_page=100|commits\/[a-f0-9]{40}\/check-runs\?filter=all&per_page=100|rules\/branches\/main\?per_page=100&page=1|rulesets\/[1-9]\d*|rulesets\?includes_parents=true&per_page=100&page=1)$/.test(path.slice(ROOT.length))));
    const allowedPost=method==='POST'&&(path==='/app/installations/'+INSTALLATION_ID+'/access_tokens'||
      new RegExp('^'+ROOT+'/pulls/[1-9][0-9]*/reviews$').test(path));
    const allowedDelete=method==='DELETE'&&path==='/installation/token';
    requireReview(anonymous||allowedGet||allowedPost||allowedDelete,'REVIEWER_ROUTE_DENIED');
    if(anonymous)requireReview(token===undefined,'PUBLIC_PROBE_CREDENTIAL_DENIED');
    else requireReview(opaqueToken(token),'API_CREDENTIAL_MISSING');
    let metadataMint=false;
    if(allowedPost){
      if(path.includes('/access_tokens')){
        metadataMint=exact(data,['permissions'])&&sameMembershipPermissions(data.permissions);
        const jupyterMint=exact(data,['repository_ids','permissions'])&&Array.isArray(data.repository_ids)&&
          data.repository_ids.length===1&&data.repository_ids[0]===RID&&samePermissions(data.permissions);
        requireReview(metadataMint||jupyterMint,'TOKEN_MINT_SCOPE_INVALID');
        requireReview(!membershipMintPending&&membershipTokens.size===0,'MEMBERSHIP_TOKEN_NOT_REVOKED');
      }else{
        requireReview(exact(data,['event','body','commit_id'])&&Object.hasOwn(MODE,data.event)&&
          hex(data.commit_id,SHA)&&typeof data.body==='string','REVIEW_POST_BODY_INVALID');
      }
    }else requireReview(data===undefined,'NON_POST_BODY_DENIED');
    requireReview(Date.now()<deadline+(allowedDelete?20000:0),'API_TIME_BUDGET_EXCEEDED');
    const phase=phaseProvider();
    const details=(status,headers)=>({phase,...diagnostic(method,path,status,headers)});
    let response;
    // A lost/malformed metadata mint response may have created a token. Do
    // not permit another mint in this transport instance while it is unknown.
    if(metadataMint)membershipMintPending=true;
    try {
      response=await http('https://api.github.com'+path,{method,redirect:'error',
        headers:{...(anonymous?{}:{Authorization:'Bearer '+token}),Accept:'application/vnd.github+json',
          'X-GitHub-Api-Version':'2022-11-28','Content-Type':'application/json'},
        ...(data!==undefined?{body:JSON.stringify(data)}:{}),signal:AbortSignal.timeout(Math.min(15000,Math.max(1,deadline+(allowedDelete?20000:0)-Date.now())))});
    }catch{throw new ReviewError('API_TRANSPORT_UNCERTAIN',details(null,null));}
    const expected=path===PUBLIC_LOOKUP?404:allowedDelete?204:allowedPost?(path.includes('/access_tokens')?201:200):200;
    if(response.status!==expected)throw new ReviewError('API_HTTP_'+response.status,
      details(response.status,response.headers));
    // Exact first page, max page size, singleton body checked by the caller.
    // A Link header means the complete-list proof does not hold; never follow it.
    if(path===APP_INSTALLATIONS)requireReview(response.headers.get('link')===null,'APP_INSTALLATION_LIST_INCOMPLETE');
    if(path.startsWith(ROOT+'/actions/workflows/'+REVIEW_WORKFLOW_ID+'/runs?'))
      requireReview(response.headers.get('link')===null,'REVIEWER_RUN_HISTORY_INCOMPLETE');
    if(path.startsWith(ROOT+'/')&&/^\/actions\/runs\/[1-9]\d*\/attempts\/[1-9]\d*\/jobs\?per_page=100$/.test(path.slice(ROOT.length)))
      requireReview(response.headers.get('link')===null,'RUN_JOBS_INCOMPLETE');
    if(path.startsWith(ROOT+'/')&&/^\/issues\/[1-9]\d*\/comments\?per_page=100&page=1$/.test(path.slice(ROOT.length)))
      requireReview(response.headers.get('link')===null,'DISPATCH_HISTORY_INCOMPLETE');
    if(path.startsWith(ROOT+'/')&&/^\/pulls\/[1-9]\d*\/reviews\?per_page=100$/.test(path.slice(ROOT.length)))
      requireReview(response.headers.get('link')===null,'REVIEW_HISTORY_INCOMPLETE');
    // Every allowlisted paginated GET is a complete-first-page proof. Keep
    // specific historical diagnostics above, and fail closed for any other
    // contradictory (even empty) Link header; never follow arbitrary pages.
    if(allowedGet&&/[?&]per_page=100(?:&|$)/.test(path))
      requireReview(response.headers.get('link')===null,'REVIEWER_LIST_INCOMPLETE_'+routeClass(method,path));
    if(allowedDelete){
      if(membershipTokens.has(credentialDigest)){membershipTokens.delete(credentialDigest);retiredMembershipTokens.add(credentialDigest);}
      return null;
    }
    if(path===PUBLIC_LOOKUP)return null;
    // Bound parser; avoid exposing API bodies or attacker-supplied diagnostics.
    try{
      const reader=response.body.getReader(), chunks=[];let size=0;
      for(;;){const {done,value}=await reader.read();if(done)break;size+=value.length;
        if(size>4*1024*1024){await reader.cancel();throw new ReviewError('API_RESPONSE_LIMIT');}
        chunks.push(Buffer.from(value));}
      const bytes=Buffer.concat(chunks);
      const membershipJson=metadataMint||(role==='membership'&&method==='GET');
      const text=membershipJson?new TextDecoder('utf-8',{fatal:true}).decode(bytes):bytes.toString('utf8');
      const value=JSON.parse(text);
      let ambiguousMint=false;
      if(membershipJson){
        const ambiguity=inspectMembershipKeys(text);
        if(ambiguity.duplicate){
          if(!metadataMint)throw new ReviewError('MEMBERSHIP_LIST_JSON_AMBIGUOUS');
          // An unambiguous known top-level token can and must be revoked
          // despite a contradictory nested authority field. Never guess if
          // the token key itself is duplicated or unsafe.
          requireReview(!ambiguity.duplicateToken&&opaqueToken(value?.token),'MEMBERSHIP_MINT_JSON_AMBIGUOUS');
          ambiguousMint=true;
        }
      }
      const issuedDigest=opaqueToken(value?.token)?hash(Buffer.from(value.token,'utf8')):null;
      if(metadataMint&&issuedDigest){
        membershipMintPending=false;retiredMembershipTokens.delete(issuedDigest);membershipTokens.add(issuedDigest);
      }else if(allowedPost&&path.endsWith('/access_tokens')&&retiredMembershipTokens.has(issuedDigest)){
        // A returned review credential equal to the former metadata token
        // is not a distinct write credential. Allow only its exact revocation.
        retiredMembershipTokens.delete(issuedDigest);membershipTokens.add(issuedDigest);
      }
      return ambiguousMint?{token:value.token,[MEMBERSHIP_AMBIGUOUS]:true}:value;
    }catch(e){if(e instanceof ReviewError)throw e;throw new ReviewError('API_JSON_INVALID');}
  };
}
async function verifiedHistory(get,p,config){
  const list=await get(ROOT+'/pulls/'+p.pr+'/reviews?per_page=100');
  requireReview(Array.isArray(list)&&list.length<100,'REVIEW_HISTORY_INCOMPLETE');
  const own=list.filter(r=>r.user?.id===config.botId||r.user?.login===BOT_LOGIN);
  requireReview(own.every(r=>r.user?.id===config.botId&&r.user.login===BOT_LOGIN&&
    r.user.type==='Bot'),'HISTORY_ACTOR_MISMATCH');
  // A nonce is single-use, including across different heads of this PR.
  requireReview(!own.some(r=>r.body?.includes('Review nonce: '+p.nonce)&&!sameReview(r,p,config)),
    'REVIEW_NONCE_REUSED');
  const sameHead=own.filter(r=>r.commit_id===p.head);
  const identical=sameHead.filter(r=>sameReview(r,p,config));
  requireReview(sameHead.length===0||(sameHead.length===1&&identical.length===1),
    'CONFLICTING_REVIEW_FOR_HEAD');
  return identical[0]??null;
}
function noEvents(events){return Array.isArray(events)&&events.length===0;}
function installationMatches(i,config){
  return i?.id===config.installationId&&i.app_id===APP_ID&&i.app_slug===APP_SLUG&&
    owner(i.account)&&i.account.type==='User'&&i.target_id===OWNER_ID&&i.target_type==='User'&&
    i.repository_selection==='selected'&&i.suspended_at===null&&i.suspended_by===null&&
    samePermissions(i.permissions)&&noEvents(i.events);
}
async function verifyPublicScope(request){
  const control=await request('GET',PUBLIC_CONTROL);
  requireReview(control?.id===M.ACTIONS_ID&&control.slug==='github-actions','PUBLIC_PROBE_CONTROL');
  requireReview(await request('GET',PUBLIC_LOOKUP)===null,'PUBLIC_PROBE_CONFLICT');
}
function publicProof(env,event,p,now){
  requireReview(typeof env.GITHUB_RUN_ID==='string'&&/^[1-9]\d{0,17}$/.test(env.GITHUB_RUN_ID),'PUBLIC_PROOF_RUN_ID');
  return {schema:1,run:env.GITHUB_RUN_ID,attempt:env.GITHUB_RUN_ATTEMPT,comment:event.comment.id,
    digest:p.digest,head:p.head,base:p.base,observed_at:new Date(now).toISOString()};
}
function proofString(proof){return Buffer.from(encode(proof)).toString('base64url');}
function verifyPublicProof(raw,env,event,p,now){
  requireReview(typeof raw==='string'&&raw.length<1500&&/^[A-Za-z0-9_-]+$/.test(raw),'PUBLIC_PROOF_INVALID');
  let proof;try{proof=JSON.parse(Buffer.from(raw,'base64url').toString('utf8'));}catch{throw new ReviewError('PUBLIC_PROOF_INVALID');}
  const expected=publicProof(env,event,p,now),observed=githubStamp(proof?.observed_at);
  expected.observed_at=proof?.observed_at;
  requireReview(proofString(proof)===raw&&encode(proof)===encode(expected)&&Number.isFinite(observed)&&
    observed<=now&&now-observed<=PROOF_TTL,'PUBLIC_PROOF_STALE_OR_CONFLICT');
}
function scopeStamp(value){
  if(!Object.hasOwn(value,'updated_at'))return null;
  const t=githubStamp(value.updated_at);
  requireReview(Number.isFinite(t),'APP_SCOPE_TIMESTAMP_INVALID');
  return t;
}
async function verifyAppScope(request,jwt,p,config){
  requirePolicyReference(p);
  // Omitted visibility and owner-only UI flags are not proven private/off by
  // this API. Keep the independent public corroboration and visible conflicts.
  const identity=await request('GET','/app',jwt);
  requireReview(identity?.id===APP_ID&&identity.slug===APP_SLUG&&owner(identity.owner)&&
    identity.owner.type==='User','APP_IDENTITY_SCOPE');
  requireReview(!Object.hasOwn(identity,'public')||identity.public===false,'APP_VISIBILITY_CONFLICT');
  requireReview(!Object.hasOwn(identity,'installations_count')||identity.installations_count===1,'APP_INSTALLATION_COUNT_SCOPE');
  requireReview(samePermissions(identity.permissions)&&noEvents(identity.events),'APP_PERMISSION_OR_EVENT_SCOPE');
  const installations=await request('GET',APP_INSTALLATIONS,jwt);
  requireReview(Array.isArray(installations)&&installations.length===1&&
    installationMatches(installations[0],config),'APP_INSTALLATION_LIST_SCOPE');
  const detail=await request('GET','/app/installations/'+config.installationId,jwt);
  requireReview(installationMatches(detail,config),'APP_INSTALLATION_SCOPE');
  const listStamp=scopeStamp(installations[0]),detailStamp=scopeStamp(detail);
  requireReview(listStamp===null||detailStamp===null||listStamp===detailStamp,'APP_SCOPE_SNAPSHOT_CONFLICT');
  // Exact required identity/permission/event/selected/active fields were all
  // validated above; optional present timestamps/flags are drift signals,
  // not a claim they cover every owner-settings change.
  return {publicPresent:Object.hasOwn(identity,'public'),countPresent:Object.hasOwn(identity,'installations_count'),
    appStamp:scopeStamp(identity),listStamp,detailStamp};
}
function verifySameScope(initial,current){
  requireReview(encode(initial)===encode(current),'APP_SCOPE_CHANGED_DURING_REVIEW');
}
function exactMembership(repos){
  return Array.isArray(repos)&&repos.length===POLICY_REPOSITORIES.length&&
    new Set(repos.map(r=>r?.id)).size===POLICY_REPOSITORIES.length&&
    POLICY_REPOSITORIES.every(expected=>repos.some(r=>r?.id===expected.id&&r.full_name===expected.full_name&&
      r.name===expected.full_name.slice(OWNER.length+1)&&owner(r.owner)&&r.owner.type==='User'));
}
// The token/list response may describe access as 'all' of the installed
// repositories. Only JWT installation list/detail may establish 'selected';
// this optional label never substitutes for exact complete membership IDs.
function descriptiveSelection(value){
  return value&&typeof value==='object'&&(!Object.hasOwn(value,'repository_selection')||
    ['all','selected'].includes(value.repository_selection));
}
function membershipClient(request,token){
  // The membership credential is only passed to these closed operations.
  return {list:()=>request('GET',MEMBERSHIP_REPOSITORIES,token,undefined,'membership'),
    revoke:()=>request('DELETE','/installation/token',token,undefined,'membership')};
}
async function proveMembership({request,jwt,path,now,reportPhase}){
  let minted;
  reportPhase('MEMBERSHIP_TOKEN_MINT_ATTEMPT');
  try{minted=await request('POST',path+'/access_tokens',jwt,{permissions:MEMBERSHIP_PERMISSIONS});}
  catch(e){throw wrap('MEMBERSHIP_MINT_UNCERTAIN_DO_NOT_REPEAT',e);}
  const token=minted?.token;
  requireReview(opaqueToken(token),'MEMBERSHIP_TOKEN_UNAVAILABLE');
  const client=membershipClient(request,token);
  try{
    reportPhase('MEMBERSHIP_TOKEN_SCOPE');
    const at=now(),expires=githubStamp(minted.expires_at);
    if(minted[MEMBERSHIP_AMBIGUOUS]||!Number.isFinite(expires)||expires>at+TOKEN_MAX_AGE)
      reportPhase('MEMBERSHIP_TOKEN_EXPIRY_UNPROVEN');
    requireReview(!minted[MEMBERSHIP_AMBIGUOUS],'MEMBERSHIP_MINT_JSON_AMBIGUOUS');
    requireReview(token!==jwt&&sameMembershipPermissions(minted.permissions)&&Number.isFinite(expires)&&expires>at&&
      expires<=at+TOKEN_MAX_AGE&&(!Object.hasOwn(minted,'repositories')||exactMembership(minted.repositories))&&
      descriptiveSelection(minted),
      'MEMBERSHIP_TOKEN_SCOPE_OR_EXPIRY');
    const result=await client.list();
    requireReview(result?.total_count===POLICY_REPOSITORIES.length&&descriptiveSelection(result)&&exactMembership(result.repositories),
      'MEMBERSHIP_REPOSITORY_SCOPE');
  }finally{
    reportPhase('MEMBERSHIP_TOKEN_REVOCATION_ATTEMPT');
    try{await client.revoke();}catch(e){throw wrap('MEMBERSHIP_REVOCATION_UNCONFIRMED_DO_NOT_REPEAT',e);}
    reportPhase('MEMBERSHIP_TOKEN_REVOKED');
  }
  // Only the digest is retained for a distinct-credential check; never log it.
  return hash(Buffer.from(token,'utf8'));
}
async function publish({env,event,get,request,keyProvider,now=Date.now,sign=jwtForKey,visibilityProof,reportPhase=()=>{}}) {
  reportPhase('NO_KEY_PREFLIGHT');
  const config=configFromEnv(env);
  const context=await preflightContext({env,event,get,now,config}),p=context.p;
  let existing=await verifiedHistory(get,p,config);
  if(existing){
    requireReview(sameReview(await get(ROOT+'/pulls/'+p.pr+'/reviews/'+existing.id),p,config),
      'EXISTING_REVIEW_READBACK_CONFLICT');
    await preflight({env,event,get,now,config});
    throw new ReviewError('EXISTING_REVIEW_READBACK_ONLY_DO_NOT_REPEAT');
  }
  // Final no-key checked immutable packet, prior history and fresh tuple.
  await preflight({env,event,get,now,config});
  // Production uses a fresh same-run proof from the trusted no-key job;
  // direct local harness invocation may actually perform both anonymous GETs.
  reportPhase('PUBLIC_VISIBILITY_PRE_MINT');
  let proof=visibilityProof;
  if(proof===undefined){
    await verifyPublicScope(request);
    proof=proofString(publicProof(env,event,p,now()));
  }
  // Capture one exact time for all checks and key use; neither the owner
  // authorization nor the independent decision can expire during prior awaits.
  const keyNow=now();
  requireFreshContext(env,event,context,keyNow);
  verifyPublicProof(proof,env,event,p,keyNow);
  // Only now touch the environment-held App key; never output it or JWT.
  reportPhase('APP_SCOPE_PRE_MINT');
  const jwt=sign(keyProvider(),keyNow);
  const initialScope=await verifyAppScope(request,jwt,p,config);
  await verifyCurrentRun(suffix=>get(ROOT+suffix),env,event,p,now());
  // Network calls may outlive any authorization/proof validity window.
  // Recheck the exact same immutable context at the mutation boundary.
  const mintNow=now();
  requireFreshContext(env,event,context,mintNow);
  verifyPublicProof(proof,env,event,p,mintNow);
  const path='/app/installations/'+config.installationId;
  // No repository filter here: it would hide an unexpected selected member.
  // The metadata-only token MUST be known revoked before any review token.
  const membershipDigest=await proveMembership({request,jwt,path,now,reportPhase});
  await preflight({env,event,get,now,config});
  verifySameScope(initialScope,await verifyAppScope(request,jwt,p,config));
  await verifyCurrentRun(suffix=>get(ROOT+suffix),env,event,p,now());
  const scopedMintNow=now();
  requireFreshContext(env,event,context,scopedMintNow);
  verifyPublicProof(proof,env,event,p,scopedMintNow);
  let minted;
  reportPhase('TOKEN_MINT_ATTEMPT');
  try{minted=await request('POST',path+'/access_tokens',jwt,{repository_ids:[RID],permissions:PERMISSIONS});}
  catch(e){throw wrap('TOKEN_MINT_UNCERTAIN_DO_NOT_REPEAT',e);}
  const token=minted?.token;
  requireReview(opaqueToken(token),'TOKEN_UNAVAILABLE');
  const collision=hash(Buffer.from(token,'utf8'))===membershipDigest;
  let result=null;
  try{
    requireReview(!collision&&token!==jwt,'APP_TOKEN_IDENTITY_CONFLICT');
    reportPhase('TOKEN_SCOPE_AND_PREFLIGHT');
    const expiry=githubStamp(minted.expires_at),at=now();
    if(!Number.isFinite(expiry)||expiry>at+TOKEN_MAX_AGE)reportPhase('APP_TOKEN_EXPIRY_UNPROVEN');
    requireReview(samePermissions(minted.permissions)&&Number.isFinite(expiry)&&expiry>at&&
      expiry<=at+TOKEN_MAX_AGE,'APP_TOKEN_SCOPE_OR_EXPIRY');
    const repos=await request('GET','/installation/repositories?per_page=100',token);
    requireReview(repos?.total_count===1&&Array.isArray(repos.repositories)&&repos.repositories.length===1&&
      repos.repositories[0].id===RID&&repos.repositories[0].full_name===REPO,'APP_TOKEN_REPOSITORY_SCOPE');
    // Separate read-only preflight after mint; not dependent on App permissions.
    await preflight({env,event,get,now,config});
    existing=await verifiedHistory(get,p,config);
    if(existing)throw new ReviewError('EXISTING_REVIEW_READBACK_ONLY_DO_NOT_REPEAT');
    else{
      verifySameScope(initialScope,await verifyAppScope(request,jwt,p,config));
      await verifyCurrentRun(suffix=>get(ROOT+suffix),env,event,p,now());
      // Staleness of any authorization or proof after mint is a no-POST
      // failure; the known token is still revoked by the existing finally.
      const postNow=now();
      requireFreshContext(env,event,context,postNow);
      verifyPublicProof(proof,env,event,p,postNow);
      let review;
      reportPhase('REVIEW_POST_ATTEMPT');
      try{
        review=await request('POST',ROOT+'/pulls/'+p.pr+'/reviews',token,
          {event:p.verdict,body:body(p),commit_id:p.head});
      }catch(e){throw wrap('REVIEW_POST_UNCERTAIN_DO_NOT_REPEAT',e);}
      requireReview(sameReview(review,p,config),'REVIEW_RESPONSE_CONFLICT_DO_NOT_REPEAT');
      result={result:'PUBLISHED',reviewId:review.id,head:p.head,pr:p.pr,digest:p.digest};
    }
  }finally{
    // Secret-bearing token always revoked before final read-only reconciliation.
    reportPhase('TOKEN_REVOCATION_ATTEMPT');
    try{if(collision)await membershipClient(request,token).revoke();
      else await request('DELETE','/installation/token',token);}
    catch(e){throw wrap('TOKEN_REVOCATION_UNCONFIRMED_DO_NOT_REPEAT',e);}
    reportPhase('TOKEN_REVOKED');
  }
  // One immutable, official readback. New head/base/changed CI means not
  // applicable; the already-posted review must never be replayed or amended.
  reportPhase('REVIEW_FINAL_READBACK');
  verifySameScope(initialScope,await verifyAppScope(request,jwt,p,config));
  requireReview(sameReview(await get(ROOT+'/pulls/'+p.pr+'/reviews/'+result.reviewId),p,config),
    'REVIEW_READBACK_CONFLICT_DO_NOT_REPEAT');
  const confirmed=await preflight({env,event,get,now,config,confirmedReviewId:result.reviewId});
  requireReview(confirmed.digest===p.digest,'REVIEW_CONTEXT_CHANGED');
  return result;
}
// Coordinator-only decision over independently verified prior workflow
// evidence, NOT a cross-run GitHub token ledger. Missing/ambiguous terminal
// evidence holds the lane. Known revocation/no attempt must be backed by
// actual evidence outside this helper; no user/packet assertion is trusted.
function credentialLaneHold(evidence,now){
  if(!Number.isFinite(now)||!evidence||typeof evidence!=='object')return {hold:true,until:null};
  const terminal=githubStamp(evidence.terminal_at);
  if(!Number.isFinite(terminal)||terminal>now)return {hold:true,until:null};
  if(['confirmed_revoked','proven_never_attempted'].includes(evidence.state))return {hold:false,until:null};
  if(!['unknown_mint','unconfirmed_revocation'].includes(evidence.state))return {hold:true,until:null};
  const until=terminal+TOKEN_MAX_AGE;
  return {hold:now<until,until:new Date(until).toISOString()};
}
async function main(){
  let phase='NO_KEY_PREFLIGHT';
  const reportPhase=value=>{phase=value;console.log(JSON.stringify({result:'REVIEW_PHASE',phase:value}));};
  try{
    requireReview(['preflight','public-preflight','publish'].includes(process.argv[2]),'COMMAND_MODE_INVALID');
    const event=JSON.parse(fs.readFileSync(process.env.GITHUB_EVENT_PATH,'utf8'));
    const request=makeRequest(fetch,()=>phase);
    const get=path=>request('GET',path,process.env.GH_TOKEN);
    if(process.argv[2]==='preflight'||process.argv[2]==='public-preflight'){
      const context=await preflightContext({env:process.env,event,get}),p=context.p;
      console.log(JSON.stringify({result:'REVIEW_PREFLIGHT_NO_KEY',pr:p.pr,head:p.head,digest:p.digest}));
      if(process.argv[2]==='public-preflight'){
        reportPhase('PUBLIC_VISIBILITY_PRE_MINT');await verifyPublicScope(request);
        const observedNow=Date.now();
        requireFreshContext(process.env,event,context,observedNow);
        const proof=proofString(publicProof(process.env,event,p,observedNow));
        requireReview(typeof process.env.GITHUB_OUTPUT==='string'&&process.env.GITHUB_OUTPUT.length>0,'PUBLIC_PROOF_OUTPUT_MISSING');
        fs.appendFileSync(process.env.GITHUB_OUTPUT,'visibility_proof='+proof+'\n','utf8');
        reportPhase('PUBLIC_VISIBILITY_PROVEN');
      }
    }else{
      requireReview(typeof process.env.GRACE_PUBLIC_PROOF==='string'&&process.env.GRACE_PUBLIC_PROOF.length>0,'PUBLIC_PROOF_MISSING');
      const result=await publish({env:process.env,event,get,request,visibilityProof:process.env.GRACE_PUBLIC_PROOF,reportPhase,
        keyProvider:()=>{const key=process.env.GRACE_REVIEWER_PRIVATE_KEY;
          delete process.env.GRACE_REVIEWER_PRIVATE_KEY;return key;}});
      console.log(JSON.stringify(result));
    }
  }catch(error){
    // No attacker-controlled values, secret values, API body, raw stack or packet.
    const safe=(error instanceof ReviewError || error instanceof GateError) && /^[A-Z0-9_]+$/.test(error.message)?error.message:
      'REVIEWER_VALIDATION_FAILED';
    if(error instanceof ReviewError&&error.diagnostic)console.error(JSON.stringify({result:'REVIEW_API_DIAGNOSTIC',...error.diagnostic}));
    console.error(safe);process.exitCode=1;
  }
}
module.exports={preflight,publish,parse,parseResume,parseHistoricalResume,encode,hash,body,makeRequest,configFromEnv,jwtForKey,ReviewError,publicProof,proofString,verifyPublicProof,verifyPublicScope,credentialLaneHold,
  constants:{REPO,ROOT,RID,OWNER_ID,APP_ID,APP_SLUG,INSTALLATION_ID,BOT_ID,BOT_LOGIN,REGISTRATION_POLICY,REGISTRATION_POLICY_SHA256,POLICY_REPOSITORIES,MEMBERSHIP_PERMISSIONS,MEMBERSHIP_REPOSITORIES,APP_INSTALLATIONS,PUBLIC_CONTROL,PUBLIC_LOOKUP,REVIEW_WORKFLOW_ID,REVIEW_WORKFLOW_PATH,PROOF_TTL,PERMISSIONS,MODE,TTL,REVIEW_TTL}};
if(require.main===module)main();
