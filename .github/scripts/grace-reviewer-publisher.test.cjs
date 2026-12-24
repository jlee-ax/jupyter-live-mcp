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
  const pkt={schema:2,repo:K.REPO,pr:PR,head:H,base:B,tree:T,reviewer:'gpt-6.2-astra-ultra',
    registration:structuredClone(K.REGISTRATION),
    mode:'setup',verdict:'APPROVE',reviewed_at:new Date(NOW-2000).toISOString(),
    evidence_sha256:'e'.repeat(64),findings:[],
    body:'Independently reviewed exact source, actual CI, and system impact.',workflow_runs:{ci:101,validator:102},
    nonce:'f'.repeat(32),...options.packet};
  const comment={id:COMMENT,user:{...owner},author_association:'OWNER',created_at:STAMP,updated_at:STAMP,
    issue_url:'https://api.github.com'+ROOT+'/issues/'+PR,body:command(pkt)};
  const env={GITHUB_EVENT_NAME:'issue_comment',GITHUB_REPOSITORY:K.REPO,GITHUB_REPOSITORY_ID:String(K.RID),
    GITHUB_REF:'refs/heads/main',GITHUB_SHA:B,GITHUB_RUN_ATTEMPT:'1',
    GITHUB_ACTOR:'jlee-ax',GITHUB_ACTOR_ID:String(K.OWNER_ID)};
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
  f.get=async full=>{
    f.calls.push(['READ',full]);
    const sub=full.slice(ROOT.length);
    if(sub==='/issues/comments/'+COMMENT)return structuredClone(f.comment);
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
  assert.equal((yaml.match(/grace-reviewer-publisher\.cjs" preflight/g)||[]).length,2);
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
