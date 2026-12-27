'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const crypto=require('node:crypto');
const fs=require('node:fs');
const path=require('node:path');
const {spawnSync}=require('node:child_process');
const R=require('./grace-reviewer-publisher.cjs');
const {constants:C}=require('./grace-approval-gate.cjs');
const {constants:M}=require('./grace-merge-gate.cjs');
const K=R.constants;
const H='a'.repeat(40), B='b'.repeat(40), T='c'.repeat(40), MERGE='d'.repeat(40);
const NOW=Date.parse('2026-12-25T00:00:00Z'), STAMP=new Date(NOW-1000).toISOString();
const owner={id:K.OWNER_ID,login:'jlee-ax'};
const reviewer={id:K.BOT_ID,login:K.BOT_LOGIN,type:'Bot'};
const creds={jwt:'mock-jwt-not-real',token:'mock-token-not-real',key:'mock-key-not-real'};
const PR=22, ID=555, COMMENT=666;
const ROOT=K.ROOT, REVIEW=ROOT+'/pulls/'+PR+'/reviews', APPPATH='/app/installations/'+K.INSTALLATION_ID;
function command(p) {
  const bytes=Buffer.from(R.encode(p));
  return '/grace-reviewer publish digest='+R.hash(bytes)+' packet='+bytes.toString('base64url');
}
function fixture(options={}){
  const pkt={schema:2,repo:K.REPO,pr:PR,head:H,base:B,tree:T,reviewer:'gpt-6.3-astra-ultra',
    registration:structuredClone(K.REGISTRATION),
    mode:'setup',verdict:'APPROVE',reviewed_at:new Date(NOW-2000).toISOString(),
    evidence_sha256:'e'.repeat(64),findings:[],
    body:'Independently reviewed exact source, actual CI, and system impact.',workflow_runs:{ci:101,validator:102},
    nonce:'f'.repeat(32),...options.packet};
  const comment={id:COMMENT,user:{...owner},author_association:'OWNER',created_at:STAMP,updated_at:STAMP,
    issue_url:'https://api.github.com'+ROOT+'/issues/'+PR,body:command(pkt)};
  const env={GITHUB_EVENT_NAME:'issue_comment',GITHUB_REPOSITORY:K.REPO,GITHUB_REPOSITORY_ID:String(K.RID),
    GITHUB_REF:'refs/heads/main',GITHUB_SHA:B,GITHUB_RUN_ATTEMPT:'1',
    GITHUB_ACTOR:'jlee-ax',GITHUB_ACTOR_ID:String(K.OWNER_ID),GITHUB_RUN_ID:'555001'};
  const event={action:'created',repository:{id:K.RID,full_name:K.REPO,owner:{...owner},default_branch:'main'},
    sender:{...owner},issue:{id:ID,number:PR,pull_request:{url:'https://api.github.com'+ROOT+'/pulls/'+PR}},
    comment:structuredClone(comment)};
  const pr={number:PR,id:ID,state:'open',merged:false,mergeable:true,merge_commit_sha:MERGE,
    head:{sha:H,ref:pkt.mode==='routine'?'grace/candidate-'+'a'.repeat(32):'grace/setup-check',repo:{id:K.RID}},
    base:{sha:B,ref:'main',repo:{id:K.RID}},
    user:pkt.mode==='routine'?{...M.BOT,type:'Bot'}:{...owner}};
  const branch={name:'main',protected:true,commit:{sha:B}};
  const commit={sha:H,tree:{sha:T},parents:[{sha:B}]};
  const merge={sha:MERGE,tree:{sha:T},parents:[{sha:B},{sha:H}]};
  const rules=[
    {type:'deletion'},{type:'non_fast_forward'},{type:'pull_request',parameters:structuredClone(M.PULL_PARAMETERS)},
    {type:'required_status_checks',parameters:{strict_required_status_checks_policy:true,do_not_enforce_on_create:false,
      required_status_checks:M.REQUIRED.map(context=>({context,integration_id:M.ACTIONS_ID}))}}
  ];
  const ruleset={id:M.RULESET_ID,target:'branch',source_type:'Repository',source:K.REPO,enforcement:'active',
    updated_at:new Date(M.RULESET_UPDATED).toISOString(),conditions:{ref_name:{include:['refs/heads/main'],exclude:[]}},
    bypass_actors:[],current_user_can_bypass:'never',rules:structuredClone(rules)};
  const effective=rules.map(x=>({...structuredClone(x),ruleset_id:M.RULESET_ID,ruleset_source_type:'Repository',ruleset_source:K.REPO}));
  const runs=[{id:101,workflow_id:C.CI_ID,path:C.CI_PATH,run_number:10,run_attempt:1,check_suite_id:1001},
    {id:102,workflow_id:C.VALIDATOR_ID,path:C.VALIDATOR_PATH,run_number:11,run_attempt:1,check_suite_id:1002}].map(x=>
    ({...x,repository:{id:K.RID},head_repository:{id:K.RID},head_sha:H,event:'pull_request',status:'completed',
      conclusion:'success',pull_requests:[{number:PR,id:ID,head:structuredClone(pr.head),base:structuredClone(pr.base)}]}));
  const jobs=runs.map((run,i)=>(i===0?C.JOBS:C.VALIDATOR_JOBS).map((name,k)=>({
    id:200+i*10+k,name,head_sha:H,run_id:run.id,run_attempt:run.run_attempt,status:'completed',conclusion:'success',
    steps:(i===0?C.STEPS[name]:C.VALIDATOR_STEPS).map(name=>({name,status:'completed',conclusion:'success'}))})));
  const checks=jobs.flatMap((group,i)=>group.map(j=>({id:j.id,name:j.name,head_sha:H,app:{id:M.ACTIONS_ID},
    status:'completed',conclusion:'success',check_suite:{id:runs[i].check_suite_id},
    details_url:'https://github.com/'+K.REPO+'/actions/runs/'+runs[i].id+'/job/'+j.id})));
  const f={pkt,comment,env,event,pr,branch,commit,merge,ruleset,effective,runs,jobs,checks,
    history:[comment],reviews:[],posts:[],calls:[],keyReads:0,faults:new Set(),
    app:{id:K.APP_ID,slug:K.APP_SLUG,owner:{...owner,type:'User'},public:false,installations_count:1,
      events:[],permissions:{...K.PERMISSIONS}},
    install:{id:K.INSTALLATION_ID,app_id:K.APP_ID,app_slug:K.APP_SLUG,account:{...owner,type:'User'},
      target_id:K.OWNER_ID,target_type:'User',repository_selection:'selected',
      suspended_at:null,suspended_by:null,events:[],permissions:{...K.PERMISSIONS}},
    publicControl:{id:M.ACTIONS_ID,slug:'github-actions'},publicLookup:null,
    minted:{token:creds.token,expires_at:new Date(NOW+3600000).toISOString(),permissions:{...K.PERMISSIONS}},
    repos:{total_count:1,repositories:[{id:K.RID,full_name:K.REPO}]}};
  f.installations=[structuredClone(f.install)];
  f.currentRun={id:Number(env.GITHUB_RUN_ID),workflow_id:K.REVIEW_WORKFLOW_ID,path:K.REVIEW_WORKFLOW_PATH,
    display_title:'Grace reviewer PR '+PR+' comment '+COMMENT,event:'issue_comment',head_sha:B,head_branch:'main',
    repository:{id:K.RID},head_repository:{id:K.RID},actor:{...owner},triggering_actor:{...owner},run_attempt:1,
    status:'in_progress',conclusion:null,run_started_at:STAMP};
  f.runHistory=()=>({total_count:1,workflow_runs:[structuredClone(f.currentRun)]});
  f.get=async full=>{
    f.calls.push(['READ',full]);
    const sub=full.slice(ROOT.length);
    if(sub==='/issues/comments/'+COMMENT)return structuredClone(f.comment);
    if(sub==='/actions/runs/'+f.currentRun.id)return structuredClone(f.currentRun);
    if(sub==='/actions/workflows/'+K.REVIEW_WORKFLOW_ID+'/runs?event=issue_comment&head_sha='+B+'&per_page=100&page=1')return f.runHistory();
    if(sub==='/issues/'+PR+'/comments?per_page=100&page=1')return structuredClone(f.history);
    if(sub==='/pulls/'+PR){
      const p=structuredClone(f.pr);
      if(f.faults.has('stale_after_post')&&f.posts.length)p.head.sha='9'.repeat(40);
      if(f.faults.has('stale_after_mint')&&f.calls.some(x=>x[0]==='POST'&&x[1].includes('/access_tokens')))p.head.sha='9'.repeat(40);
      return p;
    }
    if(sub==='/branches/main')return structuredClone(f.branch);
    if(sub==='/git/commits/'+H)return structuredClone(f.commit);
    if(sub==='/git/commits/'+MERGE)return structuredClone(f.merge);
    for(const ref of [H,B])for(const [file,blob] of Object.entries(C.PROTECTED_BLOBS)){
      if(sub==='/contents/'+file+'?ref='+ref)return {type:'file',sha:f.faults.has('ci_blob')&&ref===H?'0'.repeat(40):blob};
    }
    if(sub==='/actions/workflows/'+C.CI_ID)return {id:C.CI_ID,path:C.CI_PATH,name:'CI',state:'active'};
    if(sub==='/actions/workflows/'+C.VALIDATOR_ID)return {id:C.VALIDATOR_ID,path:C.VALIDATOR_PATH,
      name:'Grace maintainer validator tests',state:f.faults.has('workflow_disabled')?'disabled_manually':'active'};
    if(sub==='/actions/runs?event=pull_request&head_sha='+H+'&per_page=100')
      return {total_count:f.runs.length,workflow_runs:structuredClone(f.runs)};
    for(const [i,run] of f.runs.entries())if(sub==='/actions/runs/'+run.id+'/attempts/'+run.run_attempt+'/jobs?per_page=100')
      return {total_count:f.jobs[i].length,jobs:structuredClone(f.jobs[i])};
    if(sub==='/commits/'+H+'/check-runs?filter=all&per_page=100')
      return {total_count:f.checks.length,check_runs:structuredClone(f.checks)};
    if(sub==='/rulesets/'+M.RULESET_ID)return structuredClone(f.ruleset);
    if(sub==='/rules/branches/main?per_page=100&page=1')return structuredClone(f.effective);
    if(full===REVIEW+'?per_page=100')return structuredClone(f.reviews);
    if(full===REVIEW+'/123'){
      const r=structuredClone(f.reviews[0]);
      if(f.faults.has('wrong_actor_after_post'))r.user.login=M.BOT.login;
      return r;
    }
    throw Error('unexpected read '+sub);
  };
  f.request=async(method,p,credential,data)=>{
    f.calls.push([method,p]);
    if(method==='GET'&&p==='/app'){assert.equal(credential,creds.jwt);return structuredClone(f.app);}
    if(method==='GET'&&p===K.PUBLIC_CONTROL){assert.equal(credential,undefined);return structuredClone(f.publicControl);}
    if(method==='GET'&&p===K.PUBLIC_LOOKUP){assert.equal(credential,undefined);return structuredClone(f.publicLookup);}
    if(method==='GET'&&p===K.APP_INSTALLATIONS){assert.equal(credential,creds.jwt);return structuredClone(f.installations);}
    if(method==='GET'&&p===APPPATH){assert.equal(credential,creds.jwt);return structuredClone(f.install);}
    if(method==='POST'&&p===APPPATH+'/access_tokens'){
      assert.equal(credential,creds.jwt);assert.deepEqual(data,{repository_ids:[K.RID],permissions:K.PERMISSIONS});
      if(f.faults.has('lost_mint'))throw new R.ReviewError('API_TRANSPORT_UNCERTAIN');
      return structuredClone(f.minted);
    }
    if(method==='GET'&&p==='/installation/repositories?per_page=100'){
      assert.equal(credential,creds.token);return structuredClone(f.repos);
    }
    if(method==='POST'&&p===REVIEW){
      assert.equal(credential,creds.token);
      assert.equal(data.commit_id,H);
      f.posts.push(structuredClone(data));
      const review={id:123,commit_id:H,state:K.MODE[data.event],body:data.body,user:{...reviewer},
        submitted_at:new Date(NOW).toISOString()};
      f.reviews.push(review);
      if(f.faults.has('lost_response'))throw new R.ReviewError('API_TRANSPORT_UNCERTAIN');
      return structuredClone(review);
    }
    if(method==='DELETE'&&p==='/installation/token'){
      assert.equal(credential,creds.token);
      if(f.faults.has('revoke_fail'))throw new R.ReviewError('API_HTTP_503');
      return null;
    }
    throw Error('unexpected app request '+method+' '+p);
  };
  f.ctx={env,event,get:full=>f.get(full),request:(...args)=>f.request(...args),
    now:()=>NOW,keyProvider:()=>{f.keyReads++;return creds.key;},sign:key=>{assert.equal(key,creds.key);return creds.jwt;}};
  return f;
}
const has=(f,method,path)=>f.calls.some(x=>x[0]===method&&x[1]===path);
const revoked=f=>has(f,'DELETE','/installation/token');
const check=(f,code)=>assert.rejects(R.publish(f.ctx),{message:code});
test('reviewer: exact initial preflight needs no key and writes no review',async()=>{
  const f=fixture();const p=await R.preflight(f.ctx);
  assert.equal(p.head,H);assert.equal(p.base,B);assert.equal(p.tree,T);assert.equal(f.keyReads,0);
  assert.ok(f.calls.every(x=>x[0]==='READ'));assert.equal(f.posts.length,0);
});
test('reviewer: one official exact-head APPROVE, constrained token, revoked before readback',async()=>{
  const f=fixture();const o=await R.publish(f.ctx);
  assert.equal(o.result,'PUBLISHED');assert.equal(o.head,H);assert.equal(o.reviewId,123);assert.equal(f.keyReads,1);
  assert.equal(f.posts.length,1);assert.equal(f.posts[0].event,'APPROVE');assert.equal(f.posts[0].commit_id,H);
  assert.equal(f.posts[0].body.split('\n')[0],'Independent release-candidate review — GPT-6.3 Astra Ultra.');
  const i=f.calls.findIndex(c=>c[0]==='DELETE'),j=f.calls.findIndex(c=>c[0]==='READ'&&c[1]===REVIEW+'/123');
  assert.ok(i>=0&&j>i);assert.equal(f.calls.filter(c=>c[0]==='POST'&&c[1]===REVIEW).length,1);
});
test('reviewer: independently judged routine bot PR uses separate App and exact head',async()=>{
  const f=fixture({packet:{mode:'routine'}});const o=await R.publish(f.ctx);
  assert.equal(o.result,'PUBLISHED');assert.equal(f.pr.user.id,M.BOT.id);assert.notEqual(f.pr.user.id,K.BOT_ID);
});
test('reviewer: REQUEST_CHANGES with explicit blocker does not require green CI',async()=>{
  const f=fixture({packet:{verdict:'REQUEST_CHANGES',findings:['Actual isolated reproduction of blocked lifecycle.'],
    workflow_runs:{ci:null,validator:null}}});
  f.runs[0].conclusion='failure';const o=await R.publish(f.ctx);
  assert.equal(o.result,'PUBLISHED');assert.equal(f.posts[0].event,'REQUEST_CHANGES');assert.ok(revoked(f));
});
test('reviewer: same already confirmed decision is read-only and no mint or re-post',async()=>{
  const f=fixture();await R.publish(f.ctx);f.calls=[];const o=await R.publish(f.ctx);
  assert.equal(o.result,'ALREADY_PUBLISHED');assert.equal(f.posts.length,1);assert.equal(f.keyReads,1);
  assert.ok(f.calls.every(x=>x[0]==='READ'));
});
for(const [label,change] of [['head',{nonce:'1'.repeat(32)}],['nonce',{head:'9'.repeat(40)}]]){
  test('reviewer: previous model still reserves the same '+label,async()=>{
    const f=fixture();
    f.history.push({...f.comment,id:COMMENT-1,body:command({...f.pkt,...change,reviewer:'gpt-6.2-astra-ultra'})});
    await check(f,'EARLIER_DISPATCH_DO_NOT_REPEAT');
    assert.equal(f.keyReads,0);assert.equal(f.posts.length,0);
  });
}
test('reviewer: separate authenticated original comment expected; same-head new dispatch is not a replay authorization',async()=>{
  const f=fixture();f.history.push({...structuredClone(f.comment),id:COMMENT-1});
  await check(f,'EARLIER_DISPATCH_DO_NOT_REPEAT');assert.equal(f.keyReads,0);assert.equal(f.posts.length,0);
});
for(const [name,mutate,code] of [
  ['wrong sender',f=>f.event.sender.id=99,'EVENT_OWNER_REPO_OR_REF'],
  ['wrong actor',f=>f.env.GITHUB_ACTOR_ID='99','EVENT_OWNER_REPO_OR_REF'],
  ['not created',f=>f.event.action='edited','EVENT_OWNER_REPO_OR_REF'],
  ['rerun',f=>f.env.GITHUB_RUN_ATTEMPT='2','EVENT_OWNER_REPO_OR_REF'],
  ['non-main ref',f=>f.env.GITHUB_REF='refs/heads/feature','EVENT_OWNER_REPO_OR_REF'],
  ['wrong event main SHA',f=>f.env.GITHUB_SHA='9'.repeat(40),'EVENT_TUPLE_CONFLICT'],
  ['fork repo',f=>f.event.repository.id=333,'EVENT_OWNER_REPO_OR_REF'],
  ['owner change',f=>f.event.repository.owner.id=42,'EVENT_OWNER_REPO_OR_REF'],
  ['nonowner comment',f=>f.event.comment.user.id=42,'COMMAND_NOT_OWNER_OR_EDITED'],
  ['edited comment',f=>f.event.comment.updated_at=new Date(NOW).toISOString(),'COMMAND_NOT_OWNER_OR_EDITED'],
  ['expired command',f=>f.event.comment.created_at=new Date(NOW-K.TTL-1).toISOString(),'COMMAND_EXPIRED'],
  ['mismatched dispatch hash',f=>f.event.comment.body=f.event.comment.body.replace(/digest=([0-9a-f])/,(m,x)=>'digest='+(x==='9'?'8':'9')),'COMMAND_DIGEST_INVALID'],
  ['mutated original API comment',f=>f.comment.body+=' ','COMMAND_CHANGED'],
  ['missing comment history',f=>f.history=[],'DISPATCH_HISTORY_INCOMPLETE'],
  ['stale head',f=>f.pr.head.sha='9'.repeat(40),'PR_TUPLE_OR_AUTHOR'],
  ['reviewer own PR',f=>f.pr.user={...reviewer},'PR_TUPLE_OR_AUTHOR'],
  ['stale base',f=>f.branch.commit.sha='9'.repeat(40),'MAIN_CHANGED_OR_UNPROTECTED'],
  ['unprotected base',f=>f.branch.protected=false,'MAIN_CHANGED_OR_UNPROTECTED'],
  ['head tree differs',f=>f.commit.tree.sha='9'.repeat(40),'HEAD_TREE_OR_PARENT'],
  ['head parent differs',f=>f.commit.parents=[{sha:'9'.repeat(40)}],'HEAD_TREE_OR_PARENT'],
  ['tested merge tree differs',f=>f.merge.tree.sha='9'.repeat(40),'TESTED_MERGE_TREE_CONFLICT'],
  ['rules changed',f=>f.ruleset.bypass_actors=[{}],'RULESET_NOT_PINNED_OR_BYPASS'],
  ['CI policy changed',f=>f.faults.add('ci_blob'),'CI_DEFINITION_OR_LOCK_CHANGED'],
  ['validator disabled',f=>f.faults.add('workflow_disabled'),'WORKFLOW_IDENTITY'],
  ['older success not latest',f=>f.runs.push({...f.runs[0],id:999,run_number:99,conclusion:'failure'}),'CI_RUN_NOT_EXACT_SUCCESS'],
  ['CI run wrong base',f=>f.runs[0].pull_requests[0].base.sha='9'.repeat(40),'CI_RUN_TUPLE_CONFLICT'],
  ['CI job skipped critical step',f=>f.jobs[0][1].steps.at(-1).conclusion='skipped','CI_REQUIRED_STEP_FAILED_OR_SKIPPED'],
  ['forged green check',f=>f.checks[0].app.id=44,'CHECK_RUN_MISSING_FORGED_OR_NEWER'],
  ['newer pending check',f=>f.checks.push({...f.checks[0],id:999,status:'queued'}),'CHECK_RUN_MISSING_FORGED_OR_NEWER']
]){
  test('reviewer: refuse '+name+' before reading key',async()=>{
    const f=fixture();mutate(f);await check(f,code);assert.equal(f.keyReads,0);assert.equal(f.posts.length,0);
  });
}
for(const [name,pkt,code] of [
  ['previous reviewer model',{reviewer:'gpt-6.2-astra-ultra'},'PACKET_FIELDS_OR_IDENTITY'],
  ['wrong reasoning effort',{reviewer:'gpt-6.3-astra-max'},'PACKET_FIELDS_OR_IDENTITY'],
  ['wrong model',{reviewer:'developer'},'PACKET_FIELDS_OR_IDENTITY'],
  ['owner verdict claims approval with blocker',{findings:['This is a demonstrated blocker.']},'VERDICT_BLOCKER_CONFLICT'],
  ['request changes without blocker',{verdict:'REQUEST_CHANGES',workflow_runs:{ci:null,validator:null}},'VERDICT_BLOCKER_CONFLICT'],
  ['stale review',{reviewed_at:new Date(NOW-K.REVIEW_TTL-1).toISOString()},'REVIEW_STALE_OR_FUTURE'],
  ['malformed review hash',{evidence_sha256:'x'.repeat(64)},'PACKET_FIELDS_OR_IDENTITY'],
  ['future review',{reviewed_at:new Date(NOW+1).toISOString()},'REVIEW_STALE_OR_FUTURE']
]){
  test('reviewer: '+name+' rejected',async()=>{const f=fixture({packet:pkt});await check(f,code);assert.equal(f.keyReads,0);});
}
for(const [name,mutate,code,shouldRevoke,posts] of [
  ['app identity conflict',f=>f.app.id=333,'APP_IDENTITY_SCOPE',false,0],
  ['app contents write',f=>f.app.permissions.contents='write','APP_PERMISSION_OR_EVENT_SCOPE',false,0],
  ['installation all repositories',f=>f.install.repository_selection='all','APP_INSTALLATION_SCOPE',false,0],
  ['mint response lost',f=>f.faults.add('lost_mint'),'TOKEN_MINT_UNCERTAIN_DO_NOT_REPEAT',false,0],
  ['token expanded scope',f=>f.minted.permissions.contents='write','APP_TOKEN_SCOPE_OR_EXPIRY',true,0],
  ['token expiry too long',f=>f.minted.expires_at=new Date(NOW+90*60000).toISOString(),'APP_TOKEN_SCOPE_OR_EXPIRY',true,0],
  ['token includes another repo',f=>f.repos.total_count=2,'APP_TOKEN_REPOSITORY_SCOPE',true,0],
  ['head moved after mint',f=>f.faults.add('stale_after_mint'),'PR_TUPLE_OR_AUTHOR',true,0],
  ['head moved after review',f=>f.faults.add('stale_after_post'),'PR_TUPLE_OR_AUTHOR',true,1],
  ['wrong actor readback',f=>f.faults.add('wrong_actor_after_post'),'REVIEW_READBACK_CONFLICT_DO_NOT_REPEAT',true,1],
  ['lost review response',f=>f.faults.add('lost_response'),'REVIEW_POST_UNCERTAIN_DO_NOT_REPEAT',true,1],
  ['revoke failure',f=>f.faults.add('revoke_fail'),'TOKEN_REVOCATION_UNCONFIRMED_DO_NOT_REPEAT',true,1],
]){
  test('reviewer: '+name+' fail closed and no replay',async()=>{
    const f=fixture();mutate(f);await check(f,code);assert.equal(revoked(f),shouldRevoke);assert.equal(f.posts.length,posts);
  });
}
test('reviewer: conflicting earlier review on same head is rejected pre-mint',async()=>{
  const f=fixture();f.reviews.push({id:123,commit_id:H,user:{...reviewer},body:'different content',
    state:'CHANGES_REQUESTED',submitted_at:STAMP});
  await check(f,'CONFLICTING_REVIEW_FOR_HEAD');assert.equal(f.keyReads,0);
});
test('reviewer: app JWT signed with test-only RSA and issuer pinned',()=>{
  const {privateKey,publicKey}=crypto.generateKeyPairSync('rsa',{modulusLength:2048});
  const pem=privateKey.export({type:'pkcs8',format:'pem'});
  const token=R.jwtForKey(pem,NOW);const [header,payload,signature]=token.split('.');
  assert.deepEqual(JSON.parse(Buffer.from(header,'base64url').toString()),{alg:'RS256',typ:'JWT'});
  const claim=JSON.parse(Buffer.from(payload,'base64url').toString());
  assert.equal(claim.iss,String(K.APP_ID));assert.equal(claim.exp-claim.iat,600);
  assert.ok(crypto.verify('RSA-SHA256',Buffer.from(header+'.'+payload),publicKey,Buffer.from(signature,'base64url')));
});
test('reviewer: hardcoded App identity pins cannot be overridden by env',()=>{
  assert.deepEqual(R.configFromEnv({GRACE_REVIEWER_INSTALLATION_ID:'1',GRACE_REVIEWER_BOT_ID:'1'}),
    {installationId:K.INSTALLATION_ID,botId:K.BOT_ID});
});
test('reviewer: real transport allowlist rejects all merge, other-repo, and broadened-token routes before network',async()=>{
  let called=0;const request=R.makeRequest(async()=>{called++;throw Error('network forbidden');});
  for(const [method,p,data,code] of [
    ['PUT',ROOT+'/pulls/22/merge',{},'REVIEWER_ROUTE_DENIED'],
    ['PATCH',ROOT+'/pulls/22',{},'REVIEWER_ROUTE_DENIED'],
    ['POST',ROOT+'/git/refs',{},'REVIEWER_ROUTE_DENIED'],
    ['POST','/repos/jlee-ax/AI-Olympiad/pulls/1/reviews',{},'REVIEWER_ROUTE_DENIED'],
    ['GET','/app/installations/42',undefined,'REVIEWER_ROUTE_DENIED'],
    ['GET','/app/installations?per_page=100&page=2',undefined,'REVIEWER_ROUTE_DENIED'],
    ['GET','/app/installations',undefined,'REVIEWER_ROUTE_DENIED'],
    ['GET','/apps/other',undefined,'REVIEWER_ROUTE_DENIED'],
    ['GET',K.PUBLIC_CONTROL,undefined,'PUBLIC_PROBE_CREDENTIAL_DENIED'],
    ['GET',K.PUBLIC_LOOKUP,undefined,'PUBLIC_PROBE_CREDENTIAL_DENIED'],
    ['POST','/app/installations/42/access_tokens',{},'REVIEWER_ROUTE_DENIED'],
    ['POST',APPPATH+'/access_tokens',{repository_ids:[K.RID,42],permissions:K.PERMISSIONS},'TOKEN_MINT_SCOPE_INVALID'],
    ['POST',APPPATH+'/access_tokens',{repository_ids:[K.RID],permissions:{...K.PERMISSIONS,contents:'write'}},'TOKEN_MINT_SCOPE_INVALID'],
    ['POST',REVIEW,{event:'APPROVE',body:'x',commit_id:'y'},'REVIEW_POST_BODY_INVALID'],
    ['GET',ROOT+'/contents/../private?ref='+H,undefined,'REVIEWER_ROUTE_DENIED']
  ])await assert.rejects(request(method,p,'fake',data),{message:code});
  assert.equal(called,0);
});
test('reviewer: actual transport uses HTTPS, no redirect and commit-bound body',async()=>{
  let n=0;const request=R.makeRequest(async(url,opt)=>{
    n++;assert.equal(url,'https://api.github.com'+REVIEW);assert.equal(opt.redirect,'error');
    assert.equal(opt.method,'POST');assert.deepEqual(JSON.parse(opt.body),{event:'APPROVE',body:'body',commit_id:H});
    return new Response(JSON.stringify({id:123}),{status:200});
  });
  assert.deepEqual(await request('POST',REVIEW,'fake',{event:'APPROVE',body:'body',commit_id:H}),{id:123});
  assert.equal(n,1);
});
test('reviewer: workflow main-only no candidate checkout, secret only at final publisher, all scripts trusted SHA',()=>{
  const yaml=fs.readFileSync(path.join(__dirname,'../workflows/grace-reviewer-live.yml'),'utf8');
  assert.match(yaml,/issue_comment:\s+types: \[created\]/);
  assert.doesNotMatch(yaml,/^[ \t]*(?:pull_request_target|pull_request|uses|cache):|actions\/checkout/m);
  assert.match(yaml,/github\.ref == 'refs\/heads\/main'/);
  assert.match(yaml,/github\.run_attempt == '1'/);
  assert.match(yaml,/environment: grace-reviewer/);
  assert.match(yaml,/group: grace-reviewer-jupyter\s+cancel-in-progress: false/);
  assert.equal((yaml.match(/secrets\.GRACE_REVIEWER_PRIVATE_KEY/g)||[]).length,1);
  assert.equal((yaml.match(/grace-reviewer-publisher\.cjs" preflight/g)||[]).length,1);
  assert.equal((yaml.match(/grace-reviewer-publisher\.cjs" public-preflight/g)||[]).length,1);
  assert.match(yaml,/run-name: Grace reviewer PR \$\{\{ github\.event\.issue\.number \}\} comment \$\{\{ github\.event\.comment\.id \}\}/);
  assert.match(yaml,/startsWith\(github\.event\.comment\.body, '\/grace-reviewer resume '\)/);
  assert.match(yaml,/outputs:\s+visibility_proof: \$\{\{ steps\.visibility_proof\.outputs\.visibility_proof \}\}/);
  assert.match(yaml,/GRACE_PUBLIC_PROOF: \$\{\{ needs\.preflight\.outputs\.visibility_proof \}\}/);
  assert.equal((yaml.match(/grace-reviewer-publisher\.cjs" publish/g)||[]).length,1);
  assert.equal((yaml.match(/\?ref=\$GITHUB_SHA/g)||[]).length,2);
  assert.doesNotMatch(yaml,/contents: write|pull-requests: write|issues: write|id-token: write/);
  const blocks=[...yaml.matchAll(/        run: \|\n((?:          .*\n)+)/g)];
  assert.equal(blocks.length,2);
  for(const b of blocks)assert.equal(spawnSync('bash',['-n'],{input:b[1],encoding:'utf8'}).status,0);
});

test('reviewer: obvious private-key or token text blocked before public dispatch',async()=>{
  const key=crypto.generateKeyPairSync('rsa',{modulusLength:2048}).privateKey.export({type:'pkcs8',format:'pem'});
  const f=fixture({packet:{body:'Synthetic key generated for this test: '+key}});
  await check(f,'REVIEW_TEXT_INVALID');assert.equal(f.keyReads,0);
});
test('reviewer: real HTTP allowlist traverses every positive exact workflow and App route with mock responses',async()=>{
  const f=fixture();
  const request=R.makeRequest(async(url,options)=>{
    const p=url.slice('https://api.github.com'.length);
    assert.ok(url.startsWith('https://api.github.com/'));
    assert.equal(options.redirect,'error');
    const token=options.headers.Authorization?.slice('Bearer '.length);
    let payload,status;
    if(options.method==='GET'&&token==='read-only-fixture'){
      payload=await f.get(p);status=200;
    }else{
      payload=await f.request(options.method,p,token,options.body===undefined?undefined:JSON.parse(options.body));
      status=p===K.PUBLIC_LOOKUP?404:options.method==='DELETE'?204:options.method==='POST'&&p.endsWith('/access_tokens')?201:200;
    }
    return new Response(status===204?null:JSON.stringify(payload),{status});
  });
  const outcome=await R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')});
  assert.equal(outcome.result,'PUBLISHED');assert.equal(f.posts.length,1);assert.ok(revoked(f));
});

test('reviewer: documented authenticated App response can omit the public field',async()=>{
  const f=fixture();delete f.app.public;delete f.app.installations_count;
  const outcome=await R.publish(f.ctx);
  assert.equal(outcome.result,'PUBLISHED');assert.equal(f.posts.length,1);assert.ok(revoked(f));
});

// The owner dispatch binds registration attestation independently of the
// review evidence. Version 1 cannot publish but must still prevent replay.
const rewritePacket=(f,p)=>{
  f.comment.body=command(p);f.event.comment.body=f.comment.body;
};
const noMint=f=>{
  assert.equal(has(f,'POST',APPPATH+'/access_tokens'),false);
  assert.equal(f.posts.length,0);assert.equal(revoked(f),false);
};
for(const [name,mutate,code] of [
  ['legacy v1',p=>{p.schema=1;delete p.registration;},'PACKET_FIELDS_OR_IDENTITY'],
  ['missing attestation',p=>delete p.registration,'PACKET_FIELDS_OR_IDENTITY'],
  ['public registration',p=>p.registration.visibility='public','OWNER_REGISTRATION_ATTESTATION'],
  ['missing visibility',p=>delete p.registration.visibility,'OWNER_REGISTRATION_ATTESTATION'],
  ['ill-typed visibility',p=>p.registration.visibility=false,'OWNER_REGISTRATION_ATTESTATION'],
  ['wrong App',p=>p.registration.app_id=9,'OWNER_REGISTRATION_ATTESTATION'],
  ['wrong App slug',p=>p.registration.app_slug='other','OWNER_REGISTRATION_ATTESTATION'],
  ['wrong owner',p=>p.registration.owner_id=9,'OWNER_REGISTRATION_ATTESTATION'],
  ['wrong installation',p=>p.registration.installation_id=9,'OWNER_REGISTRATION_ATTESTATION'],
  ['all repositories',p=>p.registration.repository_selection='all','OWNER_REGISTRATION_ATTESTATION'],
  ['active webhook',p=>p.registration.webhook_active=true,'OWNER_REGISTRATION_ATTESTATION'],
  ['missing webhook attestation',p=>delete p.registration.webhook_active,'OWNER_REGISTRATION_ATTESTATION'],
  ['ill-typed webhook state',p=>p.registration.webhook_active='false','OWNER_REGISTRATION_ATTESTATION'],
  ['extra repo',p=>p.registration.repository_ids.push(4),'OWNER_REGISTRATION_ATTESTATION'],
  ['missing repo',p=>p.registration.repository_ids.pop(),'OWNER_REGISTRATION_ATTESTATION'],
  ['duplicate repo',p=>p.registration.repository_ids[2]=K.RID,'OWNER_REGISTRATION_ATTESTATION'],
  ['malformed repo list',p=>p.registration.repository_ids=p.registration.repository_ids.join(','),'OWNER_REGISTRATION_ATTESTATION'],
  ['unknown registration field',p=>p.registration.extra=true,'OWNER_REGISTRATION_ATTESTATION']
])test('reviewer: owner registration '+name+' denied without key',async()=>{
  const f=fixture();mutate(f.pkt);rewritePacket(f,f.pkt);
  await check(f,code);assert.equal(f.keyReads,0);noMint(f);
});
for(const [name,head,nonce,accepted] of [
  ['same head',H,'0'.repeat(32),false],
  ['same nonce','0'.repeat(40),'f'.repeat(32),false],
  ['different head and nonce','0'.repeat(40),'0'.repeat(32),true]
])test('reviewer: legacy v1 dispatch history '+name,async()=>{
  const f=fixture();const prior={...structuredClone(f.pkt),schema:1,head,nonce};delete prior.registration;
  f.history.push({...structuredClone(f.comment),id:COMMENT-1,body:command(prior)});
  if(accepted){assert.equal((await R.publish(f.ctx)).result,'PUBLISHED');assert.equal(f.posts.length,1);}
  else{await check(f,'EARLIER_DISPATCH_DO_NOT_REPEAT');assert.equal(f.keyReads,0);noMint(f);}
});
for(const [label,value] of [['true',true],['null',null],['string false','false'],['numeric zero',0],['array',[]],['object',{}],['undefined own field',undefined]]){
  test('reviewer: explicit App visibility '+label+' is not absence',async()=>{
    const f=fixture();f.app.public=value;await check(f,'APP_VISIBILITY_CONFLICT');noMint(f);
  });
}
for(const [label,mutate,code] of [
  ['slug',a=>a.slug='other','APP_IDENTITY_SCOPE'],['owner id',a=>a.owner.id=9,'APP_IDENTITY_SCOPE'],
  ['owner type',a=>a.owner.type='Organization','APP_IDENTITY_SCOPE'],
  ['extra permission',a=>a.permissions.issues='write','APP_PERMISSION_OR_EVENT_SCOPE'],
  ['missing metadata',a=>delete a.permissions.metadata,'APP_PERMISSION_OR_EVENT_SCOPE'],
  ['missing events',a=>delete a.events,'APP_PERMISSION_OR_EVENT_SCOPE'],
  ['subscribed event',a=>a.events=['pull_request'],'APP_PERMISSION_OR_EVENT_SCOPE'],
  ['malformed events',a=>a.events='', 'APP_PERMISSION_OR_EVENT_SCOPE'],
  ['zero installations',a=>a.installations_count=0,'APP_INSTALLATION_COUNT_SCOPE'],
  ['extra installations',a=>a.installations_count=2,'APP_INSTALLATION_COUNT_SCOPE'],
  ['malformed count',a=>a.installations_count='1','APP_INSTALLATION_COUNT_SCOPE']
])test('reviewer: App '+label+' conflict denied pre-mint',async()=>{
  const f=fixture();mutate(f.app);await check(f,code);noMint(f);
});
for(const [label,make] of [
  ['empty',()=>[]],['extra account',i=>[i,{...i,id:9}]],['duplicate',i=>[i,i]],
  ['unexpected object',i=>({total_count:1,installations:[i]})],['null',()=>null]
])test('reviewer: installation list '+label+' denied pre-mint',async()=>{
  const f=fixture();f.installations=make(f.install);await check(f,'APP_INSTALLATION_LIST_SCOPE');noMint(f);
});
for(const [label,mutate] of [
  ['installation id',i=>i.id=9],['App id',i=>i.app_id=9],['App slug',i=>i.app_slug='other'],
  ['account id',i=>i.account.id=9],['account login',i=>i.account.login='other'],
  ['account type',i=>i.account.type='Organization'],['target id',i=>i.target_id=9],
  ['target type',i=>i.target_type='Organization'],['repository selection',i=>i.repository_selection='all'],
  ['suspended',i=>i.suspended_at=STAMP],['suspended actor',i=>i.suspended_by=owner],
  ['missing suspended state',i=>delete i.suspended_at],['missing suspended actor',i=>delete i.suspended_by],
  ['event subscription',i=>i.events=['issues']],
  ['missing events',i=>delete i.events],['extra permission',i=>i.permissions.actions='write'],
  ['wrong permission',i=>i.permissions.pull_requests='read']
])for(const [origin,code] of [['list','APP_INSTALLATION_LIST_SCOPE'],['detail','APP_INSTALLATION_SCOPE']]){
  test('reviewer: '+origin+' '+label+' rejects before mint',async()=>{
    const f=fixture();mutate(origin==='list'?f.installations[0]:f.install);
    await check(f,code);noMint(f);
  });
}
test('reviewer: unexpected public control identity rejects pre-mint',async()=>{
  const f=fixture();f.publicControl.id=9;await check(f,'PUBLIC_PROBE_CONTROL');noMint(f);
});
test('reviewer: unexpected public lookup object rejects pre-mint',async()=>{
  const f=fixture();f.publicLookup={id:K.APP_ID};await check(f,'PUBLIC_PROBE_CONFLICT');noMint(f);
});
// Use the real request wrapper against in-memory responses: HTTP status,
// pagination completeness, and credential omission must hold at the boundary.
function mockHTTP(f,overrides={}){
  return R.makeRequest(async(url,opt)=>{
    const p=url.slice('https://api.github.com'.length);
    assert.equal(opt.redirect,'error');assert.equal(opt.headers['X-GitHub-Api-Version'],'2022-11-28');
    if(p===K.PUBLIC_CONTROL||p===K.PUBLIC_LOOKUP)assert.equal(Object.hasOwn(opt.headers,'Authorization'),false);
    if(p===K.APP_INSTALLATIONS)assert.equal(opt.headers.Authorization,'Bearer '+creds.jwt);
    if(Object.hasOwn(overrides,p)){
      const o=overrides[p];if(o.transportError)throw Error('synthetic timeout');
      return new Response(JSON.stringify(o.body??{}),{status:o.status,headers:o.headers});
    }
    const token=opt.headers.Authorization?.slice('Bearer '.length);
    if(opt.method==='GET'&&token==='read-only-fixture')return new Response(JSON.stringify(await f.get(p)),{status:200});
    const r=await f.request(opt.method,p,token,opt.body===undefined?undefined:JSON.parse(opt.body));
    const status=p===K.PUBLIC_LOOKUP?404:opt.method==='DELETE'?204:opt.method==='POST'&&p.endsWith('/access_tokens')?201:200;
    return new Response(status===204?null:JSON.stringify(r),{status});
  });
}
for(const [name,route,override,code] of [
  ['public App visible',K.PUBLIC_LOOKUP,{status:200,body:{id:K.APP_ID}},'API_HTTP_200'],
  ['control absent',K.PUBLIC_CONTROL,{status:404},'API_HTTP_404'],
  ['control denied',K.PUBLIC_CONTROL,{status:403},'API_HTTP_403'],
  ['control rate limited',K.PUBLIC_CONTROL,{status:429},'API_HTTP_429'],
  ['public lookup denied',K.PUBLIC_LOOKUP,{status:401},'API_HTTP_401'],
  ['public lookup rate limited',K.PUBLIC_LOOKUP,{status:429},'API_HTTP_429'],
  ['public lookup redirect',K.PUBLIC_LOOKUP,{status:302,headers:{Location:'https://example.invalid/'}},'API_HTTP_302'],
  ['public lookup unavailable',K.PUBLIC_LOOKUP,{status:503},'API_HTTP_503'],
  ['public lookup timeout',K.PUBLIC_LOOKUP,{transportError:true},'API_TRANSPORT_UNCERTAIN'],
  ['missing app list',K.APP_INSTALLATIONS,{status:404},'API_HTTP_404'],
  ['malformed app list link',K.APP_INSTALLATIONS,{status:200,body:[],headers:{Link:'malformed'}},'APP_INSTALLATION_LIST_INCOMPLETE'],
  ['next page present',K.APP_INSTALLATIONS,{status:200,body:[{}],headers:{Link:'<https://api.github.com/app/installations?page=2>; rel="next"'}},'APP_INSTALLATION_LIST_INCOMPLETE'],
  ['empty Link header',K.APP_INSTALLATIONS,{status:200,body:[{}],headers:{Link:''}},'APP_INSTALLATION_LIST_INCOMPLETE']
])test('reviewer: actual HTTP '+name+' fails closed before mint',async()=>{
  const f=fixture();delete f.app.public;
  const request=mockHTTP(f,{[route]:override});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),{message:code});
  noMint(f);
});
test('reviewer: actual HTTP documented App schema, complete singleton installation, exact token and no-auth probe',async()=>{
  const f=fixture();delete f.app.public;
  const request=mockHTTP(f);const result=await R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')});
  assert.equal(result.result,'PUBLISHED');assert.equal(f.posts.length,1);assert.ok(revoked(f));
  const mint=f.calls.findIndex(c=>c[0]==='POST'&&c[1]===APPPATH+'/access_tokens');
  for(const route of ['/app',K.PUBLIC_CONTROL,K.PUBLIC_LOOKUP,K.APP_INSTALLATIONS,APPPATH]){
    const k=f.calls.findIndex(c=>c[0]==='GET'&&c[1]===route);assert.ok(k>=0&&k<mint);
  }
});

// Recovery is narrowly a continuation of an immutable, still-current decision
// whose first publisher provably NEVER started. The owner must separately
// authorize a fresh resume; the original digest/nonce are not replaced.
function resumeCommand(p){const raw=Buffer.from(R.encode(p));return '/grace-reviewer resume digest='+R.hash(raw)+' packet='+raw.toString('base64url');}
function recoveryFixture(){
  const f=fixture({packet:{reviewed_at:new Date(NOW-12000).toISOString()}}),originalId=COMMENT-1,priorRun=999;
  f.original={...structuredClone(f.comment),id:originalId,created_at:new Date(NOW-10000).toISOString(),
    updated_at:new Date(NOW-10000).toISOString()};
  f.originalDecision=R.parse(f.original.body,f.original.created_at,NOW);
  f.resume={schema:1,repo:K.REPO,pr:PR,original_comment:originalId,original_digest:f.originalDecision.digest,
    prior_run:priorRun,nonce:'8'.repeat(32),registration:structuredClone(K.REGISTRATION)};
  f.rewriteResume=()=>{f.comment.body=resumeCommand(f.resume);f.event.comment=structuredClone(f.comment);};
  f.rewriteResume();f.history=[f.original,f.comment];
  f.prior={id:priorRun,workflow_id:K.REVIEW_WORKFLOW_ID,path:K.REVIEW_WORKFLOW_PATH,
    display_title:'Grace reviewer PR '+PR+' comment '+originalId,
    event:'issue_comment',head_sha:B,head_branch:'main',repository:{id:K.RID},head_repository:{id:K.RID},
    actor:{...owner},triggering_actor:{...owner},run_attempt:1,status:'completed',conclusion:'failure',
    run_started_at:new Date(NOW-9000).toISOString(),updated_at:new Date(NOW-2000).toISOString()};
  f.priorJobs=[{id:300,name:'preflight',run_id:priorRun,run_attempt:1,head_sha:B,status:'completed',
    conclusion:'failure',steps:[{name:'Public visibility',status:'completed',conclusion:'failure'}],runner_id:5,runner_name:'fixture'},
  {id:301,name:'publish',run_id:priorRun,run_attempt:1,head_sha:B,status:'completed',conclusion:'skipped',
    steps:[],runner_id:null,runner_name:null}];
  f.priorRunHistory=()=>({total_count:1,workflow_runs:[structuredClone(f.prior)]});
  f.runHistory=()=>{const prior=f.priorRunHistory();return {total_count:prior.total_count+1,workflow_runs:[...prior.workflow_runs,structuredClone(f.currentRun)]};};
  const realGet=f.get;
  f.get=async full=>{
    const sub=full.slice(ROOT.length);
    if(sub==='/issues/comments/'+originalId)return structuredClone(f.original);
    if(sub==='/actions/runs/'+priorRun)return structuredClone(f.prior);
    if(sub==='/actions/runs/'+priorRun+'/attempts/1/jobs?per_page=100')return {total_count:f.priorJobs.length,jobs:structuredClone(f.priorJobs)};
    return realGet(full);
  };
  return f;
}
test('reviewer recovery: full exact allowed HTTP route, original verdict unchanged, one post and known token revoked',async()=>{
  const f=recoveryFixture();const p=await R.preflight(f.ctx);
  assert.equal(p.digest,f.originalDecision.digest);assert.equal(p.nonce,f.originalDecision.nonce);
  const request=mockHTTP(f);const outcome=await R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')});
  assert.equal(outcome.result,'PUBLISHED');assert.equal(outcome.digest,f.originalDecision.digest);
  assert.equal(f.posts.length,1);assert.equal(f.posts[0].body,R.body(f.originalDecision));assert.equal(f.keyReads,1);assert.ok(revoked(f));
  await check(f,'RESUME_ALREADY_REVIEWED');assert.equal(f.posts.length,1);assert.equal(f.keyReads,1);
});
for(const [label,mutate,code] of [
  ['legacy unbound title (#25 failure class)',f=>f.prior.display_title='Grace reviewer live publisher','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior privileged job ran and failed',f=>f.priorJobs[1].conclusion='failure','RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['skipped job with runner',f=>f.priorJobs[1].runner_id=42,'RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['skipped job with runner name',f=>f.priorJobs[1].runner_name='runner','RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['skipped job with a step',f=>f.priorJobs[1].steps=[{status:'completed',conclusion:'skipped'}],'RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['missing runner evidence',f=>delete f.priorJobs[1].runner_id,'RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['wrong job head',f=>f.priorJobs[0].head_sha=H,'RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['wrong job attempt',f=>f.priorJobs[0].run_attempt=2,'RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['job duplicate',f=>f.priorJobs[1].id=f.priorJobs[0].id,'RESUME_PUBLISHER_MAY_HAVE_STARTED'],
  ['incomplete jobs',f=>f.priorJobs.pop(),'RESUME_PRIOR_JOBS_INCOMPLETE'],
  ['incomplete run history',f=>f.priorRunHistory=()=>({total_count:2,workflow_runs:[f.prior]}),'REVIEWER_RUN_HISTORY_INCOMPLETE'],
  ['large run history',f=>f.priorRunHistory=()=>({total_count:100,workflow_runs:Array(100).fill(f.prior)}),'REVIEWER_RUN_HISTORY_INCOMPLETE'],
  ['same-comment duplicated prior run',f=>f.priorRunHistory=()=>({total_count:2,workflow_runs:[f.prior,{...f.prior,id:997}]}),'RESUME_PRIOR_RUN_NOT_UNIQUE'],
  ['prior run not found in history',f=>f.priorRunHistory=()=>({total_count:0,workflow_runs:[]}),'RESUME_PRIOR_RUN_NOT_UNIQUE'],
  ['history shows newer rerun',f=>f.priorRunHistory=()=>({total_count:1,workflow_runs:[{...f.prior,run_attempt:2}]}),'RESUME_PRIOR_RUN_NOT_UNIQUE'],
  ['extra job',f=>f.priorJobs.push({id:302,name:'other'}),'RESUME_PRIOR_JOBS_INCOMPLETE'],
  ['prior run still active',f=>f.prior.status='in_progress','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run successful',f=>f.prior.conclusion='success','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run cancellation',f=>f.prior.conclusion='cancelled','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run rerun',f=>f.prior.run_attempt=2,'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run other workflow',f=>f.prior.workflow_id=42,'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run other path',f=>f.prior.path='.github/workflows/CI.yml','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run wrong event',f=>f.prior.event='pull_request','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run wrong base',f=>f.prior.head_sha=H,'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run wrong branch',f=>f.prior.head_branch='dev','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run wrong repo',f=>f.prior.repository.id=99,'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run fork',f=>f.prior.head_repository.id=99,'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run other actor',f=>f.prior.actor.id=9,'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run triggering actor mismatch',f=>f.prior.triggering_actor.login='other','RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run started before owner comment',f=>f.prior.run_started_at=new Date(NOW-11000).toISOString(),'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run ended after new authorization',f=>f.prior.updated_at=STAMP.replace('59.000','59.999'),'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['prior run malformed API timestamp',f=>f.prior.run_started_at=[f.prior.run_started_at],'RESUME_PRIOR_RUN_NOT_PROVEN'],
  ['original comment edited',f=>f.original.updated_at=STAMP,'COMMAND_NOT_OWNER_OR_EDITED'],
  ['original comment not owner',f=>f.original.user.id=1,'COMMAND_NOT_OWNER_OR_EDITED'],
  ['original comment URL mismatch',f=>f.original.issue_url='https://api.github.com/'+K.REPO+'/issues/other','RESUME_ORIGINAL_COMMENT_CONFLICT'],
  ['original decision digest changed',f=>{f.resume.original_digest='0'.repeat(64);f.rewriteResume();},'RESUME_ORIGINAL_DECISION_CONFLICT'],
  ['original decision nonce reused',f=>{f.resume.nonce=f.originalDecision.nonce;f.rewriteResume();},'RESUME_AUTHORIZATION_CONFLICT'],
  ['original comment expired',f=>{f.original.created_at=new Date(NOW-K.REVIEW_TTL-1).toISOString();f.original.updated_at=f.original.created_at;},'COMMAND_EXPIRED'],
  ['previous model decision',f=>{f.original.body=command({...f.pkt,reviewer:'gpt-6.2-astra-ultra'});},'PACKET_FIELDS_OR_IDENTITY'],
  ['original v1 decision',f=>{const p=structuredClone(f.pkt);p.schema=1;delete p.registration;f.original.body=command(p);},'PACKET_FIELDS_OR_IDENTITY'],
  ['resume attestation public',f=>{f.resume.registration.visibility='public';f.rewriteResume();},'OWNER_REGISTRATION_ATTESTATION'],
  ['resume attestation stale',f=>{f.comment.created_at=new Date(NOW-K.TTL-1).toISOString();f.comment.updated_at=f.comment.created_at;f.rewriteResume();},'COMMAND_EXPIRED'],
  ['resume event rerun',f=>f.env.GITHUB_RUN_ATTEMPT='2','EVENT_OWNER_REPO_OR_REF'],
  ['resume prior comment omitted from history',f=>f.history=[f.comment],'RESUME_ORIGINAL_HISTORY_INCOMPLETE'],
  ['prior recovery authorization',f=>f.history.push({...f.comment,id:COMMENT-2}),'EARLIER_RESUME_DO_NOT_REPEAT'],
  ['prior malformed recovery history',f=>f.history.push({...f.comment,id:COMMENT-2,body:'/grace-reviewer resume malformed'}),'RESUME_HISTORY_UNCERTAIN'],
  ['another same-head normal publish',f=>f.history.push({...f.original,id:COMMENT-2}),'EARLIER_DISPATCH_DO_NOT_REPEAT'],
  ['same-head identical official review exists',f=>f.reviews=[{id:123,commit_id:H,state:'APPROVED',body:R.body(f.originalDecision),user:{...reviewer},submitted_at:STAMP}],'RESUME_ALREADY_REVIEWED'],
  ['conflicting same-head review exists',f=>f.reviews=[{id:123,commit_id:H,state:'CHANGES_REQUESTED',body:'prior conflict',user:{...reviewer},submitted_at:STAMP}],'CONFLICTING_REVIEW_FOR_HEAD'],
  ['stale current head',f=>f.pr.head.sha='9'.repeat(40),'PR_TUPLE_OR_AUTHOR'],
  ['stale current base',f=>f.branch.commit.sha='9'.repeat(40),'MAIN_CHANGED_OR_UNPROTECTED'],
  ['current CI no longer green',f=>f.runs[0].conclusion='failure','CI_RUN_NOT_EXACT_SUCCESS'],
])test('reviewer recovery: '+label+' fails closed without key or POST',async()=>{
  const f=recoveryFixture();mutate(f);await check(f,code);assert.equal(f.keyReads,0);noMint(f);assert.equal(f.posts.length,0);
});
test('reviewer recovery: a new ordinary dispatch does not authorize earlier same-head recovery',async()=>{
  const f=recoveryFixture();f.comment.body=command(f.pkt);f.event.comment=structuredClone(f.comment);
  await check(f,'EARLIER_DISPATCH_DO_NOT_REPEAT');assert.equal(f.keyReads,0);noMint(f);
});
test('reviewer recovery: lost review POST not retried and token revoked if known',async()=>{
  const f=recoveryFixture();f.faults.add('lost_response');await check(f,'REVIEW_POST_UNCERTAIN_DO_NOT_REPEAT');
  assert.equal(f.posts.length,1);assert.ok(revoked(f));await check(f,'RESUME_ALREADY_REVIEWED');
  assert.equal(f.keyReads,1);assert.equal(f.posts.length,1);
});

test('reviewer public proof: no-key paired probes, then exact same-run proof, no duplicate anonymous request',async()=>{
  const f=fixture();const p=await R.preflight(f.ctx);await R.verifyPublicScope(f.request);
  assert.equal(f.keyReads,0);assert.equal(f.calls.filter(c=>c[0]==='GET'&&[K.PUBLIC_CONTROL,K.PUBLIC_LOOKUP].includes(c[1])).length,2);
  const proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
  const out=await R.publish({...f.ctx,visibilityProof:proof});assert.equal(out.result,'PUBLISHED');assert.equal(f.posts.length,1);
  assert.equal(f.calls.filter(c=>c[0]==='GET'&&[K.PUBLIC_CONTROL,K.PUBLIC_LOOKUP].includes(c[1])).length,2);assert.ok(revoked(f));
});
for(const [label,change] of [
  ['run mismatch',p=>p.run='4'],['attempt mismatch',p=>p.attempt='2'],['comment mismatch',p=>p.comment=99],
  ['digest mismatch',p=>p.digest='a'.repeat(64)],['head mismatch',p=>p.head='b'.repeat(40)],['base mismatch',p=>p.base='c'.repeat(40)],
  ['expired freshness',p=>p.observed_at=new Date(NOW-K.PROOF_TTL-1).toISOString()],
  ['future proof',p=>p.observed_at=new Date(NOW+1).toISOString()],['malformed timestamp',p=>p.observed_at=[p.observed_at]],
  ['extra proof field',p=>p.extra='yes'],['wrong schema',p=>p.schema=2],
])test('reviewer public proof: '+label+' denied before mint',async()=>{
  const f=fixture();const p=await R.preflight(f.ctx);const proof=R.publicProof(f.env,f.event,p,NOW);change(proof);
  await assert.rejects(R.publish({...f.ctx,visibilityProof:R.proofString(proof)}),{message:'PUBLIC_PROOF_STALE_OR_CONFLICT'});
  assert.equal(f.keyReads,0);noMint(f);
});
for(const [label,raw,code] of [['empty','','PUBLIC_PROOF_INVALID'],['not base64','!','PUBLIC_PROOF_INVALID'],
  ['duplicate JSON keys',Buffer.from('{"a":1,"a":2}').toString('base64url'),'PUBLIC_PROOF_STALE_OR_CONFLICT']])
  test('reviewer public proof: '+label+' denied before mint',async()=>{
    const f=fixture();await assert.rejects(R.publish({...f.ctx,visibilityProof:raw}),{message:code});assert.equal(f.keyReads,0);noMint(f);
  });
test('reviewer public proof: still rejects explicit public App, never trusts registration proof alone',async()=>{
  const f=fixture();const p=await R.preflight(f.ctx);f.app.public=true;
  await assert.rejects(R.publish({...f.ctx,visibilityProof:R.proofString(R.publicProof(f.env,f.event,p,NOW))}),{message:'APP_VISIBILITY_CONFLICT'});
  noMint(f);
});
for(const [name,method,route,status,headers,expected] of [
  ['primary rate-limit','GET',K.PUBLIC_CONTROL,403,{'x-ratelimit-remaining':'0','x-ratelimit-limit':'60','x-ratelimit-reset':'1798138738'},
    {route:'PUBLIC_CONTROL',rateLimited:true,remaining:0,rateLimit:60,reset:1798138738,retryAfter:null}],
  ['permission or unknown denial','GET','/app',403,{'x-ratelimit-remaining':'10'},
    {route:'APP_IDENTITY',rateLimited:false,remaining:10,rateLimit:null,reset:null,retryAfter:null}],
  ['retry-after throttle','GET',K.PUBLIC_LOOKUP,429,{'retry-after':'91'},
    {route:'PUBLIC_LOOKUP',rateLimited:true,remaining:null,rateLimit:null,reset:null,retryAfter:91}],
  ['malicious metadata rejected','GET',ROOT+'/issues/comments/5',403,{'x-ratelimit-limit':'999999999999','x-ratelimit-remaining':'mock-secret','retry-after':'99999999999'},
    {route:'OWNER_COMMENT',rateLimited:false,remaining:null,rateLimit:null,reset:null,retryAfter:null}],
])test('reviewer diagnostics: '+name+' expose only safe bounded metadata',async()=>{
  const request=R.makeRequest(async()=>new Response('never output secret body or sensitive error details',{status,headers}),()=> 'TEST_PHASE');
  const token=[K.PUBLIC_CONTROL,K.PUBLIC_LOOKUP].includes(route)?undefined:creds.jwt;
  await assert.rejects(request(method,route,token),e=>{
    assert.equal(e.message,'API_HTTP_'+status);assert.deepEqual(e.diagnostic,{phase:'TEST_PHASE',status,...expected});
    assert.doesNotMatch(JSON.stringify(e.diagnostic),/mock-secret|secret body|mock-jwt|https:/);return true;
  });
});
test('reviewer diagnostics: original failing request phase retained after known-token revocation',async()=>{
  const f=fixture();let phase='NO_KEY';const request=R.makeRequest(async(url,options)=>{
    const route=url.slice('https://api.github.com'.length),token=options.headers.Authorization?.slice('Bearer '.length);
    if(route==='/installation/repositories?per_page=100')return new Response('secret response',{status:403,headers:{'x-ratelimit-remaining':'0'}});
    if(options.method==='GET'&&token==='read-only-fixture')return new Response(JSON.stringify(await f.get(route)),{status:200});
    const r=await f.request(options.method,route,token,options.body===undefined?undefined:JSON.parse(options.body));
    const status=route===K.PUBLIC_LOOKUP?404:options.method==='DELETE'?204:options.method==='POST'&&route.endsWith('/access_tokens')?201:200;
    return new Response(status===204?null:JSON.stringify(r),{status});
  },()=>phase);
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture'),reportPhase:p=>{phase=p;}}),e=>{
    assert.equal(e.message,'API_HTTP_403');assert.equal(e.diagnostic.phase,'TOKEN_SCOPE_AND_PREFLIGHT');
    assert.equal(e.diagnostic.route,'TOKEN_REPOSITORIES');assert.equal(e.diagnostic.remaining,0);return true;
  });
  assert.equal(phase,'TOKEN_REVOKED');assert.ok(revoked(f));assert.equal(f.posts.length,0);
});
test('reviewer recovery: complete history allows unrelated comment runs at exact base, not duplicate original run',async()=>{
  const f=recoveryFixture();f.priorRunHistory=()=>({total_count:2,workflow_runs:[f.prior,{...f.prior,id:997,display_title:'Grace reviewer PR 22 comment 664'}]});
  assert.equal((await R.publish(f.ctx)).result,'PUBLISHED');assert.equal(f.posts.length,1);assert.ok(revoked(f));
});
test('reviewer recovery: prior-run list Link header fails closed before any credential access',async()=>{
  const f=recoveryFixture();const route=ROOT+'/actions/workflows/'+K.REVIEW_WORKFLOW_ID+'/runs?event=issue_comment&head_sha='+B+'&per_page=100&page=1';
  const request=mockHTTP(f,{[route]:{status:200,body:f.priorRunHistory(),headers:{Link:'<https://example.invalid/page2>; rel="next"'}}});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),{message:'REVIEWER_RUN_HISTORY_INCOMPLETE'});
  assert.equal(f.keyReads,0);noMint(f);
});
for(const [name,route,code] of [
  ['comment history',ROOT+'/issues/'+PR+'/comments?per_page=100&page=1','DISPATCH_HISTORY_INCOMPLETE'],
  ['official review history',REVIEW+'?per_page=100','REVIEW_HISTORY_INCOMPLETE']
])test('reviewer recovery: '+name+' Link means completeness unproven',async()=>{
  const f=recoveryFixture();const request=mockHTTP(f,{[route]:{status:200,body:[],headers:{Link:'<https://example.invalid/page2>; rel="next"'}}});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),{message:code});
  assert.equal(f.keyReads,0);noMint(f);
});
for(const [label,mutate,code] of [
  ['current run absent from environment',f=>delete f.env.GITHUB_RUN_ID,'CURRENT_RUN_ID_INVALID'],
  ['unparseable current run identity',f=>f.env.GITHUB_RUN_ID='555001.0','CURRENT_RUN_ID_INVALID'],
  ['current workflow ID mismatch',f=>f.currentRun.workflow_id=2,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run path mismatch',f=>f.currentRun.path='.github/workflows/other.yml','CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current comment title mismatch',f=>f.currentRun.display_title='Grace reviewer PR 22 comment 667','CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current branch mismatch',f=>f.currentRun.head_branch='dev','CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run base SHA mismatch',f=>f.currentRun.head_sha=H,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run event mismatch',f=>f.currentRun.event='workflow_dispatch','CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run repo mismatch',f=>f.currentRun.repository.id=2,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run head repo mismatch',f=>f.currentRun.head_repository.id=2,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current owner actor mismatch',f=>f.currentRun.actor.id=2,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current triggering actor mismatch',f=>f.currentRun.triggering_actor.login='other','CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current attempt mismatch',f=>f.currentRun.run_attempt=2,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run terminal',f=>{f.currentRun.status='completed';f.currentRun.conclusion='failure';},'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run missing conclusion',f=>delete f.currentRun.conclusion,'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run starts before comment',f=>f.currentRun.run_started_at=new Date(NOW-12000).toISOString(),'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run starts in future',f=>f.currentRun.run_started_at=new Date(NOW+1).toISOString(),'CURRENT_RUN_IDENTITY_UNPROVEN'],
  ['current run history incomplete',f=>f.runHistory=()=>({total_count:2,workflow_runs:[f.currentRun]}),'REVIEWER_RUN_HISTORY_INCOMPLETE'],
  ['current run history absent',f=>f.runHistory=()=>({total_count:0,workflow_runs:[]}),'CURRENT_RUN_NOT_UNIQUE'],
  ['current same-comment alternate run ID',f=>f.runHistory=()=>({total_count:2,workflow_runs:[f.currentRun,{...f.currentRun,id:f.currentRun.id+1}]}),'CURRENT_RUN_NOT_UNIQUE'],
  ['current history status inconsistent',f=>f.runHistory=()=>({total_count:1,workflow_runs:[{...f.currentRun,status:'queued'}]}),'CURRENT_RUN_NOT_UNIQUE'],
])test('reviewer current run: '+label+' denied before key',async()=>{
  const f=fixture();mutate(f);await check(f,code);assert.equal(f.keyReads,0);noMint(f);
});
for(const [label,make] of [['ordinary publish',fixture],['recovery',recoveryFixture]])test('reviewer duplicate '+label+': first POST response lost, review not visible, second distinct run ID cannot send another POST',async()=>{
  const f=make();const firstRun=structuredClone(f.currentRun);f.faults.add('lost_response');
  await check(f,'REVIEW_POST_UNCERTAIN_DO_NOT_REPEAT');assert.equal(f.posts.length,1);assert.ok(revoked(f));
  // Model GitHub review-list readback delay. Same comment and verdict, separate
  // event/run ID, first run now terminal. Absence of review isn't authorization.
  f.reviews=[];f.faults.delete('lost_response');f.env.GITHUB_RUN_ID=String(firstRun.id+1);f.currentRun.id=firstRun.id+1;
  const history=f.runHistory;f.runHistory=()=>{const list=history();return {total_count:list.total_count+1,workflow_runs:[...list.workflow_runs,{...firstRun,status:'completed',conclusion:'failure'}]};};
  await check(f,'CURRENT_RUN_NOT_UNIQUE');assert.equal(f.posts.length,1);assert.equal(f.keyReads,1);
});
test('reviewer current run: duplicate appearing during App scope check prevents token mint',async()=>{
  const f=fixture(),originalRequest=f.request;
  f.request=async(...args)=>{const result=await originalRequest(...args);if(args[1]===APPPATH)f.runHistory=()=>({total_count:2,workflow_runs:[f.currentRun,{...f.currentRun,id:f.currentRun.id+1}]});return result;};
  await check(f,'CURRENT_RUN_NOT_UNIQUE');assert.equal(f.keyReads,1);noMint(f);
});
test('reviewer current run: duplicate appearing after mint blocks review POST and revokes known token',async()=>{
  const f=fixture(),originalRequest=f.request;
  f.request=async(...args)=>{const result=await originalRequest(...args);if(args[1]===APPPATH+'/access_tokens')f.runHistory=()=>({total_count:2,workflow_runs:[f.currentRun,{...f.currentRun,id:f.currentRun.id+1}]});return result;};
  await check(f,'CURRENT_RUN_NOT_UNIQUE');assert.equal(f.keyReads,1);assert.ok(revoked(f));assert.equal(f.posts.length,0);
});

// Primary developer causal-window regressions: actual publisher logic, inert credentials only.
for(const [label,route,expectMint] of [
  ['proof expires during authenticated App scope',APPPATH,false],
  ['proof expires after scoped token mint','/installation/repositories?per_page=100',true]
])test('primary transport proof causal window: '+label,async()=>{
  const f=fixture();let now=NOW;
  const p=await R.preflight(f.ctx);
  const proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
  const original=f.request;
  f.request=async(method,path,...args)=>{
    const result=await original(method,path,...args);
    if(method==='GET'&&path===route)now=NOW+K.PROOF_TTL+1;
    return result;
  };
  await assert.rejects(R.publish({...f.ctx,now:()=>now,visibilityProof:proof}),
    {message:'PUBLIC_PROOF_STALE_OR_CONFLICT'});
  assert.equal(f.posts.length,0);
  assert.equal(has(f,'POST',APPPATH+'/access_tokens'),expectMint);
  assert.equal(revoked(f),expectMint);
});
test('primary transport proof causal window: direct harness anonymous observation expires before mint',async()=>{
  const f=fixture();let now=NOW;
  const orig=f.request;
  f.request=async(method,path,...args)=>{
    const result=await orig(method,path,...args);
    if(method==='GET'&&path===APPPATH)now=NOW+K.PROOF_TTL+1;
    return result;
  };
  await assert.rejects(R.publish({...f.ctx,now:()=>now}),{message:'PUBLIC_PROOF_STALE_OR_CONFLICT'});
  noMint(f);assert.equal(f.posts.length,0);
});
test('primary transport proof causal window: contradictory Link on prior publisher jobs is incomplete',async()=>{
  const f=recoveryFixture();
  const route=ROOT+'/actions/runs/'+f.prior.id+'/attempts/1/jobs?per_page=100';
  const request=mockHTTP(f,{[route]:{status:200,body:{total_count:2,jobs:f.priorJobs},
    headers:{Link:'<https://example.invalid/other-page>; rel="next"'}}});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),
    {message:'RUN_JOBS_INCOMPLETE'});
  assert.equal(f.keyReads,0);noMint(f);
});
test('primary transport proof causal window: malformed array expiry never establishes scoped token',async()=>{
  const f=fixture();f.minted.expires_at=[f.minted.expires_at];
  await check(f,'APP_TOKEN_SCOPE_OR_EXPIRY');
  assert.equal(f.posts.length,0);assert.ok(revoked(f));
});
test('primary transport proof causal window: malformed array review timestamp is not an official readback',async()=>{
  const f=fixture();const orig=f.request;
  f.request=async(method,path,...args)=>{
    const result=await orig(method,path,...args);
    if(method==='POST'&&path===REVIEW){
      result.submitted_at=[result.submitted_at];
      f.reviews[0].submitted_at=result.submitted_at;
    }
    return result;
  };
  await check(f,'REVIEW_RESPONSE_CONFLICT_DO_NOT_REPEAT');
  assert.equal(f.posts.length,1);assert.ok(revoked(f));
});
for(const [label,make] of [['ordinary',fixture],['authorized continuation',recoveryFixture]])
  test('primary transport proof causal window: exact two-minute boundary remains valid for '+label,async()=>{
    const f=make(),p=await R.preflight(f.ctx);
    const proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
    const outcome=await R.publish({...f.ctx,visibilityProof:proof,now:()=>NOW+K.PROOF_TTL});
    assert.equal(outcome.result,'PUBLISHED');assert.equal(f.posts.length,1);assert.ok(revoked(f));
  });
test('primary transport proof causal window: canonical GitHub seconds timestamps remain supported',async()=>{
  const f=fixture(),orig=f.request;
  f.minted.expires_at=f.minted.expires_at.replace('.000Z','Z');
  f.request=async(method,path,...args)=>{
    const result=await orig(method,path,...args);
    if(method==='POST'&&path===REVIEW){
      result.submitted_at=result.submitted_at.replace('.000Z','Z');
      f.reviews[0].submitted_at=result.submitted_at;
    }
    return result;
  };
  assert.equal((await R.publish(f.ctx)).result,'PUBLISHED');
  assert.equal(f.posts.length,1);assert.ok(revoked(f));
});

// Independent reviewer time-transition adversarial checks. Expected contract:
// owner authorization and the actual independent review are live at mutation.
function agedOwner(f){
  f.comment.created_at=new Date(NOW-K.TTL+1000).toISOString();
  f.comment.updated_at=f.comment.created_at;
  f.event.comment=structuredClone(f.comment);
  f.pkt.reviewed_at=new Date(NOW-K.TTL-2000).toISOString();
  rewritePacket(f,f.pkt);
}
test('independent audit: owner authorization expiry during App scope must preclude token mint',async()=>{
  const f=fixture();agedOwner(f);let now=NOW;
  const p=await R.preflight({...f.ctx,now:()=>now});const proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
  const request=f.request;f.request=async(method,path,...args)=>{
    const result=await request(method,path,...args);if(method==='GET'&&path===APPPATH)now=NOW+1001;return result;
  };
  await assert.rejects(R.publish({...f.ctx,visibilityProof:proof,now:()=>now}),{message:'COMMAND_EXPIRED'});
  assert.equal(has(f,'POST',APPPATH+'/access_tokens'),false,'actual expired-owner token mint occurred');
  assert.equal(f.posts.length,0);
});
for(const [label,configure,code] of [
  ['owner authorization',agedOwner,'COMMAND_EXPIRED'],
  ['independent review',f=>{f.pkt.reviewed_at=new Date(NOW-K.REVIEW_TTL+1000).toISOString();rewritePacket(f,f.pkt);},'REVIEW_STALE_OR_FUTURE']
])test('independent audit: '+label+' expiry during last current-history GET must preclude review POST',async()=>{
  const f=fixture();configure(f);let now=NOW,listsAfterMint=0;
  const p=await R.preflight({...f.ctx,now:()=>now});const proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
  const get=f.get;f.get=async full=>{
    const result=await get(full);
    if(has(f,'POST',APPPATH+'/access_tokens')&&full.includes('/actions/workflows/'+K.REVIEW_WORKFLOW_ID+'/runs?')){
      if(++listsAfterMint===2)now=NOW+1001;
    }
    return result;
  };
  await assert.rejects(R.publish({...f.ctx,visibilityProof:proof,now:()=>now}),{message:code});
  assert.ok(revoked(f));assert.equal(f.posts.length,0,'actual review POST after authorization/evidence expired');
});

// The same clock-fence behavior applies to the explicit, original-decision resume.
function ageResume(f,kind){
  if(kind==='owner'){
    f.comment.created_at=new Date(NOW-K.TTL+1000).toISOString();
    f.comment.updated_at=f.comment.created_at;
    f.original.created_at=new Date(NOW-K.TTL-10000).toISOString();
    f.pkt.reviewed_at=new Date(NOW-K.TTL-12000).toISOString();
  }else{
    f.pkt.reviewed_at=new Date(NOW-K.REVIEW_TTL+1000).toISOString();
    f.original.created_at=new Date(NOW-K.REVIEW_TTL+(kind==='original'?1000:1500)).toISOString();
  }
  f.original.updated_at=f.original.created_at;
  f.original.body=command(f.pkt);
  f.originalDecision=R.parse(f.original.body,f.original.created_at,NOW);
  f.resume.original_digest=f.originalDecision.digest;
  f.rewriteResume();
  const created=Date.parse(f.original.created_at);
  f.prior.run_started_at=new Date(created+1000).toISOString();
  f.prior.updated_at=new Date(created+2000).toISOString();
}
function ageOrdinaryReview(f){
  f.pkt.reviewed_at=new Date(NOW-K.REVIEW_TTL+1000).toISOString();rewritePacket(f,f.pkt);
}
const ageScenarios=[
  ['publish owner',fixture,agedOwner,'COMMAND_EXPIRED'],
  ['publish decision',fixture,ageOrdinaryReview,'REVIEW_STALE_OR_FUTURE'],
  ['resume owner',recoveryFixture,f=>ageResume(f,'owner'),'COMMAND_EXPIRED'],
  ['resume decision',recoveryFixture,f=>ageResume(f,'review'),'REVIEW_STALE_OR_FUTURE'],
  ['resume original comment',recoveryFixture,f=>ageResume(f,'original'),'COMMAND_EXPIRED']
];
for(const [label,make,configure,code] of ageScenarios){
  test('primary immutable freshness: '+label+' expires during final awaited preflight run-list read',async()=>{
    const f=make();configure(f);let clock=NOW,lists=0;
    const get=f.get;f.get=async full=>{
      const result=await get(full);
      if(full.includes('/actions/workflows/'+K.REVIEW_WORKFLOW_ID+'/runs?')){
        if(++lists===(f.original?3:1))clock=NOW+1001;
      }
      return result;
    };
    await assert.rejects(R.preflight({...f.ctx,now:()=>clock}),{message:code});
    assert.equal(f.keyReads,0);noMint(f);assert.equal(f.posts.length,0);
  });
  test('primary immutable freshness: '+label+' expires during public observation before key',async()=>{
    const f=make();configure(f);let clock=NOW;
    const request=f.request;f.request=async(method,path,...args)=>{
      const result=await request(method,path,...args);if(method==='GET'&&path===K.PUBLIC_LOOKUP)clock=NOW+1001;return result;
    };
    await assert.rejects(R.publish({...f.ctx,now:()=>clock}),{message:code});
    assert.equal(f.keyReads,0);noMint(f);assert.equal(f.posts.length,0);
  });
  test('primary immutable freshness: '+label+' expires during last pre-mint scope query',async()=>{
    const f=make();configure(f);let clock=NOW;
    const p=await R.preflight(f.ctx),proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
    const request=f.request;f.request=async(method,path,...args)=>{
      const result=await request(method,path,...args);if(method==='GET'&&path===APPPATH)clock=NOW+1001;return result;
    };
    await assert.rejects(R.publish({...f.ctx,visibilityProof:proof,now:()=>clock}),{message:code});
    assert.equal(f.keyReads,1);noMint(f);assert.equal(f.posts.length,0);
  });
  test('primary immutable freshness: '+label+' expires during final current-run history before POST',async()=>{
    const f=make();configure(f);let clock=NOW,countAfterMint=0;
    const p=await R.preflight(f.ctx),proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
    const get=f.get;f.get=async full=>{
      const result=await get(full);
      if(has(f,'POST',APPPATH+'/access_tokens')&&full.includes('/actions/workflows/'+K.REVIEW_WORKFLOW_ID+'/runs?')){
        const finalCount=f.original?4:2;
        if(++countAfterMint===finalCount)clock=NOW+1001;
      }
      return result;
    };
    await assert.rejects(R.publish({...f.ctx,visibilityProof:proof,now:()=>clock}),{message:code});
    assert.ok(revoked(f));assert.equal(f.posts.length,0);
  });
  test('primary immutable freshness: '+label+' exact inclusive boundary remains valid',async()=>{
    const f=make();configure(f);
    const p=await R.preflight(f.ctx),proof=R.proofString(R.publicProof(f.env,f.event,p,NOW));
    const outcome=await R.publish({...f.ctx,visibilityProof:proof,now:()=>NOW+1000});
    assert.equal(outcome.result,'PUBLISHED');assert.equal(f.posts.length,1);assert.ok(revoked(f));
  });
}

// Completeness is a transport-level invariant even when an exact first-page
// count/body looks sufficient; an inconsistent Link must never be followed.
test('primary complete first page: narrowed token repo Link denies review and revokes token',async()=>{
  const f=fixture(),route='/installation/repositories?per_page=100';
  const request=mockHTTP(f,{[route]:{status:200,body:f.repos,
    headers:{Link:'<https://api.github.com/installation/repositories?page=2>; rel="next"'}}});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),
    {message:'REVIEWER_LIST_INCOMPLETE_TOKEN_REPOSITORIES'});
  assert.ok(has(f,'POST',APPPATH+'/access_tokens'));assert.ok(revoked(f));assert.equal(f.posts.length,0);
});
for(const [label,route,body,code] of [
  ['latest CI',ROOT+'/actions/runs?event=pull_request&head_sha='+H+'&per_page=100',
    f=>({total_count:f.runs.length,workflow_runs:f.runs}),'REVIEWER_LIST_INCOMPLETE_CI_RUN_LIST'],
  ['authentic check runs',ROOT+'/commits/'+H+'/check-runs?filter=all&per_page=100',
    f=>({total_count:f.checks.length,check_runs:f.checks}),'REVIEWER_LIST_INCOMPLETE_CHECK_RUNS'],
  ['effective main rules',ROOT+'/rules/branches/main?per_page=100&page=1',
    f=>f.effective,'REVIEWER_LIST_INCOMPLETE_EFFECTIVE_RULES']
])test('primary complete first page: contradictory Link for '+label+' denies key and mint',async()=>{
  const f=fixture();const request=mockHTTP(f,{[route]:{status:200,body:body(f),
    headers:{Link:'<https://example.invalid/page2>; rel="next"'}}});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),{message:code});
  assert.equal(f.keyReads,0);noMint(f);assert.equal(f.posts.length,0);
});
test('primary complete first page: inherited ruleset list also rejects any Link',async()=>{
  const f=fixture(),route=ROOT+'/rulesets?includes_parents=true&per_page=100&page=1';
  const request=mockHTTP(f,{[route]:{status:200,body:[f.ruleset],
    headers:{Link:'<https://example.invalid/page2>; rel="next"'}}});
  await assert.rejects(request('GET',route,'read-only-fixture'),{message:'REVIEWER_LIST_INCOMPLETE_RULESET'});
  assert.equal(f.keyReads,0);noMint(f);
});
test('primary complete first page: even empty Link is not an absence of pagination',async()=>{
  const f=fixture(),route='/installation/repositories?per_page=100';
  const request=mockHTTP(f,{[route]:{status:200,body:f.repos,headers:{Link:''}}});
  await assert.rejects(R.publish({...f.ctx,request,get:p=>request('GET',p,'read-only-fixture')}),
    {message:'REVIEWER_LIST_INCOMPLETE_TOKEN_REPOSITORIES'});
  assert.ok(revoked(f));assert.equal(f.posts.length,0);
});

