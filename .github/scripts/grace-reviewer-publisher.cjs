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
// Owner-verified registration; the App JWT's installation list has no repository set.
const REGISTRATION = Object.freeze({ visibility:'private', app_id:APP_ID, app_slug:APP_SLUG,
  owner_id:OWNER_ID, installation_id:INSTALLATION_ID, repository_selection:'selected', webhook_active:false,
  repository_ids:Object.freeze([RID,1428589405,1452998752]) });
const APP_INSTALLATIONS = '/app/installations?per_page=100&page=1';
const PUBLIC_CONTROL = '/apps/github-actions';
const PUBLIC_LOOKUP = '/apps/'+APP_SLUG;
const PERMISSIONS = Object.freeze({ contents: 'read', pull_requests: 'write', metadata: 'read' });
const MODE = { APPROVE: 'APPROVED', REQUEST_CHANGES: 'CHANGES_REQUESTED' };
const TTL = 15 * 60 * 1000;
const REVIEW_TTL = 24 * 60 * 60 * 1000;
const SHA = /^[a-f0-9]{40}$/;
const DIGEST = /^[a-f0-9]{64}$/;
const NONCE = /^[a-f0-9]{32}$/;
const PACKET_KEYS = ['schema','repo','pr','head','base','tree','reviewer','mode','verdict',
  'reviewed_at','evidence_sha256','findings','body','workflow_runs','nonce','registration'];
