'use strict';
// Privileged controller: only trusted default-branch code. Never check out a candidate.
const fs = require('node:fs');
const crypto = require('node:crypto');

const REPO = 'jlee-ax/jupyter-live-mcp';
const ROOT = '/repos/' + REPO;
const REPO_ID = 1412646681;
const APP_ID = 6373254;
const INSTALLATION_ID = 196826775;
const BOT_ID = 373008157;
const BOT_LOGIN = 'grace-maintainer[bot]';
// Fixed, account-linked public no-reply identity for the owner-directed maintenance stream.
const OWNER_COAUTHOR = 'Co-authored-by: jlee-ax <298689536+jlee-ax@users.noreply.github.com>';
const BOT_COAUTHOR = 'Co-authored-by: grace-maintainer[bot] <373008157+grace-maintainer[bot]@users.noreply.github.com>';
const PERMISSIONS = Object.freeze({ contents: 'write', pull_requests: 'write' });
const SHA = /^[a-f0-9]{40}$/;
const LIVE_BRANCH = /^grace\/candidate-[a-f0-9]{32}$/;
const MINT_PATH = '/app/installations/' + INSTALLATION_ID + '/access_tokens';
const REVOKE_PATH = '/installation/token';
const GRAPHQL = '/graphql';
const CREATE_COMMIT = 'mutation GraceCommit($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) { clientMutationId commit { oid signature { isValid state wasSignedByGitHub } } ref { name target { oid } } } }';