function releaseReview(mode='routine'){
  const f=fixture({packet:{mode}});
  const evidence=require('./grace-release.test.cjs').releaseFixture();
  f.pr.changed_files=C.RELEASE.count;
  f.pr.body=evidence.pr.body.replace(evidence.newTree.sha,T).replace(evidence.manifest,C.RELEASE.manifest);
  evidence.newTree.sha=T;
  const fallback=f.get;
  f.get=async path=>{
    const sub=path.slice(ROOT.length);
    if(sub==='/git/commits/'+B)return structuredClone(evidence.baseCommit);
    if(sub==='/git/trees/'+evidence.oldTree.sha+'?recursive=1')return structuredClone(evidence.oldTree);
    if(sub==='/git/trees/'+T+'?recursive=1')return structuredClone(evidence.newTree);
    for(const [file,sha] of Object.entries(C.RELEASE.previous))
      if(sub==='/contents/'+file+'?ref='+B)return {type:'file',sha};
    return fallback(path);
  };
  return {f,evidence};
}
test('reviewer: exact release proof permits just the pinned package transition',async()=>{
  const {f}=releaseReview();
  assert.equal((await R.publish(f.ctx)).result,'PUBLISHED');
  assert.equal(f.posts.length,1);
  assert.ok(revoked(f));
});
for(const [label,mutate,error] of [
  ['receipt changed',({f})=>f.pr.body=f.pr.body.replace(C.RELEASE.manifest,'4'.repeat(64)),'RELEASE_CANDIDATE_CHANGED'],
  ['extra files',({f})=>f.pr.changed_files++,'CI_DEFINITION_OR_LOCK_CHANGED'],
  ['stale parent',({evidence})=>evidence.baseCommit.parents[0].sha='1'.repeat(40),'RELEASE_BASE_INVALID'],
  ['unreviewed blob',({evidence})=>evidence.newTree.tree.find(t=>t.path==='CHANGELOG.md').sha='8'.repeat(40),'MANIFEST_MISMATCH'],
  ['missing checks',({f})=>f.runs[0].conclusion='failure',null],
])test('reviewer: release rejects '+label+' before key access',async()=>{
  const s=releaseReview();
  mutate(s);
  await assert.rejects(R.publish(s.f.ctx),error?{message:error}:undefined);
  assert.equal(s.f.keyReads,0);
  assert.equal(s.f.posts.length,0);
});
test('reviewer: setup mode cannot cross the two protected pin sets',async()=>{
  const {f}=releaseReview('setup');
  await check(f,'CI_DEFINITION_OR_LOCK_CHANGED');
  assert.equal(f.keyReads,0);
});
test('reviewer: only recursive immutable tree GETs are added to the publisher',async()=>{
  let calls=0;
  const request=R.makeRequest(async()=>{calls++;return new Response('{}',{status:200});},()=> 'TEST_PHASE');
  const prefix=ROOT+'/git/trees/';
  await request('GET',prefix+T+'?recursive=1',creds.jwt);
  for(const path of ['main?recursive=1',T,T+'?recursive=0',T+'?recursive=1&page=1'])
    await assert.rejects(request('GET',prefix+path,creds.jwt),/REVIEWER_ROUTE_DENIED/);
  await assert.rejects(request('POST',prefix+T+'?recursive=1',creds.jwt),/REVIEWER_ROUTE_DENIED/);
  assert.equal(calls,1);
});
test('reviewer: unchanged legacy pair continues after an unrelated merge',async()=>{
  const f=fixture({packet:{mode:'routine'}}),fallback=f.get;
  f.pr.changed_files=1;
  f.get=async path=>{
    for(const [name,sha] of Object.entries(C.RELEASE.previous)){
      if([B,H].some(ref=>path===ROOT+'/contents/'+name+'?ref='+ref))return {type:'file',sha};
    }
    return fallback(path);
  };
  assert.equal((await R.publish(f.ctx)).result,'PUBLISHED');
  assert.equal(f.posts.length,1);
});