const COMMAND = /^\/grace-reviewer publish digest=([a-f0-9]{64}) packet=([A-Za-z0-9_-]{1,20000})$/;
const SAFE_TEXT = text => typeof text === 'string' && !/[\x00-\x08\x0b-\x1f\x7f]/.test(text) &&
  !/-----BEGIN [A-Z ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{24,}|\bgithub_pat_[A-Za-z0-9_]{24,}/.test(text);
class ReviewError extends Error {}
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
function samePermissions(p) {
  return exact(p, Object.keys(PERMISSIONS)) && Object.keys(PERMISSIONS).every(k => p[k] === PERMISSIONS[k]);
}
function validatePacket(p, commandTimestamp, now) {
  requireReview(exact(p, PACKET_KEYS) && p.schema === 2 && p.repo === REPO && id(p.pr) &&
    hex(p.head,SHA) && hex(p.base,SHA) && p.head !== p.base && hex(p.tree,SHA) &&
    p.reviewer === 'gpt-6.2-astra-ultra' && ['routine','setup'].includes(p.mode) &&
    Object.hasOwn(MODE,p.verdict) && hex(p.evidence_sha256,DIGEST) && hex(p.nonce,NONCE),
  'PACKET_FIELDS_OR_IDENTITY');
  // The immutable, authenticated owner comment attests the separately checked
  // registration. An omitted API field is not inferred to be private.
  requireReview(exact(p.registration,Object.keys(REGISTRATION)) &&
    encode(p.registration)===encode(REGISTRATION),'OWNER_REGISTRATION_ATTESTATION');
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
function parse(body, createdAt, now) {
  const m = typeof body === 'string' && body.match(COMMAND);
  requireReview(m && m[0] === body, 'COMMAND_INVALID');
  const raw = Buffer.from(m[2], 'base64url');
  requireReview(raw.toString('base64url') === m[2] && hash(raw) === m[1] &&
    Buffer.byteLength(raw) <= 15000, 'COMMAND_DIGEST_INVALID');
  let p;
  try { p = JSON.parse(raw.toString('utf8')); } catch { throw new ReviewError('PACKET_JSON_INVALID'); }
  // Reject duplicate keys (JSON parse would collapse them), noncanonical text,
  // non-UTF8 replacement, and alternate normalization/spaces/keys/ordering.
  requireReview(Buffer.from(encode(p),'utf8').equals(raw), 'PACKET_NOT_CANONICAL');
  validatePacket(p, Date.parse(createdAt), now);
  return { ...p, digest:m[1] };
}
function owner(u) { return u?.id === OWNER_ID && u.login === OWNER; }
function fresh(c, now) {
  const t=Date.parse(c?.created_at);
  requireReview(Number.isFinite(t) && t <= now && now - t <= TTL, 'COMMAND_EXPIRED');
  requireReview(owner(c.user) && c.author_association === 'OWNER' && id(c.id) &&
    c.updated_at === c.created_at, 'COMMAND_NOT_OWNER_OR_EDITED');
}
function eventPacket(env,event,now) {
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
  const p=parse(event.comment.body,event.comment.created_at,now);
  requireReview(event.issue.number === p.pr &&
    event.issue.pull_request.url === 'https://api.github.com'+ROOT+'/pulls/'+p.pr &&
    event.comment.issue_url === 'https://api.github.com'+ROOT+'/issues/'+p.pr &&
    env.GITHUB_SHA === p.base,'EVENT_TUPLE_CONFLICT');
  return p;
}
function verifyComment(c,event,p,now) {
  fresh(c,now);
  const orig=event.comment;
  requireReview(c.id === orig.id && c.body === orig.body && c.created_at === orig.created_at &&
    c.updated_at === orig.updated_at && c.issue_url === orig.issue_url &&
    parse(c.body,c.created_at,now).digest === p.digest, 'COMMAND_CHANGED');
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
async function verifyDispatchHistory(read,event,p) {
  // New owner dispatch cannot blindly repeat an earlier issue comment for the
  // same head, even if a previous POST's response was lost. A different head
  // requires a new review nonce. Refuse incomplete history rather than guess.
  const comments=await read('/issues/'+p.pr+'/comments?per_page=100&page=1');
  requireReview(Array.isArray(comments)&&comments.length<100&&
    comments.filter(c=>c?.id===event.comment.id&&c.body===event.comment.body).length===1,
    'DISPATCH_HISTORY_INCOMPLETE');
  for(const c of comments){
    if(c.id===event.comment.id||!owner(c.user)||typeof c.body!=='string')continue;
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
async function preflight({env,event,get,now=Date.now,config=configFromEnv()}) {
  let p=eventPacket(env,event,now());
  const read=path=>get(ROOT+path);
  const readComment=async()=>verifyComment(await read('/issues/comments/'+event.comment.id),event,p,now());
  const core=async()=>{
    const pr=await read('/pulls/'+p.pr);
    verifyPR(pr,p,config);
    verifyBranch(await read('/branches/main'),p);
    verifyCommit(await read('/git/commits/'+p.head),p);
    if(p.verdict==='APPROVE')verifySynthetic(await read('/git/commits/'+pr.merge_commit_sha),pr,p);
    return pr;
  };
  await readComment();
  await verifyDispatchHistory(read,event,p);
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
  await verifyDispatchHistory(read,event,p);
  return p;
}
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
    Number.isFinite(Date.parse(r.submitted_at));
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
function makeRequest(http=fetch) {
  const deadline=Date.now()+4*60*1000;
  return async(method,path,token,data)=>{
    const anonymous=method==='GET'&&(path===PUBLIC_CONTROL||path===PUBLIC_LOOKUP);
    const allowedGet=method==='GET' && (
      path==='/app' || path===APP_INSTALLATIONS || path==='/app/installations/'+INSTALLATION_ID ||
      path==='/installation/repositories?per_page=100' ||
      (path.startsWith(ROOT+'/')&&!/[\\\r\n#]/.test(path)&&!path.includes('..')&&
       /^\/(?:issues\/comments\/[1-9]\d*|issues\/[1-9]\d*\/comments\?per_page=100&page=1|pulls\/[1-9]\d*(?:\/reviews(?:\/[1-9]\d*|\?per_page=100)?)?|branches\/main|git\/commits\/[a-f0-9]{40}|contents\/[A-Za-z0-9._/-]+\?ref=[a-f0-9]{40}|actions\/workflows\/[1-9]\d*|actions\/runs\?event=pull_request&head_sha=[a-f0-9]{40}&per_page=100|actions\/runs\/[1-9]\d*\/attempts\/[1-9]\d*\/jobs\?per_page=100|commits\/[a-f0-9]{40}\/check-runs\?filter=all&per_page=100|rules\/branches\/main\?per_page=100&page=1|rulesets\/[1-9]\d*|rulesets\?includes_parents=true&per_page=100&page=1)$/.test(path.slice(ROOT.length))));
    const allowedPost=method==='POST'&&(path==='/app/installations/'+INSTALLATION_ID+'/access_tokens'||
      new RegExp('^'+ROOT+'/pulls/[1-9][0-9]*/reviews$').test(path));
    const allowedDelete=method==='DELETE'&&path==='/installation/token';
    requireReview(anonymous||allowedGet||allowedPost||allowedDelete,'REVIEWER_ROUTE_DENIED');
    if(anonymous)requireReview(token===undefined,'PUBLIC_PROBE_CREDENTIAL_DENIED');
    else requireReview(typeof token==='string'&&token.length>0&&!/[\r\n]/.test(token),'API_CREDENTIAL_MISSING');
    if(allowedPost){
      if(path.includes('/access_tokens')){
        requireReview(exact(data,['repository_ids','permissions'])&&Array.isArray(data.repository_ids)&&
          data.repository_ids.length===1&&data.repository_ids[0]===RID&&samePermissions(data.permissions),
        'TOKEN_MINT_SCOPE_INVALID');
      }else{
        requireReview(exact(data,['event','body','commit_id'])&&Object.hasOwn(MODE,data.event)&&
          hex(data.commit_id,SHA)&&typeof data.body==='string','REVIEW_POST_BODY_INVALID');
      }
    }else requireReview(data===undefined,'NON_POST_BODY_DENIED');
    requireReview(Date.now()<deadline+(allowedDelete?20000:0),'API_TIME_BUDGET_EXCEEDED');
    let response;
    try {
      response=await http('https://api.github.com'+path,{method,redirect:'error',
        headers:{...(anonymous?{}:{Authorization:'Bearer '+token}),Accept:'application/vnd.github+json',
          'X-GitHub-Api-Version':'2022-11-28','Content-Type':'application/json'},
        ...(data!==undefined?{body:JSON.stringify(data)}:{}),signal:AbortSignal.timeout(Math.min(15000,Math.max(1,deadline+(allowedDelete?20000:0)-Date.now())))});
    }catch{throw new ReviewError('API_TRANSPORT_UNCERTAIN');}
    const expected=path===PUBLIC_LOOKUP?404:allowedDelete?204:allowedPost?(path.includes('/access_tokens')?201:200):200;
    requireReview(response.status===expected,'API_HTTP_'+response.status);
    // Exact first page, max page size, singleton body checked by the caller.
    // A Link header means the complete-list proof does not hold; never follow it.
    if(path===APP_INSTALLATIONS)requireReview(response.headers.get('link')===null,'APP_INSTALLATION_LIST_INCOMPLETE');
    if(allowedDelete||path===PUBLIC_LOOKUP)return null;
    // Bound parser; avoid exposing API bodies or attacker-supplied diagnostics.
    try{
      const reader=response.body.getReader(), chunks=[];let size=0;
      for(;;){const {done,value}=await reader.read();if(done)break;size+=value.length;
        if(size>4*1024*1024){await reader.cancel();throw new ReviewError('API_RESPONSE_LIMIT');}
        chunks.push(Buffer.from(value));}
      return JSON.parse(Buffer.concat(chunks).toString('utf8'));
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
async function verifyAppScope(request,jwt,p,config){
  requireReview(exact(p.registration,Object.keys(REGISTRATION))&&encode(p.registration)===encode(REGISTRATION),
    'OWNER_REGISTRATION_ATTESTATION');
  // GitHub REST API version 2022-11-28's integration schema does not expose
  // public visibility. Independently attested owner registration is required
  // even when an explicit false appears; contradicting/malformed values fail.
  const identity=await request('GET','/app',jwt);
  requireReview(identity?.id===APP_ID&&identity.slug===APP_SLUG&&owner(identity.owner)&&
    identity.owner.type==='User','APP_IDENTITY_SCOPE');
  requireReview(!Object.hasOwn(identity,'public')||identity.public===false,'APP_VISIBILITY_CONFLICT');
  requireReview(!Object.hasOwn(identity,'installations_count')||identity.installations_count===1,'APP_INSTALLATION_COUNT_SCOPE');
  requireReview(samePermissions(identity.permissions)&&noEvents(identity.events),'APP_PERMISSION_OR_EVENT_SCOPE');
  // Anonymous availability is only corroboration, not a visibility assertion.
  // Fail closed if public access, rate limits, redirects, or other errors occur.
  const control=await request('GET',PUBLIC_CONTROL);
  requireReview(control?.id===M.ACTIONS_ID&&control.slug==='github-actions','PUBLIC_PROBE_CONTROL');
  requireReview(await request('GET',PUBLIC_LOOKUP)===null,'PUBLIC_PROBE_CONFLICT');
  const installations=await request('GET',APP_INSTALLATIONS,jwt);
  requireReview(Array.isArray(installations)&&installations.length===1&&
    installationMatches(installations[0],config),'APP_INSTALLATION_LIST_SCOPE');
  requireReview(installationMatches(await request('GET','/app/installations/'+config.installationId,jwt),config),
    'APP_INSTALLATION_SCOPE');
}
async function publish({env,event,get,request,keyProvider,now=Date.now,sign=jwtForKey}) {
  const config=configFromEnv(env);
  const p=await preflight({env,event,get,now,config});
  let existing=await verifiedHistory(get,p,config);
  if(existing){
    requireReview(sameReview(await get(ROOT+'/pulls/'+p.pr+'/reviews/'+existing.id),p,config),
      'EXISTING_REVIEW_READBACK_CONFLICT');
    await preflight({env,event,get,now,config});
    return {result:'ALREADY_PUBLISHED',reviewId:existing.id,head:p.head,pr:p.pr,digest:p.digest};
  }
  // Final no-key checked immutable packet, prior history and fresh tuple.
  await preflight({env,event,get,now,config});
  // Only now touch the environment-held App key; never output it or JWT.
  const jwt=sign(keyProvider(),now());
  await verifyAppScope(request,jwt,p,config);
  const path='/app/installations/'+config.installationId;
  let minted;
  try{minted=await request('POST',path+'/access_tokens',jwt,{repository_ids:[RID],permissions:PERMISSIONS});}
  catch{throw new ReviewError('TOKEN_MINT_UNCERTAIN_DO_NOT_REPEAT');}
  const token=minted?.token;
  requireReview(typeof token==='string'&&token.length>0,'TOKEN_UNAVAILABLE');
  let result=null;
  try{
    const expiry=Date.parse(minted.expires_at);
    requireReview(samePermissions(minted.permissions)&&Number.isFinite(expiry)&&expiry>now()&&
      expiry<=now()+65*60*1000,'APP_TOKEN_SCOPE_OR_EXPIRY');
    const repos=await request('GET','/installation/repositories?per_page=100',token);
    requireReview(repos?.total_count===1&&Array.isArray(repos.repositories)&&repos.repositories.length===1&&
      repos.repositories[0].id===RID&&repos.repositories[0].full_name===REPO,'APP_TOKEN_REPOSITORY_SCOPE');
    // Separate read-only preflight after mint; not dependent on App permissions.
    await preflight({env,event,get,now,config});
    existing=await verifiedHistory(get,p,config);
    if(existing)result={result:'ALREADY_PUBLISHED',reviewId:existing.id,head:p.head,pr:p.pr,digest:p.digest};
    else{
      let review;
      try{
        review=await request('POST',ROOT+'/pulls/'+p.pr+'/reviews',token,
          {event:p.verdict,body:body(p),commit_id:p.head});
      }catch{throw new ReviewError('REVIEW_POST_UNCERTAIN_DO_NOT_REPEAT');}
      requireReview(sameReview(review,p,config),'REVIEW_RESPONSE_CONFLICT_DO_NOT_REPEAT');
      result={result:'PUBLISHED',reviewId:review.id,head:p.head,pr:p.pr,digest:p.digest};
    }
  }finally{
    // Secret-bearing token always revoked before final read-only reconciliation.
    try{await request('DELETE','/installation/token',token);}
    catch{throw new ReviewError('TOKEN_REVOCATION_UNCONFIRMED_DO_NOT_REPEAT');}
  }
  // One immutable, official readback. New head/base/changed CI means not
  // applicable; the already-posted review must never be replayed or amended.
  requireReview(sameReview(await get(ROOT+'/pulls/'+p.pr+'/reviews/'+result.reviewId),p,config),
    'REVIEW_READBACK_CONFLICT_DO_NOT_REPEAT');
  const confirmed=await preflight({env,event,get,now,config});
  requireReview(confirmed.digest===p.digest,'REVIEW_CONTEXT_CHANGED');
  return result;
}
async function main(){
  try{
    requireReview(['preflight','publish'].includes(process.argv[2]),'COMMAND_MODE_INVALID');
    const event=JSON.parse(fs.readFileSync(process.env.GITHUB_EVENT_PATH,'utf8'));
    const request=makeRequest();
    const get=path=>request('GET',path,process.env.GH_TOKEN);
    if(process.argv[2]==='preflight'){
      const p=await preflight({env:process.env,event,get});
      console.log(JSON.stringify({result:'REVIEW_PREFLIGHT_NO_KEY',pr:p.pr,head:p.head,digest:p.digest}));
    }else{
      const result=await publish({env:process.env,event,get,request,
        keyProvider:()=>{const key=process.env.GRACE_REVIEWER_PRIVATE_KEY;
          delete process.env.GRACE_REVIEWER_PRIVATE_KEY;return key;}});
      console.log(JSON.stringify(result));
    }
  }catch(error){
    // No attacker-controlled values, secret values, API body, raw stack or packet.
    const safe=(error instanceof ReviewError || error instanceof GateError) && /^[A-Z0-9_]+$/.test(error.message)?error.message:
      'REVIEWER_VALIDATION_FAILED';
    console.error(safe);process.exitCode=1;
  }
}
module.exports={preflight,publish,parse,encode,hash,body,makeRequest,configFromEnv,jwtForKey,ReviewError,
  constants:{REPO,ROOT,RID,OWNER_ID,APP_ID,APP_SLUG,INSTALLATION_ID,BOT_ID,BOT_LOGIN,REGISTRATION,APP_INSTALLATIONS,PUBLIC_CONTROL,PUBLIC_LOOKUP,PERMISSIONS,MODE,TTL,REVIEW_TTL}};
if(require.main===module)main();