class LiveError extends Error {}
function requireLive(condition, code) {
  if (!condition) throw new LiveError(code);
}
// REST metadata is UTC ISO-8601 text, never coercible arrays or normalized dates.
function githubTimestamp(value) {
  if (typeof value!=='string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$/.test(value))
    return NaN;
  const parsed=Date.parse(value);
  const canonical=value.length===20?value.slice(0,-1)+'.000Z':value;
  return Number.isFinite(parsed) && new Date(parsed).toISOString()===canonical?parsed:NaN;
}
const isSha = s => typeof s === 'string' && SHA.test(s) && s.length === 40;
const isBranch = s => typeof s==='string' && s.length===48 && LIVE_BRANCH.test(s);
const isBot = u => u?.id === BOT_ID && u.login === BOT_LOGIN && u.type === 'Bot';
const isHeadline = title => typeof title==='string' && title.length>0 && title.length<=100 &&
  title===title.trim() && !/[^\p{L}\p{M}\p{N}\p{P}\p{S} ]/u.test(title) && !/[@#<>\r\n]|:\/\//.test(title);
const exactKeys = (obj,keys) => obj && typeof obj==='object' && !Array.isArray(obj) &&
  Object.keys(obj).sort().join(',')===keys.slice().sort().join(',');
const normalizedMessage = msg => typeof msg==='string' ? (msg.endsWith('\n')?msg.slice(0,-1):msg) : null;
const squashTitle = (title,pr) => title+' (#'+pr+')';
function ownerMessageMatches(raw,display,title,squash=false) {
  const message=normalizedMessage(raw);
  if (message===null || message!==normalizedMessage(display)) return false;
  const prefix=title+'\n\n';
  if (message===prefix+OWNER_COAUTHOR) return true;
  // GitHub may add its known, redundant bot co-author trailer during squash.
  // Permit only that exact extra identity, once; never accept arbitrary trailers.
  return squash && (message===prefix+OWNER_COAUTHOR+'\n'+BOT_COAUTHOR ||
    message===prefix+BOT_COAUTHOR+'\n'+OWNER_COAUTHOR);
}

function action(event) {
  const body = event?.comment?.body;
  requireLive(typeof body === 'string', 'LIVE_COMMAND_INVALID');
  if (body.startsWith('/grace-maintainer create ')) return 'create';
  if (body.startsWith('/grace-maintainer merge ')) return 'merge';
  throw new LiveError('LIVE_COMMAND_INVALID');
}
function equalReceipt(a, b) {
  requireLive(JSON.stringify(a) === JSON.stringify(b), 'LIVE_EVIDENCE_CHANGED');
}
function nativeGates() {
  const candidate = require('./grace-candidate-gate.cjs');
  const merge = require('./grace-merge-gate.cjs');
  return {
    validateCandidate: candidate.validateCandidate,
    loadCandidateAdditions: candidate.loadCandidateAdditions,
    verifyCandidateContext: candidate.verifyCandidateContext,
    validateMerge: merge.validateMerge,
    validateMainRules: merge.validateMainRules,
  };
}
async function preflight({env,event,get,now=Date.now,gates=nativeGates()}) {
  const mode=action(event);
  // Gate checks are read-only and run even on the privileged step, before key retrieval.
  await gates.validateMainRules(get);
  const receipt = mode === 'create'
    ? await gates.validateCandidate({env,event,get,now})
    : await gates.validateMerge({env,event,get,now});
  requireLive(isSha(receipt.base), 'LIVE_BASE_INVALID');
  if (mode === 'create') {
    requireLive(isSha(receipt.tree) && isBranch(receipt.branch) && receipt.branch === 'grace/candidate-' + receipt.nonce &&
      typeof receipt.title === 'string' && receipt.title.length > 0 && receipt.title.length <= 100,
    'LIVE_CANDIDATE_RECEIPT_INVALID');
  } else {
    requireLive(Number.isSafeInteger(receipt.pr) && receipt.pr > 0 &&
      isSha(receipt.head) && receipt.method === 'squash', 'LIVE_MERGE_RECEIPT_INVALID');
    // Bind the future squash message to the exact signed candidate commit, not
    // an editable PR title. These reads run before key retrieval and again before PUT.
    const raw=await get(ROOT+'/git/commits/'+receipt.head);
    const display=await get(ROOT+'/commits/'+receipt.head);
    const pr=await get(ROOT+'/pulls/'+receipt.pr);
    const title=normalizedMessage(raw?.message)?.split('\n',1)[0];
    requireLive(raw?.sha===receipt.head && raw.tree?.sha===receipt.tree &&
      raw.parents?.length===1 && raw.parents[0].sha===receipt.base &&
      display?.sha===receipt.head && display.commit?.tree?.sha===receipt.tree &&
      pr?.number===receipt.pr && pr.state==='open' && pr.draft===false && pr.merged===false &&
      pr.head?.sha===receipt.head && pr.head?.repo?.id===REPO_ID &&
      pr.base?.sha===receipt.base && pr.base?.repo?.id===REPO_ID && pr.base.ref==='main' &&
      pr.merge_commit_sha===receipt.synthetic &&
      isHeadline(title) && pr.title===title,'LIVE_MERGE_TITLE_OR_TUPLE_INVALID');
    require('./grace-merge-gate.cjs').checkCommitAttribution(display);
    requireLive(ownerMessageMatches(raw.message,display.commit.message,title),
      'LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID');
    await require('./grace-merge-gate.cjs').recheckIndependentReview(get,receipt,event.comment,now);
    return {mode,receipt:{...receipt,title}};
  }
  return {mode,receipt};
}
function jwtForApp(key, now=Date.now) {
  const t=Math.floor(now()/1000);
  const enc=o=>Buffer.from(JSON.stringify(o),'utf8').toString('base64url');
  const message=enc({alg:'RS256',typ:'JWT'})+'.'+enc({iat:t-60,exp:t+540,iss:String(APP_ID)});
  const sig=crypto.sign('RSA-SHA256',Buffer.from(message),key).toString('base64url');
  return message+'.'+sig;
}
function checkGraphqlRequest(body) {
  const input=body?.variables?.input;
  const additions=input?.fileChanges?.additions;
  const {releaseExtra,constants:{RELEASE}}=require('./grace-approval-gate.cjs');
  const release=Array.isArray(additions)&&additions.length===RELEASE.count;
  const isExact=exactKeys;
  requireLive(isExact(body,['query','variables'])&&body.query===CREATE_COMMIT &&
    isExact(body.variables,['input'])&&isExact(input,['branch','expectedHeadOid','clientMutationId','fileChanges','message']) &&
    isExact(input.branch,['repositoryNameWithOwner','branchName'])&&input.branch.repositoryNameWithOwner===REPO &&
    isBranch(input.branch.branchName)&&input.clientMutationId===input.branch.branchName.slice(16) &&
    isSha(input.expectedHeadOid)&&isExact(input.message,['headline','body'])&&isHeadline(input.message.headline)&&
    input.message.body===OWNER_COAUTHOR &&
    isExact(input.fileChanges,['additions'])&&Array.isArray(additions)&&additions.length>0&&(release||additions.length<=10),
  'LIVE_GRAPHQL_SCOPE_INVALID');
  const {permitted,isReadmePath,readmeText,architectureBlock,checkReadmePair}=require('./grace-candidate-gate.cjs');
  const seen=new Set(),readmes=new Map();let total=0;
  for(const a of additions){
    requireLive(isExact(a,['path','contents'])&&(permitted(a.path)||(release&&releaseExtra(a.path)))&&!seen.has(a.path)&&
      typeof a.contents==='string'&&a.contents.length<=4*Math.ceil(256*1024/3)&&/^[A-Za-z0-9+/=]*$/.test(a.contents),
    'LIVE_GRAPHQL_FILE_INVALID');
    const bytes=Buffer.from(a.contents,'base64');
    requireLive(bytes.toString('base64')===a.contents&&bytes.length<=256*1024,'LIVE_GRAPHQL_BLOB_INVALID');
    if (isReadmePath(a.path)) {
      try { architectureBlock(readmeText(bytes)); readmes.set(a.path,bytes); }
      catch { throw new LiveError('LIVE_GRAPHQL_README_INVALID'); }
    }
    total+=bytes.length;seen.add(a.path);
  }
  requireLive(release?total===RELEASE.bytes:total<=512*1024,'LIVE_GRAPHQL_TOTAL_SIZE_INVALID');
  if (release) {
    // Bind the outgoing ordered path/base64 pairs independently of the
    // old/new tree manifest checked before reserving the branch.
    const payload=JSON.stringify(additions.map(a=>[a.path,a.contents]));
    requireLive(crypto.createHash('sha256').update(payload).digest('hex')===RELEASE.payload,
      'LIVE_GRAPHQL_RELEASE_PAYLOAD_INVALID');
  }
  if (readmes.size===2) {
    try { checkReadmePair(readmes.get('README.md'),readmes.get('README.ko.md')); }
    catch { throw new LiveError('LIVE_GRAPHQL_README_INVALID'); }
  }
}
function makeRequest(fetcher=fetch, monotonic=()=>performance.now()) {
  // Bound the whole process, not just each call. Keep an extra revocation window
  // inside the job's larger timeout. Runner cancellation/transport loss still
  // has token expiry as fallback.
  const deadline=monotonic()+120000;
  return async (auth,method,path,body) => {
    requireLive(typeof auth==='string' && auth.length>0,'LIVE_AUTH_MISSING');
    requireLive(typeof path==='string' && path.startsWith('/') && !/[\\\r\n#]/.test(path),
      'LIVE_API_PATH_INVALID');
    const url=new URL('https://api.github.com'+path);
    const {isImmutableComparePath,isCompareApiPath}=require('./grace-approval-gate.cjs');
    const compareRoute=isCompareApiPath(path);
    requireLive(!compareRoute || (method==='GET'&&isImmutableComparePath(path)),'LIVE_COMPARE_PATH_INVALID');
    const repoPath=url.pathname.startsWith(ROOT+'/');
    requireLive(url.origin==='https://api.github.com' &&
      (repoPath || url.pathname===MINT_PATH || url.pathname===REVOKE_PATH ||
      url.pathname==='/installation/repositories' || url.pathname===GRAPHQL), 'LIVE_API_SCOPE_INVALID');
    // Only these exact mutation endpoints. No direct main updates or user-supplied URL.
    const allowed=method==='GET' && (repoPath || url.pathname==='/installation/repositories')
      || method==='POST' && ([MINT_PATH,GRAPHQL,ROOT+'/git/refs',ROOT+'/pulls'].includes(url.pathname)
        || new RegExp('^'+ROOT+'/issues/[1-9][0-9]*/comments$').test(url.pathname))
      || method==='PUT' && new RegExp('^'+ROOT+'/pulls/[1-9][0-9]*/merge$').test(url.pathname)
      || method==='DELETE' && url.pathname===REVOKE_PATH;
    requireLive(allowed && (method==='GET' || !url.search),'LIVE_API_METHOD_OR_ROUTE_INVALID');
    if (method==='POST' && url.pathname===GRAPHQL) checkGraphqlRequest(body);
    if (method==='POST' && url.pathname===ROOT+'/git/refs')
      requireLive(typeof body?.ref==='string' && body.ref.startsWith('refs/heads/') &&
        isBranch(body.ref.slice(11)) && isSha(body.sha), 'LIVE_REF_SCOPE_INVALID');
    if (method==='POST' && url.pathname===ROOT+'/pulls')
      requireLive(isBranch(body?.head) && body.base==='main' && body.draft===true,
        'LIVE_PR_SCOPE_INVALID');
    if (method==='PUT') {
      const pr=url.pathname.split('/').at(-2);
      const suffix=' (#'+pr+')';
      requireLive(exactKeys(body,['sha','merge_method','commit_title','commit_message']) &&
        isSha(body.sha) && body.merge_method==='squash' && typeof body.commit_title==='string' &&
        body.commit_title.endsWith(suffix) && isHeadline(body.commit_title.slice(0,-suffix.length)) &&
        body.commit_message===OWNER_COAUTHOR,'LIVE_MERGE_REQUEST_INVALID');
    }
    if (method==='POST' && new RegExp('^'+ROOT+'/issues/[1-9][0-9]*/comments$').test(url.pathname))
      requireLive(typeof body?.body==='string' &&
        /^Grace maintainer creation receipt: head=[a-f0-9]{40} base=[a-f0-9]{40} tree=[a-f0-9]{40} manifest=[a-f0-9]{64} nonce=[a-f0-9]{32}$/.test(body.body) &&
        !/[\r\n]/.test(body.body), 'LIVE_RECEIPT_SCOPE_INVALID');
    const remaining=deadline+(method==='DELETE'?20000:0)-monotonic();
    requireLive(remaining>0,'LIVE_API_TIME_BUDGET_EXCEEDED');
    // On PR #38 the 2026 schema omitted merge_commit_sha even while clean.
    // Match the review publisher for this exact read. Still require the full
    // synthetic tree and both parents on each independent merge preflight.
    const pullDetail=method==='GET' && new RegExp('^'+ROOT+'/pulls/[1-9][0-9]*$').test(path);
    const response=await fetcher(url.href,{
      method,redirect:'error',signal:AbortSignal.timeout(Math.max(1,Math.floor(Math.min(15000,remaining)))),
      headers:{Authorization:'Bearer '+auth,Accept:'application/vnd.github+json',
        'X-GitHub-Api-Version':pullDetail?'2022-11-28':'2026-03-10',...(body===undefined?{}:{'Content-Type':'application/json'})},
      ...(body===undefined?{}:{body:JSON.stringify(body)}),
    });
    // On refusal never parse/log an error body, which might contain arbitrary input.
    if(method==='GET'&&response.ok&&compareRoute)
      requireLive(response.headers?.get('link')===null,'LIVE_COMPARE_PAGINATED');
    else if(method==='GET'&&response.ok&&url.searchParams.get('per_page')==='100')
      requireLive(response.headers?.get('link')===null,'LIVE_COMPLETE_LIST_PAGINATED');
    return {status:response.status,data:response.ok && response.status!==204?await response.json():null};
  };
}
async function expected(request, token, method, path, body, status) {
  const r=await request(token,method,path,body);
  requireLive(r?.status===status,'LIVE_API_'+method+'_HTTP_'+(Number.isInteger(r?.status)?r.status:'UNKNOWN'));
  return r.data;
}
function reader(request, token) {
  return path=>expected(request,token,'GET',path,undefined,200);
}
async function mint({request,key,now}) {
  // No authentication material is passed in arguments, files or logs.
  return expected(request,jwtForApp(key,now),'POST',MINT_PATH,{
    repository_ids:[REPO_ID],permissions:PERMISSIONS,
  },201);
}
async function tokenScope(request,token,metadata,now) {
  const p=metadata?.permissions;
  const expires=Date.parse(metadata?.expires_at);
  requireLive(typeof token==='string' && token.length>0 && p &&
    p.contents==='write' && p.pull_requests==='write' &&
    Object.keys(p).every(k=>['contents','pull_requests','metadata'].includes(k)) &&
    (p.metadata===undefined||p.metadata==='read') &&
    Number.isFinite(expires) && expires>now() && expires-now()<=3660000,
  'LIVE_TOKEN_SCOPE_INVALID');
  const r=await reader(request,token)('/installation/repositories?per_page=100');
  requireLive(r?.total_count===1 && r.repositories?.length===1 &&
    r.repositories[0].id===REPO_ID && r.repositories[0].full_name===REPO,
  'LIVE_TOKEN_REPOSITORY_SCOPE_INVALID');
}
async function createPull({ctx,receipt,gates,request,token,get,now}) {
  // GraphQL createCommitOnBranch binds authorship to the credential and enforces
  // an expected branch head; it has no author/committer override. The candidate
  // bytes are independently verified again before reserving a fresh nonce ref.
  const additions=await gates.loadCandidateAdditions({get,base:receipt.base,tree:receipt.tree,manifest:receipt.manifest});
  const bodyInput={branch:{repositoryNameWithOwner:REPO,branchName:receipt.branch},
    expectedHeadOid:receipt.base,clientMutationId:receipt.nonce,
    fileChanges:{additions},message:{headline:receipt.title,body:OWNER_COAUTHOR}};
  const graphqlBody={query:CREATE_COMMIT,variables:{input:bodyInput}};
  checkGraphqlRequest(graphqlBody);
  equalReceipt(receipt,(await preflight(ctx)).receipt);
  const ref='refs/heads/'+receipt.branch;
  const branch=await expected(request,token,'POST',ROOT+'/git/refs',{ref,sha:receipt.base},201);
  requireLive(branch?.ref===ref && branch.object?.sha===receipt.base,'LIVE_REF_READBACK_INVALID');
  const confirmContext=async()=>{
    await gates.validateMainRules(get);
    const previous=await get(ROOT+'/pulls?state=all&head='+encodeURIComponent('jlee-ax:'+receipt.branch)+'&per_page=100');
    requireLive(Array.isArray(previous)&&previous.length===0,'LIVE_BRANCH_ALREADY_HAS_PR');
    const context=await gates.verifyCandidateContext({env:ctx.env,event:ctx.event,get,now});
    for(const field of ['base','tree','manifest','nonce','title','branch'])
      requireLive(context[field]===receipt[field],'LIVE_CONTEXT_CHANGED');
  };
  const confirmRef=async(expectedSha)=>{
    const actual=await reader(request,token)(ROOT+'/git/ref/heads/'+receipt.branch);
    requireLive(actual?.ref===ref&&actual.object?.sha===expectedSha,'LIVE_REF_CHANGED');
  };
  await confirmContext();await confirmRef(receipt.base);
  const created=await expected(request,token,'POST',GRAPHQL,graphqlBody,200);
  requireLive(!created?.errors?.length,'LIVE_GRAPHQL_COMMIT_NOT_CONFIRMED');
  const result=created?.data?.createCommitOnBranch;
  const sha=result?.commit?.oid;
  requireLive(isSha(sha)&&sha!==receipt.base,'LIVE_COMMIT_SHA_INVALID');
  // SHA is an authorized repository object, not a credential. Record it before
  // subsequent validation so an uncertain result can be investigated read-only.
  ctx.report('LIVE_CANDIDATE_COMMIT_SHA',sha);
  requireLive(result.clientMutationId===receipt.nonce&&result.ref?.name===receipt.branch&&
    result.ref.target?.oid===sha,'LIVE_GRAPHQL_REF_RESULT_INVALID');
  requireLive(result.commit.signature?.isValid===true&&result.commit.signature.state==='VALID'&&
    result.commit.signature.wasSignedByGitHub===true,'LIVE_GRAPHQL_SIGNATURE_INVALID');
  const git=await reader(request,token)(ROOT+'/git/commits/'+sha);
  requireLive(git?.sha===sha&&git.tree?.sha===receipt.tree,'LIVE_COMMIT_TREE_INVALID');
  requireLive(git.parents?.length===1&&git.parents[0].sha===receipt.base,'LIVE_COMMIT_PARENT_INVALID');
  const display=await reader(request,token)(ROOT+'/commits/'+sha);
  requireLive(display?.sha===sha&&display.commit?.tree?.sha===receipt.tree,'LIVE_COMMIT_DISPLAY_TREE_INVALID');
  ctx.report('LIVE_COMMIT_ATTRIBUTION',JSON.stringify({
    authorId:Number.isSafeInteger(display.author?.id)?display.author.id:null,
    committerId:Number.isSafeInteger(display.committer?.id)?display.committer.id:null,
    verified:display.commit?.verification?.verified===true}));
  require('./grace-merge-gate.cjs').checkCommitAttribution(display);
  requireLive(ownerMessageMatches(git.message,display.commit?.message,receipt.title),
    'LIVE_COMMIT_OWNER_COAUTHOR_INVALID');
  ctx.report('LIVE_OWNER_COAUTHOR_VERIFIED');
  // Recheck exact current branch and owner before opening a draft. A failed
  // mutation can leave a nonce branch, but no unverified PR is allowed.
  await confirmContext();await confirmRef(sha);
  // PR creation takes mutable branch names, not atomic SHA guards. Narrow the
  // window with late reads; any wrong-tuple draft is an uncertain mutation,
  // never a successful receipt or a merge candidate.
  const body='Automated maintenance candidate. Reviewed before creation; no auto-merge.\n\nCandidate tree: '+receipt.tree+
      '\nManifest SHA-256: '+receipt.manifest+'\nBase: '+receipt.base+
      '\nExact owner approval is required before merging.';
  const p=await expected(request,token,'POST',ROOT+'/pulls',{
    title:receipt.title,head:receipt.branch,base:'main',draft:true,body,
  },201);
  requireLive(Number.isSafeInteger(p?.number)&&p.number>0,'LIVE_PR_NUMBER_INVALID');
  const verified=await reader(request,token)(ROOT+'/pulls/'+p.number);
  requireLive(verified?.number===p.number && verified.state==='open' && verified.draft===true &&
    verified.merged===false && verified.head?.sha===sha && verified.head?.ref===receipt.branch &&
    verified.head?.repo?.id===REPO_ID && verified.base?.repo?.id===REPO_ID &&
    verified.base.ref==='main' && verified.base.sha===receipt.base && verified.body===body &&
    verified.title===receipt.title && isBot(verified.user),
  'LIVE_PR_IDENTITY_OR_TUPLE_INVALID');
  // A Git author/committer email alone is not proof the App made the commit.
  // A new App-authenticated PR conversation receipt binds this exact candidate.
  const {creationReceiptBody,checkCreationReceipt}=require('./grace-merge-gate.cjs');
  const receiptBody=creationReceiptBody({...receipt,head:sha});
  const posted=await expected(request,token,'POST',ROOT+'/issues/'+p.number+'/comments',{body:receiptBody},201);
  requireLive(Number.isSafeInteger(posted?.id)&&posted.id>0,'LIVE_CREATION_RECEIPT_INVALID');
  const reloaded=await reader(request,token)(ROOT+'/issues/comments/'+posted.id);
  try { equalReceipt(checkCreationReceipt(posted,p.number,receiptBody),
                     checkCreationReceipt(reloaded,p.number,receiptBody)); }
  catch { throw new LiveError('LIVE_CREATION_RECEIPT_INVALID'); }
  return {result:'BOT_PR_CREATED',pr:p.number,head:sha,base:receipt.base,tree:receipt.tree,receiptId:posted.id};
}
// The PUT is one-shot even if its response is lost. Return only a bounded,
// non-secret evidence tuple; reconciliation happens after App-token revocation
// with the existing read-only workflow token, never a second mutation.
async function submitMerge({ctx,receipt,request,token,get}) {
  const before=await get(ROOT+'/git/commits/'+receipt.head);
  requireLive(before?.sha===receipt.head && isSha(before.tree?.sha) &&
    before.parents?.length===1 && before.parents[0].sha===receipt.base,'LIVE_MERGE_TREE_INVALID');
  requireLive(ownerMessageMatches(before.message,before.message,receipt.title),'LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID');
  equalReceipt(receipt,(await preflight(ctx)).receipt);
  require('./grace-merge-gate.cjs').freshMergeReview(receipt.reviewProof,ctx.event.comment,ctx.now());
  // Native strict current-base rules and single parent protect against a concurrent
  // main advance; the API atomically verifies head. Never update the ref directly.
  let response;
  try {
    response=await request(token,'PUT',ROOT+'/pulls/'+receipt.pr+'/merge',
      {sha:receipt.head,merge_method:'squash',commit_title:squashTitle(receipt.title,receipt.pr),
        commit_message:OWNER_COAUTHOR});
  } catch (err) {
    // Local route/authorization/deadline validation failed before transport.
    if (err instanceof LiveError) throw err;
    // Transport loss may occur after the merge was committed. Never retry PUT.
  }
  const status=response?.status;
  if (Number.isInteger(status) && status>=400 && status<500 && status!==408)
    throw new LiveError('LIVE_API_PUT_HTTP_'+status);
  const accepted=status===200 && response.data?.merged===true && isSha(response.data.sha)
    ?response.data.sha:null;
  if (accepted) ctx.report('LIVE_MERGE_ACCEPTED_SHA',accepted);
  else ctx.report('LIVE_MERGE_RESPONSE_UNCERTAIN');
  return {tree:before.tree.sha,accepted};
}
const READBACK_DELAYS=Object.freeze([0,1000,2000,4000,6000]);
const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function reconcileMerge({ctx,receipt,submission,get,sleep,gates}) {
  const {accepted,tree}=submission;
  // The global API deadline also bounds each GET. A merge response or a
  // commit object alone is NOT evidence of a fully verified merge.
  let pending='PR_PENDING';
  let observedSha=null;
  let committedSha=null;
  for (const ms of READBACK_DELAYS) {
    if (ms) await sleep(ms);
    try {
      const pr=await get(ROOT+'/pulls/'+receipt.pr);
      if (pr?.merged!==true) { pending='PR_PENDING'; continue; }
      // Once GitHub says merged, an explicit conflicting identity/tuple is
      // not an eventual-consistency success; never follow a different SHA.
      requireLive(pr.number===receipt.pr && pr.state==='closed' && pr.draft===false &&
        pr.head?.sha===receipt.head && pr.head?.repo?.id===REPO_ID &&
        pr.base?.ref==='main' && pr.base?.repo?.id===REPO_ID && pr.base.sha===receipt.base,
      'LIVE_MERGE_PR_TUPLE_CONFLICT');
      // Read-only PR responses can omit merge_commit_sha even after merged=true.
      // Present conflicting metadata is never treated as missing evidence.
      const actorMissing=pr.merged_by==null;
      const shaMissing=pr.merge_commit_sha==null;
      if (!actorMissing) requireLive(isBot(pr.merged_by),'LIVE_MERGE_ACTOR_CONFLICT');
      if (!shaMissing) {
        requireLive(isSha(pr.merge_commit_sha) && (accepted===null || accepted===pr.merge_commit_sha) &&
          (observedSha===null || observedSha===pr.merge_commit_sha),'LIVE_MERGE_SHA_CONFLICT');
        observedSha=pr.merge_commit_sha;
      }
      let sha=pr.merge_commit_sha;
      if (actorMissing || shaMissing) {
        // GitHub-generated issue events, not PR comments, provide an independent
        // immutable actor and commit link. Refuse incomplete/ambiguous history.
        const events=await get(ROOT+'/issues/'+receipt.pr+'/events?per_page=100&page=1');
        requireLive(Array.isArray(events) && events.length<100 && events.every(e=>
          e && Number.isSafeInteger(e.id) && e.id>0 && typeof e.event==='string'),
        'LIVE_MERGE_EVENTS_INCOMPLETE');
        const merges=events.filter(e=>e.event==='merged');
        if (!merges.length) { pending='MERGED_EVENT_PENDING'; continue; }
        requireLive(merges.length===1,'LIVE_MERGE_EVENT_AMBIGUOUS');
        const e=merges[0];
        requireLive(isBot(e.actor) && (e.performed_via_github_app==null ||
          e.performed_via_github_app.id===APP_ID),'LIVE_MERGE_EVENT_ACTOR_CONFLICT');
        requireLive(isSha(e.commit_id) && e.url==='https://api.github.com'+ROOT+'/issues/events/'+e.id &&
          e.commit_url==='https://api.github.com'+ROOT+'/commits/'+e.commit_id,'LIVE_MERGE_EVENT_LINK_INVALID');
        const approved=githubTimestamp(ctx.event.comment.created_at), occurred=githubTimestamp(e.created_at);
        // GitHub records the PR merge and its issue event separately (#21: one second
        // apart). Require causal order within the approval-to-observation window.
        const merged=pr.merged_at==null?occurred:githubTimestamp(pr.merged_at);
        requireLive(Number.isFinite(approved) && Number.isFinite(merged) && Number.isFinite(occurred) &&
          approved<=merged && merged<=occurred && occurred<=ctx.now(),
        'LIVE_MERGE_EVENT_TIME_CONFLICT');
        sha=e.commit_id;
        ctx.report('LIVE_MERGE_METADATA_EVENT',e.id);
      }
      requireLive((accepted===null || accepted===sha) && (observedSha===null || observedSha===sha),
        'LIVE_MERGE_SHA_CONFLICT');
      observedSha=sha;
      const commit=await get(ROOT+'/git/commits/'+sha);
      requireLive(commit?.sha===sha && commit.tree?.sha===tree &&
        commit.parents?.length===1 && commit.parents[0].sha===receipt.base,
        'LIVE_MERGE_COMMIT_CONFLICT');
      const display=await get(ROOT+'/commits/'+sha);
      requireLive(display?.sha===sha && display.commit?.tree?.sha===tree &&
        display.parents?.length===1 && display.parents[0].sha===receipt.base,
        'LIVE_MERGE_DISPLAY_CONFLICT');
      if (!display.author || !display.committer || !display.commit?.verification) {
        pending='ATTRIBUTION_PENDING'; continue;
      }
      try { require('./grace-merge-gate.cjs').checkCommitAttribution(display); }
      catch { throw new LiveError('LIVE_MERGE_ATTRIBUTION_CONFLICT'); }
      requireLive(ownerMessageMatches(commit.message,display.commit?.message,
        squashTitle(receipt.title,receipt.pr),true),'LIVE_MERGE_OWNER_COAUTHOR_CONFLICT');
      ctx.report('LIVE_OWNER_COAUTHOR_VERIFIED');
      // Record exact verified historical merge even if a later observation
      // of current main or rules fails. This is not a completion receipt.
      if (!committedSha) ctx.report('LIVE_MERGE_COMMITTED_SHA',sha);
      committedSha=sha;
      const main=await get(ROOT+'/branches/main');
      if (main?.commit?.sha===receipt.base) { pending='MAIN_PENDING'; continue; }
      requireLive(main?.commit?.sha===sha,'LIVE_MERGE_COMMITTED_MAIN_CHANGED');
      requireLive(main.protected===true,'LIVE_MERGE_COMMITTED_MAIN_UNPROTECTED');
      try { await gates.validateMainRules(get); }
      catch { throw new LiveError('LIVE_MERGE_COMMITTED_RULES_UNCONFIRMED'); }
      return {result:'BOT_PR_MERGED',pr:receipt.pr,head:receipt.head,base:receipt.base,commit:sha,
        response:accepted===null?'reconciled':'accepted'};
    } catch (err) {
      // Fixed invariant errors are definitive conflicts, not transient GET
      // failures. Ordinary read/transport failures may be retried only here.
      if (err instanceof LiveError && !/^LIVE_API_GET_HTTP_/.test(err.message) &&
        err.message!=='LIVE_API_TIME_BUDGET_EXCEEDED') throw err;
      pending='READ_UNAVAILABLE';
      if (err?.message==='LIVE_API_TIME_BUDGET_EXCEEDED') break;
    }
  }
  ctx.report('LIVE_MERGE_READBACK_PENDING',pending);
  throw new LiveError(committedSha?'LIVE_MERGE_COMMITTED_MAIN_UNCONFIRMED':
    accepted?'LIVE_MERGE_ACCEPTED_UNCONFIRMED':'LIVE_MERGE_OUTCOME_UNCONFIRMED');
}
// Merge and the pinned release creation can re-use only content-addressed blob bytes that it has
// verified independently against their Git object SHA. No PR, owner, review,
// workflow/check, tree listing, signature, or branch response is cached.
function verifiedBlobReads(get){
  const {RELEASE}=require('./grace-approval-gate.cjs').constants;
  const bytesByPath=new Map();let total=0;
  return async path=>{
    const match=typeof path==='string'&&path.match(/^\/repos\/jlee-ax\/jupyter-live-mcp\/git\/blobs\/([a-f0-9]{40})$/);
    if(!match)return get(path);
    if(bytesByPath.has(path))return structuredClone(bytesByPath.get(path));
    const response=await get(path);
    if(response?.sha===match[1]&&response.encoding==='base64'&&Number.isSafeInteger(response.size)&&
      response.size>=0&&response.size<=256*1024&&typeof response.content==='string'&&
      response.content.length<=512*1024&&/^[A-Za-z0-9+/=\r\n]*$/.test(response.content)){
      const canonical=response.content.replace(/[\r\n]/g,''),bytes=Buffer.from(canonical,'base64');
      if(bytes.length===response.size&&bytes.toString('base64')===canonical&&
        crypto.createHash('sha1').update(Buffer.concat([Buffer.from('blob '+bytes.length+'\0'),bytes])).digest('hex')===match[1]&&
        bytesByPath.size<RELEASE.count+2&&total+bytes.length<=Math.max(1024*1024,RELEASE.bytes+128*1024)){
        bytesByPath.set(path,{sha:match[1],size:bytes.length,encoding:"base64",content:canonical});total+=bytes.length;
      }
    }
    // Existing candidate gate still enforces tree entry size, exact bytes,
    // canonical encoding and content SHA on every use, including cache hits.
    return response;
  };
}

async function execute({env,event,get,request,keyProvider,now=Date.now,gates=nativeGates(),mintToken=mint,report=()=>{},sleep=delay}) {
  const {RELEASE}=require('./grace-approval-gate.cjs').constants;
  const freshGet=action(event)==='merge'||event.comment.body.includes(' manifest='+RELEASE.manifest+' ')
    ?verifiedBlobReads(get):get;
  const ctx={env,event,get:freshGet,now,gates,report};
  const initial=await preflight(ctx);
  // Fetch the key only AFTER every preflight check passes. No privilege on failed gates.
  if(initial.mode==='merge')require('./grace-merge-gate.cjs').freshMergeReview(initial.receipt.reviewProof,event.comment,now());
  const key=keyProvider();
  let token;
  let result;
  let submission;
  try {
    let metadata;
    try { metadata=await mintToken({request,key,now}); }
    finally { if (Buffer.isBuffer(key)) key.fill(0); }
    if (typeof metadata?.token==='string'&&metadata.token.length) token=metadata.token;
    await tokenScope(request,token,metadata,now);
    equalReceipt(initial.receipt,(await preflight(ctx)).receipt);
    const args={ctx,receipt:initial.receipt,gates,request,token,get:freshGet,now};
    if (initial.mode==='create') result=await createPull(args);
    else submission=await submitMerge(args);
  } finally {
    if (token) {
      // Revoke before reconciliation and on every exit, including scope/partial-write failures.
      try { await expected(request,token,'DELETE',REVOKE_PATH,undefined,204); }
      catch { throw new LiveError('LIVE_TOKEN_REVOCATION_UNCONFIRMED'); }
      token=undefined;
      report('LIVE_APP_TOKEN_REVOKED');
    }
  }
  if (submission) return reconcileMerge({ctx,receipt:initial.receipt,submission,get,sleep,gates});
  return result;
}
function keyFromEnvironment() {
  const value=process.env.GRACE_APP_KEY;
  delete process.env.GRACE_APP_KEY;
  requireLive(typeof value==='string'&&value.length>0,'LIVE_APP_KEY_MISSING');
  return Buffer.from(value,'utf8');
}
async function main() {
  try {
    const mode=process.argv[2];
    requireLive(mode==='preflight'||mode==='execute','LIVE_MODE_INVALID');
    const env=process.env;
    const event=JSON.parse(fs.readFileSync(env.GITHUB_EVENT_PATH,'utf8'));
    const request=makeRequest();
    const get=reader(request,env.GH_TOKEN);
    const result=mode==='preflight'
      ? await preflight({env,event,get})
      : await execute({env,event,get,request,keyProvider:keyFromEnvironment,report:(...parts)=>console.log(...parts)});
    // Never print manifest/title/comment body, error stack, token, or raw API response.
    if (mode==='preflight') console.log('LIVE_PREFLIGHT_PASS',result.mode);
    else console.log(JSON.stringify(result));
  } catch (e) {
    // Gate errors only emit fixed symbolic codes. Network failures may follow a
    // successful write: investigate via readback, never retry automatically.
    const code=typeof e?.message==='string'&&/^[A-Z][A-Z0-9_]{2,100}$/.test(e.message)
      ?e.message:'LIVE_OPERATION_FAILED_OR_UNCERTAIN';
    console.error(code);
    process.exitCode=1;
  }
}
module.exports={preflight,execute,reconcileMerge,makeRequest,jwtForApp,reader,constants:{ROOT,REPO,REPO_ID,BOT_ID,BOT_LOGIN,APP_ID,INSTALLATION_ID,PERMISSIONS,MINT_PATH,REVOKE_PATH,GRAPHQL,CREATE_COMMIT}};
if (require.main===module) main();
