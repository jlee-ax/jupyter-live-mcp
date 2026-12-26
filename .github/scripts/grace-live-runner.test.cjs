'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const crypto=require('node:crypto');
const {spawnSync}=require('node:child_process');
const {execute,makeRequest,jwtForApp,constants:C}=require('./grace-live-runner.cjs');
const {fixture:candidateFixture}=require('./grace-candidate-gate.test.cjs');
const {liveFixture:mergeFixture,addSafeResume}=require('./grace-approval-gate.test.cjs');
const BOT={id:C.BOT_ID,login:C.BOT_LOGIN,type:'Bot'};
const WEB_SIGNER={id:19864447,login:'web-flow',type:'User'};
const SHA='e'.repeat(40), MERGED='9'.repeat(40);
const TOKEN='fixture-app-token';
const OWNER_COAUTHOR='Co-authored-by: jlee-ax <298689536+jlee-ax@users.noreply.github.com>';
const BOT_COAUTHOR='Co-authored-by: grace-maintainer[bot] <373008157+grace-maintainer[bot]@users.noreply.github.com>';
const candidateMessage=title=>title+'\n\n'+OWNER_COAUTHOR;
const squashMessage=(title,pr)=>title+' (#'+pr+')\n\n'+OWNER_COAUTHOR;

function scenario(mode, overrides={}) {
  const f=mode==='create'?candidateFixture():mergeFixture();
  const rules=mode==='create'?mergeFixture():f;
  const now=mode==='create'?f.now:()=>f.clock;
  const base=f.env.GITHUB_SHA;
  const title='Candidate review';
  if(mode==='merge'){
    f.pr.title=title;f.commit.message=candidateMessage(title);f.commitAuthor.commit.message=candidateMessage(title);
  }
  const tree=mode==='create'?'c'.repeat(40):f.commit.tree.sha;
  const head=mode==='create'?SHA:f.pr.head.sha;
  const branch=mode==='create'?'grace/candidate-'+'d'.repeat(32):f.pr.head.ref;
  const calls=[],reads=[],reports=[],sleeps=[];
  let keyReads=0,mints=0,prBody,creationComment,refSha=base,submitted=false;
  const mergedAt=new Date(now()-1000).toISOString();
  const readbackPR=()=>({...structuredClone(f.pr),number:f.pr.number,state:'closed',draft:false,
    merged:true,merge_commit_sha:MERGED,merged_by:BOT,merged_at:mergedAt});
  const mergedEvent=()=>({id:40540797443,event:'merged',actor:BOT,commit_id:MERGED,
    url:'https://api.github.com'+C.ROOT+'/issues/events/40540797443',
    commit_url:'https://api.github.com'+C.ROOT+'/commits/'+MERGED,created_at:mergedAt});
  const readbackCommit=()=>({sha:MERGED,tree:{sha:tree},parents:[{sha:base}],message:squashMessage(title,f.pr.number)});
  const readbackDisplay=()=>({sha:MERGED,parents:[{sha:base}],author:BOT,committer:WEB_SIGNER,
    commit:{tree:{sha:tree},verification:{verified:true,reason:'valid'},message:squashMessage(title,f.pr.number)}});
  const rawGet=async path=>{
    if(mode==='merge'&&submitted){
      assert.equal(calls.at(-1)?.method,'DELETE','App token must be revoked before reconciliation');
      reads.push(path);
      if(overrides.readback){
        const result=overrides.readback({path,reads,f,base,tree,head,readbackPR,readbackCommit,readbackDisplay,mergedEvent});
        if(result!==undefined)return result;
      }
      if(path===C.ROOT+'/pulls/'+f.pr.number)return readbackPR();
      if(path===C.ROOT+'/issues/'+f.pr.number+'/events?per_page=100&page=1')return [];
      if(path===C.ROOT+'/git/commits/'+MERGED)return readbackCommit();
      if(path===C.ROOT+'/commits/'+MERGED)return readbackDisplay();
      if(path===C.ROOT+'/branches/main')return {commit:{sha:MERGED},protected:true};
    }
    return mode==='create'&&(path.includes('/rulesets/')||path.includes('/rules/branches/'))
      ?rules.get(path):f.get(path);
  };
  const metadata={token:TOKEN,permissions:{...C.PERMISSIONS,metadata:'read'},expires_at:new Date(now()+3600000).toISOString()};
  const mock=async(token,method,path,body)=>{
    assert.equal(token,TOKEN);
    calls.push({method,path,body});
    if(mode==='merge'&&method==='PUT')submitted=true;
    if (overrides.request) {
      const result=overrides.request({token,method,path,body,f,calls,base,tree,head,branch});
      if(result!==undefined)return result;
    }
    const ok=(status,data)=>({status,data});
    if(method==='DELETE'&&path===C.REVOKE_PATH)return ok(204,null);
    if(method==='GET'&&path==='/installation/repositories?per_page=100')
      return ok(200,{total_count:1,repositories:[{id:C.REPO_ID,full_name:C.REPO}]});
    if(mode==='create'){
      if(method==='POST'&&path===C.GRAPHQL){
        assert.equal(body.query,C.CREATE_COMMIT);
        assert.deepEqual(body.variables.input,{branch:{repositoryNameWithOwner:C.REPO,branchName:branch},
          expectedHeadOid:base,clientMutationId:branch.slice(16),
          message:{headline:title,body:OWNER_COAUTHOR},fileChanges:{additions:[{path:'tests/test_new.py',contents:Buffer.from('test\n').toString('base64')}]}});
        assert.equal(refSha,base);refSha=head;
        return ok(200,{data:{createCommitOnBranch:{clientMutationId:branch.slice(16),
          commit:{oid:head,signature:{isValid:true,state:'VALID',wasSignedByGitHub:true}},
          ref:{name:branch,target:{oid:head}}}}});
      }
      if(method==='GET'&&path===C.ROOT+'/git/commits/'+head)
        return ok(200,{sha:head,tree:{sha:tree},parents:[{sha:base}],message:candidateMessage(title)});
      if(method==='GET'&&path===C.ROOT+'/commits/'+head)
        return ok(200,{sha:head,author:BOT,committer:WEB_SIGNER,commit:{tree:{sha:tree},verification:{verified:true,reason:'valid'},message:candidateMessage(title)}});
      if(method==='POST'&&path===C.ROOT+'/git/refs'){
        assert.deepEqual(body,{ref:'refs/heads/'+branch,sha:base});
        f.routes['/git/matching-refs/heads/'+branch]=[{ref:body.ref}];
        return ok(201,{ref:body.ref,object:{sha:base}});
      }
      if(method==='GET'&&path===C.ROOT+'/git/ref/heads/'+branch)
        return ok(200,{ref:'refs/heads/'+branch,object:{sha:refSha}});
      if(method==='POST'&&path===C.ROOT+'/pulls'){
        assert.equal(body.head,branch);assert.equal(body.base,'main');assert.equal(body.draft,true);prBody=body.body;
        f.routes['/pulls?state=all&head='+encodeURIComponent('jlee-ax:'+branch)+'&per_page=100']=[{number:10}];
        return ok(201,{number:10});
      }
      if(method==='GET'&&path===C.ROOT+'/pulls/10')return ok(200,{number:10,state:'open',draft:true,merged:false,
        head:{sha:head,ref:branch,repo:{id:C.REPO_ID}},base:{sha:base,ref:'main',repo:{id:C.REPO_ID}},user:BOT,body:prBody,title});
      if(method==='POST'&&path===C.ROOT+'/issues/10/comments'){
        assert.match(body.body,/^Grace maintainer creation receipt: head=[a-f0-9]{40} base=[a-f0-9]{40} tree=[a-f0-9]{40} manifest=[a-f0-9]{64} nonce=[a-f0-9]{32}$/);
        creationComment={id:88,user:BOT,issue_url:'https://api.github.com'+C.ROOT+'/issues/10',body:body.body,
          created_at:new Date(now()).toISOString(),updated_at:new Date(now()).toISOString(),performed_via_github_app:{id:C.APP_ID}};
        return ok(201,creationComment);
      }
      if(method==='GET'&&path===C.ROOT+'/issues/comments/88')return ok(200,creationComment);
    } else {
      if(method==='PUT'&&path===C.ROOT+'/pulls/'+f.pr.number+'/merge'){
        assert.deepEqual(body,{sha:head,merge_method:'squash',commit_title:title+' (#'+f.pr.number+')',commit_message:OWNER_COAUTHOR});
        return ok(200,{merged:true,sha:MERGED});
      }
    }
    throw new Error('UNEXPECTED_MOCK_CALL');
  };
  let virtualMs=0,networkRequests=0;
  const transport=overrides.timedMs?makeRequest(async(url,opts)=>{
    virtualMs+=overrides.timedMs;networkRequests++;
    const u=new URL(url),path=u.pathname+u.search;
    const result=opts.headers.Authorization==='Bearer fixture-read-token'
      ?{status:200,data:await rawGet(path)}
      :await mock(TOKEN,opts.method,path,opts.body?JSON.parse(opts.body):undefined);
    return {status:result.status,ok:result.status>=200&&result.status<300,
      headers:overrides.responseHeaders?.({path,opts,f,base,head})??new Headers(),json:async()=>result.data};
  },()=>virtualMs):null;
  const get=transport?async path=>{
    const r=await transport('fixture-read-token','GET',path);assert.equal(r.status,200);return r.data;
  }:rawGet;
  const invoke=()=>execute({env:f.env,event:f.event,get,request:transport??mock,now,
    report:(...x)=>reports.push(x),sleep:async ms=>{sleeps.push(ms);},
    keyProvider:()=>{keyReads++;return Buffer.from('synthetic fixture, not a private key');},
    mintToken:async()=>{mints++;if(transport){networkRequests++;virtualMs+=overrides.timedMs;}if(overrides.onMint)overrides.onMint(f,metadata);return metadata;}});
  return {f,rules,calls,reads,reports,sleeps,invoke,counts:()=>({keyReads,mints}),metadata,timing:()=>({elapsed:virtualMs,networkRequests})};
}
const mutations=s=>s.calls.filter(c=>['POST','PUT'].includes(c.method));
const revoked=s=>s.calls.filter(c=>c.method==='DELETE'&&c.path===C.REVOKE_PATH).length;
test('E2E local: real candidate gates + mock App writes produce one bot PR; second delivery fails before key',async()=>{
  const s=scenario('create');
  const result=await s.invoke();
  assert.equal(result.result,'BOT_PR_CREATED');
  assert.deepEqual(mutations(s).map(c=>c.path),[C.ROOT+'/git/refs',C.GRAPHQL,C.ROOT+'/pulls',C.ROOT+'/issues/10/comments']);
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});assert.equal(revoked(s),1);
  await assert.rejects(s.invoke(),{message:'BRANCH_ALREADY_EXISTS_OR_COLLIDES'});
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});assert.equal(mutations(s).length,4);
});
test('E2E local: real merge gates + mock App merge exact head, verify bot and one revoke',async()=>{
  const s=scenario('merge'),result=await s.invoke();
  assert.equal(result.result,'BOT_PR_MERGED');assert.equal(result.commit,MERGED);
  assert.equal(mutations(s).length,1);assert.equal(mutations(s)[0].method,'PUT');
  assert.equal(revoked(s),1);assert.deepEqual(s.counts(),{keyReads:1,mints:1});
});
for(const [mode,name,mutate] of [
  ['create','nonowner',s=>s.f.event.sender.id++],
  ['create','edited comment',s=>s.f.routes['/issues/comments/20'].updated_at=new Date(s.f.now()).toISOString()],
  ['create','wrong main',s=>s.f.routes['/branches/main'].commit.sha='f'.repeat(40)],
  ['create','rules changed',s=>s.rules.ruleset.updated_at='2027-01-01T00:00:00Z'],
  ['merge','nonowner',s=>s.f.event.sender.id++],
  ['merge','failed CI',s=>s.f.runs.workflow_runs[0].conclusion='failure'],
  ['merge','forged check source',s=>s.f.checkRuns.check_runs[0].app.id=1],
  ['merge','wrong head',s=>s.f.pr.head.sha='f'.repeat(40)],
  ['merge','bypass granted',s=>s.f.ruleset.bypass_actors=[{actor_id:C.APP_ID}]],
]){
  test('E2E reject before key or token: '+mode+' '+name,async()=>{
    const s=scenario(mode);mutate(s);await assert.rejects(s.invoke());
    assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(s.calls.length,0);
  });
}
for(const [name,change,code] of [
  ['missing credit',()=> 'Candidate review','LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID'],
  ['duplicate credit',m=>m+'\n'+OWNER_COAUTHOR,'LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID'],
  ['wrong identity',m=>m.replace('298689536+jlee-ax','999+jlee-ax'),'LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID'],
  ['injected extra credit',m=>m+'\nCo-authored-by: other <other@example.invalid>','LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID'],
  ['unexpected title',m=>m.replace('Candidate review','Changed title'),'LIVE_MERGE_TITLE_OR_TUPLE_INVALID'],
]){
  test('merge preflight refuses '+name+' before mint',async()=>{
    const s=scenario('merge');s.f.commit.message=change(s.f.commit.message);s.f.commitAuthor.commit.message=s.f.commit.message;
    await assert.rejects(s.invoke(),{message:code});assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(s.calls.length,0);
  });
}
test('merge preflight refuses raw/display message disagreement before mint',async()=>{
  const s=scenario('merge');s.f.commitAuthor.commit.message='Candidate review';
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_CANDIDATE_COAUTHOR_INVALID'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(s.calls.length,0);
});
test('merge preflight refuses an edited PR title instead of using mutable title',async()=>{
  const s=scenario('merge');s.f.pr.title='Changed title';
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_TITLE_OR_TUPLE_INVALID'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(s.calls.length,0);
});
test('changed title after mint fails before PUT and revokes',async()=>{
  const s=scenario('merge',{onMint:f=>{f.pr.title='Changed title';}});
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_TITLE_OR_TUPLE_INVALID'});
  assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
for(const [name,change] of [
  ['missing owner trailer',()=> 'Candidate review'],
  ['wrong owner trailer',m=>m.replace('298689536+jlee-ax','999+jlee-ax')],
  ['duplicate owner trailer',m=>m+'\n'+OWNER_COAUTHOR],
  ['changed headline',m=>m.replace('Candidate review','Wrong title')],
  ['unknown coauthor',m=>m+'\nCo-authored-by: other <other@example.invalid>'],
  ['unexpected blank line',m=>m+'\n\n'],
]){
  test('create refuses '+name+' before PR and revokes',async()=>{
    const s=scenario('create',{request:({method,path,head,tree,base})=>{
      if(method==='GET'&&path.endsWith('/git/commits/'+head))return {status:200,data:{sha:head,tree:{sha:tree},parents:[{sha:base}],message:change(candidateMessage('Candidate review'))}};
    }});
    await assert.rejects(s.invoke(),{message:'LIVE_COMMIT_OWNER_COAUTHOR_INVALID'});
    assert.equal(mutations(s).length,2);assert.equal(revoked(s),1);
  });
}
test('create accepts a normal terminal newline difference only',async()=>{
  const s=scenario('create',{request:({method,path,head,tree,base})=>{
    if(method==='GET'&&path.endsWith('/git/commits/'+head))return {status:200,data:{sha:head,tree:{sha:tree},parents:[{sha:base}],message:candidateMessage('Candidate review')+'\n'}};
  }});
  assert.equal((await s.invoke()).result,'BOT_PR_CREATED');assert.equal(mutations(s).length,4);assert.equal(revoked(s),1);
});
for(const [name,change] of [
  ['missing owner trailer',()=> 'Candidate review (#7)'],
  ['wrong owner identity',m=>m.replace('298689536+jlee-ax','999+jlee-ax')],
  ['duplicate owner trailer',m=>m+'\n'+OWNER_COAUTHOR],
  ['duplicate bot trailer',m=>m+'\n'+BOT_COAUTHOR+'\n'+BOT_COAUTHOR],
  ['unexpected extra coauthor',m=>m+'\nCo-authored-by: other <other@example.invalid>'],
  ['unexpected title',m=>m.replace('Candidate review','Wrong title')],
  ['unexpected PR suffix',m=>m.replace('(#7)','(#8)')],
  ['unexpected extra blank line',m=>m+'\n\n'],
]){
  test('merge final readback rejects '+name+' without replay',async()=>{
    const s=scenario('merge',{readback:({path,readbackCommit,readbackDisplay})=>{
      if(path.endsWith('/git/commits/'+MERGED)){const c=readbackCommit();return {...c,message:change(c.message)};}
      if(path.endsWith('/commits/'+MERGED)){const c=readbackDisplay();return {...c,commit:{...c.commit,message:change(c.commit.message)}};}
    }});
    await assert.rejects(s.invoke(),{message:'LIVE_MERGE_OWNER_COAUTHOR_CONFLICT'});
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  });
}
test('merge final readback refuses raw/display trailer disagreement',async()=>{
  const s=scenario('merge',{readback:({path,readbackDisplay})=>{
    if(path.endsWith('/commits/'+MERGED)&&!path.includes('/git/')){const c=readbackDisplay();return {...c,commit:{...c.commit,message:c.commit.message+'\n'+BOT_COAUTHOR}};}
  }});
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_OWNER_COAUTHOR_CONFLICT'});
  assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
for(const [name,change] of [
  ['normal terminal newline',m=>m+'\n'],
  ['known redundant bot trailer',m=>m+'\n'+BOT_COAUTHOR],
  ['known bot trailer before owner',m=>m.replace(OWNER_COAUTHOR,BOT_COAUTHOR+'\n'+OWNER_COAUTHOR)],
]){
  test('merge final readback accepts only '+name,async()=>{
    const s=scenario('merge',{readback:({path,readbackCommit,readbackDisplay})=>{
      if(path.endsWith('/git/commits/'+MERGED)){const c=readbackCommit();return {...c,message:change(c.message)};}
      if(path.endsWith('/commits/'+MERGED)){const c=readbackDisplay();return {...c,commit:{...c.commit,message:change(c.commit.message)}};}
    }});
    assert.equal((await s.invoke()).result,'BOT_PR_MERGED');assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  });
}
test('minted token with unexpected rights is revoked and no writes happen',async()=>{
  const s=scenario('create',{onMint:(_f,m)=>m.permissions.workflows='write'});
  await assert.rejects(s.invoke(),{message:'LIVE_TOKEN_SCOPE_INVALID'});
  assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('wrong repository scope is revoked before writes',async()=>{
  const s=scenario('create',{request:({path})=>path.startsWith('/installation/repositories')?
    {status:200,data:{total_count:1,repositories:[{id:42,full_name:'wrong/repo'}]}}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_TOKEN_REPOSITORY_SCOPE_INVALID'});
  assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('late candidate comment edit after mint prevents every write and revokes',async()=>{
  const s=scenario('create',{onMint:f=>f.routes['/issues/comments/20'].body+='changed'});
  await assert.rejects(s.invoke());assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('wrong bot commit identity leaves nonce branch only, no PR, and revokes',async()=>{
  const s=scenario('create',{request:({method,path,head,tree})=>method==='GET'&&path.endsWith('/commits/'+head)&&!path.includes('/git/')?
    {status:200,data:{sha:head,author:{id:12,login:'not-bot'},committer:WEB_SIGNER,commit:{tree:{sha:tree},verification:{verified:true,reason:'valid'}}}}:undefined});
  await assert.rejects(s.invoke(),{message:'COMMIT_NOT_BOT_AUTHORED'});
  assert.equal(mutations(s).length,2);assert.equal(revoked(s),1);
});
test('base moves after commit creation; leave nonce branch and stop',async()=>{
  const s=scenario('create',{request:({method,path,f})=>{
    if(method==='POST'&&path===C.GRAPHQL)f.routes['/branches/main'].commit.sha='f'.repeat(40);
  }});
  await assert.rejects(s.invoke());assert.equal(mutations(s).length,2);assert.equal(revoked(s),1);
});
test('ref already exists at write (race); no update, retry, or PR',async()=>{
  const s=scenario('create',{request:({method,path})=>method==='POST'&&path.endsWith('/git/refs')?{status:422,data:null}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_API_POST_HTTP_422'});
  assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('PR creation denied after ref; no cleanup or retry; revoke',async()=>{
  const s=scenario('create',{request:({method,path})=>method==='POST'&&path.endsWith('/pulls')?{status:403,data:null}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_API_POST_HTTP_403'});
  assert.equal(mutations(s).length,3);assert.equal(revoked(s),1);
});
test('late merge CI failure after mint prevents merge and revokes',async()=>{
  const s=scenario('merge',{onMint:f=>f.runs.workflow_runs[0].conclusion='failure'});
  await assert.rejects(s.invoke());assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('merge conflict is one-shot, revoked, no retry',async()=>{
  const s=scenario('merge',{request:({method})=>method==='PUT'?{status:409,data:null}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_API_PUT_HTTP_409'});
  assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('merge readback tolerates stale PR and main, no new App-token calls or repeated PUT',async()=>{
  let prReads=0,mainReads=0;
  const s=scenario('merge',{readback:({path,base,f})=>{
    if(path.endsWith('/pulls/7')&&++prReads===1)return {...f.pr,merged:false};
    if(path.endsWith('/branches/main')&&++mainReads===1)return {commit:{sha:base},protected:true};
  }});
  const r=await s.invoke();
  assert.equal(r.result,'BOT_PR_MERGED');assert.equal(r.response,'accepted');
  assert.deepEqual(s.sleeps,[1000,2000]);assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  assert.deepEqual(s.reports[0],['LIVE_MERGE_ACCEPTED_SHA',MERGED]);
  assert.deepEqual(s.reports[1],['LIVE_APP_TOKEN_REVOKED']);
});
test('merge transport response lost after commit: read-only exact proof reconciles without PUT replay',async()=>{
  const s=scenario('merge',{request:({method})=>{if(method==='PUT')throw new Error('simulated transport loss');}});
  const r=await s.invoke();assert.equal(r.result,'BOT_PR_MERGED');assert.equal(r.response,'reconciled');
  assert.equal(r.commit,MERGED);assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  assert.deepEqual(s.reports[0],['LIVE_MERGE_RESPONSE_UNCERTAIN']);
});
test('merge response HTTP 502 reconciles only by independent read-only proof',async()=>{
  const s=scenario('merge',{request:({method})=>method==='PUT'?{status:502,data:null}:undefined});
  assert.equal((await s.invoke()).response,'reconciled');assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('transient read errors and missing merge actor recover through bounded GET only',async()=>{
  let prReads=0,commitReads=0;
  const s=scenario('merge',{readback:({path,readbackPR})=>{
    if(path.endsWith('/pulls/7')&&++prReads===1)return {...readbackPR(),merged_by:null};
    if(path.endsWith('/git/commits/'+MERGED)&&++commitReads===1)throw new Error('simulated replica lag');
  }});
  assert.equal((await s.invoke()).result,'BOT_PR_MERGED');assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  assert.deepEqual(s.sleeps,[1000,2000]);
});
// Actual #14 public REST 2026-03-10 returned merged=true, correct bot actor and
// merge_commit_sha=null, despite the GitHub-generated merged event proving the SHA.
const eventPath=C.ROOT+'/issues/7/events?per_page=100&page=1';
for(const missing of ['sha','actor','both']){
  test('merged event independently confirms missing PR '+missing+' metadata without replay',async()=>{
    const s=scenario('merge',{readback:({path,readbackPR,mergedEvent})=>{
      if(path.endsWith('/pulls/7'))return {...readbackPR(),
        ...(missing==='sha'||missing==='both'?{merge_commit_sha:null}:{}),
        ...(missing==='actor'||missing==='both'?{merged_by:null}:{})};
      if(path===eventPath)return [mergedEvent()];
    }});
    const r=await s.invoke();assert.equal(r.result,'BOT_PR_MERGED');assert.equal(r.commit,MERGED);
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);assert.equal(s.sleeps.length,0);
    assert.ok(s.reports.some(x=>x[0]==='LIVE_MERGE_METADATA_EVENT'&&x[1]===40540797443));
  });
}
test('lost merge response can reconcile missing SHA through exact merged event',async()=>{
  const s=scenario('merge',{request:({method})=>method==='PUT'?{status:502,data:null}:undefined,
    readback:({path,readbackPR,mergedEvent})=>path.endsWith('/pulls/7')?{...readbackPR(),merge_commit_sha:null}:
      path===eventPath?[mergedEvent()]:undefined});
  assert.equal((await s.invoke()).response,'reconciled');assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
// Actual #21: PR merged_at 14:37:37Z and unique merged event 14:37:38Z.
// The two GitHub timestamps describe different causal points, not one clock sample.
for(const lostResponse of [false,true]){
  test('ordered PR and event timestamps may differ by one second; lost response='+lostResponse,async()=>{
    let eventId;
    const s=scenario('merge',{
      request:({method})=>method==='PUT'&&lostResponse?{status:502,data:null}:undefined,
      readback:({path,readbackPR,mergedEvent})=>{
        if(path.endsWith('/pulls/7'))return {...readbackPR(),merge_commit_sha:null};
        if(path===eventPath){
          const event=mergedEvent();eventId=event.id;
          return [{...event,created_at:new Date(Date.parse(event.created_at)+1000).toISOString()}];
        }
      }
    });
    const result=await s.invoke();assert.equal(result.result,'BOT_PR_MERGED');assert.equal(result.commit,MERGED);
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
    assert.ok(Number.isSafeInteger(eventId));
    assert.ok(s.reports.some(x=>x[0]==='LIVE_MERGE_METADATA_EVENT'&&x[1]===eventId));
    assert.ok(s.reports.some(x=>x[0]==='LIVE_MERGE_COMMITTED_SHA'&&x[1]===MERGED));
  });
}
for(const [name,stamp] of [
  ['before approval','2026-12-23T23:59:59Z'],
  ['after event','2026-12-24T00:10:00Z'],
  ['after observation','2026-12-24T00:10:01Z'],
  ['invalid','not-a-timestamp'],
]){
  test('merged event fallback fails closed: PR merged_at '+name,async()=>{
    const s=scenario('merge',{readback:({path,readbackPR,mergedEvent})=>path.endsWith('/pulls/7')?
      {...readbackPR(),merge_commit_sha:null,merged_at:stamp}:path===eventPath?[mergedEvent()]:undefined});
    await assert.rejects(s.invoke(),{message:'LIVE_MERGE_EVENT_TIME_CONFLICT'});
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
    assert.ok(!s.reports.some(x=>x[0]==='LIVE_MERGE_COMMITTED_SHA'));
  });
}
// JSON timestamps must not acquire meaning through Date.parse coercion.
for(const field of ['approval','event','merged']){
  for(const [name,stamp] of [
    ['single-element array',['2026-12-24T00:09:59Z']],
    ['object',{timestamp:'2026-12-24T00:09:59Z'}],
    ['number',Date.parse('2026-12-24T00:09:59Z')],
    ['boolean',true],
    ['empty string',''],
    ['date only','2026-12-24'],
    ['whitespace',' 2026-12-24T00:09:59Z '],
    ['offset spelling','2026-12-24T00:09:59+00:00'],
    ['space separator','2026-12-24 00:09:59Z'],
    ['calendar rollover','2026-12-23T24:00:00Z'],
    ...(field==='merged'?[]:[['null',null],['missing',undefined]]),
  ]){
    test('timestamp schema rejects '+field+' '+name+' after one submission',async()=>{
      const s=scenario('merge',{readback:({path,f,readbackPR,mergedEvent})=>{
        if(path.endsWith('/pulls/7')){
          // Keep the command valid through preflight; exercise the readback check itself.
          if(field==='approval')f.event.comment.created_at=stamp;
          return {...readbackPR(),merge_commit_sha:null,...(field==='merged'?{merged_at:stamp}:{})};
        }
        if(path===eventPath)return [{...mergedEvent(),...(field==='event'?{created_at:stamp}:{})}];
      }});
      await assert.rejects(s.invoke(),{message:'LIVE_MERGE_EVENT_TIME_CONFLICT'});
      assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
      assert.ok(!s.reports.some(x=>x[0]==='LIVE_MERGE_COMMITTED_SHA'));
    });
  }
}
for(const field of ['approval','event','merged']){
  test('timestamp schema rejects normalized February 30 in '+field,async()=>{
    const valid='2026-03-02T00:09:58Z',invalid='2026-02-30T00:09:58Z';
    const s=scenario('merge',{readback:({path,f,readbackPR,mergedEvent})=>{
      if(path.endsWith('/pulls/7')){
        f.event.comment.created_at=field==='approval'?invalid:valid;
        return {...readbackPR(),merge_commit_sha:null,merged_at:field==='merged'?invalid:valid};
      }
      if(path===eventPath)return [{...mergedEvent(),created_at:field==='event'?invalid:valid}];
    }});
    await assert.rejects(s.invoke(),{message:'LIVE_MERGE_EVENT_TIME_CONFLICT'});
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
    assert.ok(!s.reports.some(x=>x[0]==='LIVE_MERGE_COMMITTED_SHA'));
  });
}
for(const [name,merged,occurred] of [
  ['second precision','2026-12-24T00:09:58Z','2026-12-24T00:09:59Z'],
  ['millisecond precision','2026-12-24T00:09:58.123Z','2026-12-24T00:09:59.456Z'],
  ['equal causal boundary','2026-12-24T00:00:00Z','2026-12-24T00:00:00Z'],
  ['null PR time',null,'2026-12-24T00:09:59Z'],
  ['missing PR time',undefined,'2026-12-24T00:09:59Z'],
]){
  test('timestamp schema preserves '+name+' and never replays',async()=>{
    const s=scenario('merge',{request:({method})=>method==='PUT'?{status:502,data:null}:undefined,
      readback:({path,readbackPR,mergedEvent})=>path.endsWith('/pulls/7')?
        {...readbackPR(),merge_commit_sha:null,merged_at:merged}:path===eventPath?
          [{...mergedEvent(),created_at:occurred}]:undefined});
    const result=await s.invoke();assert.equal(result.result,'BOT_PR_MERGED');
    assert.equal(result.response,'reconciled');assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  });
}
for(const [name,change,code] of [
  ['missing events',()=>[], 'LIVE_MERGE_ACCEPTED_UNCONFIRMED'],
  ['invalid page',()=>({events:[]}), 'LIVE_MERGE_EVENTS_INCOMPLETE'],
  ['page limit',e=>Array.from({length:100},()=>e),'LIVE_MERGE_EVENTS_INCOMPLETE'],
  ['ambiguous merged events',e=>[e,{...e,id:e.id+1}],'LIVE_MERGE_EVENT_AMBIGUOUS'],
  ['wrong event actor',e=>[{...e,actor:{id:42,login:'wrong',type:'User'}}],'LIVE_MERGE_EVENT_ACTOR_CONFLICT'],
  ['wrong event App',e=>[{...e,performed_via_github_app:{id:42}}],'LIVE_MERGE_EVENT_ACTOR_CONFLICT'],
  ['wrong event SHA',e=>[{...e,commit_id:SHA,commit_url:'https://api.github.com'+C.ROOT+'/commits/'+SHA}],'LIVE_MERGE_SHA_CONFLICT'],
  ['invalid event SHA',e=>[{...e,commit_id:null}],'LIVE_MERGE_EVENT_LINK_INVALID'],
  ['wrong event URL',e=>[{...e,url:'https://example.invalid/events/'+e.id}],'LIVE_MERGE_EVENT_LINK_INVALID'],
  ['wrong event commit URL',e=>[{...e,commit_url:'https://api.github.com/repos/other/repo/commits/'+MERGED}],'LIVE_MERGE_EVENT_LINK_INVALID'],
  ['old event',e=>[{...e,created_at:'2026-12-23T23:59:59Z'}],'LIVE_MERGE_EVENT_TIME_CONFLICT'],
  ['future event',e=>[{...e,created_at:'2026-12-24T00:10:01Z'}],'LIVE_MERGE_EVENT_TIME_CONFLICT'],
  ['inconsistent merged_at',e=>[{...e,created_at:'2026-12-24T00:09:58Z'}],'LIVE_MERGE_EVENT_TIME_CONFLICT'],
]){
  test('merged event fallback fails closed: '+name,async()=>{
    const s=scenario('merge',{readback:({path,readbackPR,mergedEvent})=>path.endsWith('/pulls/7')?
      {...readbackPR(),merge_commit_sha:null}:path===eventPath?change(mergedEvent()):undefined});
    await assert.rejects(s.invoke(),{message:code});assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
    assert.ok(!s.reports.some(x=>x[0]==='LIVE_MERGE_COMMITTED_SHA'));
  });
}
for(const [name,prChange,code] of [
  ['explicit actor conflict with absent SHA',()=>({merged_by:{id:42,login:'wrong'},merge_commit_sha:null}),'LIVE_MERGE_ACTOR_CONFLICT'],
  ['explicit SHA conflict with absent actor',()=>({merged_by:null,merge_commit_sha:SHA}),'LIVE_MERGE_SHA_CONFLICT'],
  ['malformed SHA cannot fall back',()=>({merge_commit_sha:'invalid'}),'LIVE_MERGE_SHA_CONFLICT'],
  ['malformed actor cannot fall back',()=>({merged_by:{}}),'LIVE_MERGE_ACTOR_CONFLICT'],
]){
  test('merged event does not override '+name,async()=>{
    const s=scenario('merge',{readback:({path,readbackPR,mergedEvent})=>path.endsWith('/pulls/7')?
      {...readbackPR(),...prChange()}:path===eventPath?[mergedEvent()]:undefined});
    await assert.rejects(s.invoke(),{message:code});assert.ok(!s.reads.includes(eventPath));
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  });
}
test('event-derived SHA stays pinned across transient reads',async()=>{
  let calls=0;
  const s=scenario('merge',{request:({method})=>method==='PUT'?{status:502,data:null}:undefined,
    readback:({path,readbackPR,mergedEvent})=>{
      if(path.endsWith('/pulls/7'))return {...readbackPR(),merge_commit_sha:null};
      if(path===eventPath){const e=mergedEvent();return [++calls===1?e:{...e,commit_id:SHA,commit_url:'https://api.github.com'+C.ROOT+'/commits/'+SHA}];}
      if(path.endsWith('/git/commits/'+MERGED))throw new Error('simulated transport failure');
    }});
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_SHA_CONFLICT'});assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
for(const [accepted,code] of [[true,'LIVE_MERGE_ACCEPTED_UNCONFIRMED'],[false,'LIVE_MERGE_OUTCOME_UNCONFIRMED']]){
  test('bounded stale PR readback: '+code+'; no false success or replay',async()=>{
    const s=scenario('merge',{request:({method})=>{if(method==='PUT'&&!accepted)throw new Error('simulated timeout');},
      readback:({path,f})=>path.endsWith('/pulls/7')?{...f.pr,merged:false}:undefined});
    await assert.rejects(s.invoke(),{message:code});assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
    assert.deepEqual(s.sleeps,[1000,2000,4000,6000]);assert.equal(s.reads.length,5);
    assert.ok(s.reports.every(x=>x[0]!=='LIVE_MERGE_COMMITTED_SHA'));
  });
}
for(const [name,readback,code] of [
  ['wrong actor',({path,readbackPR})=>path.endsWith('/pulls/7')?{...readbackPR(),merged_by:{id:12,login:'wrong'}}:undefined,'LIVE_MERGE_ACTOR_CONFLICT'],
  ['wrong PR head',({path,readbackPR})=>path.endsWith('/pulls/7')?{...readbackPR(),head:{...readbackPR().head,sha:SHA}}:undefined,'LIVE_MERGE_PR_TUPLE_CONFLICT'],
  ['wrong PR base',({path,readbackPR})=>path.endsWith('/pulls/7')?{...readbackPR(),base:{...readbackPR().base,sha:SHA}}:undefined,'LIVE_MERGE_PR_TUPLE_CONFLICT'],
  ['wrong PR repo',({path,readbackPR})=>path.endsWith('/pulls/7')?{...readbackPR(),head:{...readbackPR().head,repo:{id:12}}}:undefined,'LIVE_MERGE_PR_TUPLE_CONFLICT'],
  ['wrong merge SHA',({path,readbackPR})=>path.endsWith('/pulls/7')?{...readbackPR(),merge_commit_sha:SHA}:undefined,'LIVE_MERGE_SHA_CONFLICT'],
  ['wrong commit tree',({path,readbackCommit})=>path.endsWith('/git/commits/'+MERGED)?{...readbackCommit(),tree:{sha:'f'.repeat(40)}}:undefined,'LIVE_MERGE_COMMIT_CONFLICT'],
  ['wrong commit parent',({path,readbackCommit})=>path.endsWith('/git/commits/'+MERGED)?{...readbackCommit(),parents:[{sha:SHA}]}:undefined,'LIVE_MERGE_COMMIT_CONFLICT'],
  ['wrong display parent',({path,readbackDisplay})=>path.endsWith('/commits/'+MERGED)&&!path.includes('/git/')?{...readbackDisplay(),parents:[{sha:SHA}]}:undefined,'LIVE_MERGE_DISPLAY_CONFLICT'],
  ['wrong commit author',({path,readbackDisplay})=>path.endsWith('/commits/'+MERGED)&&!path.includes('/git/')?{...readbackDisplay(),author:{id:12,login:'wrong'}}:undefined,'LIVE_MERGE_ATTRIBUTION_CONFLICT'],
  ['wrong signing evidence',({path,readbackDisplay})=>path.endsWith('/commits/'+MERGED)&&!path.includes('/git/')?{...readbackDisplay(),commit:{...readbackDisplay().commit,verification:{verified:false,reason:'unsigned'}}}:undefined,'LIVE_MERGE_ATTRIBUTION_CONFLICT'],
  ['main moved again',({path})=>path.endsWith('/branches/main')?{commit:{sha:SHA},protected:true}:undefined,'LIVE_MERGE_COMMITTED_MAIN_CHANGED'],
  ['main unprotected',({path})=>path.endsWith('/branches/main')?{commit:{sha:MERGED},protected:false}:undefined,'LIVE_MERGE_COMMITTED_MAIN_UNPROTECTED'],
  ['rules changed',({path,f})=>path.includes('/rulesets/')?{...f.ruleset,bypass_actors:[{actor_id:C.APP_ID}]}:undefined,'LIVE_MERGE_COMMITTED_RULES_UNCONFIRMED'],
]){
  test('merge readback fails closed: '+name,async()=>{
    const s=scenario('merge',{readback});await assert.rejects(s.invoke(),{message:code});
    assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);assert.equal(s.sleeps.length,0);
  });
}
test('verified commit with persistently stale main is distinct from unknown commit',async()=>{
  const s=scenario('merge',{readback:({path,base})=>path.endsWith('/branches/main')?
    {commit:{sha:base},protected:true}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_COMMITTED_MAIN_UNCONFIRMED'});
  assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  assert.equal(s.reports.filter(x=>x[0]==='LIVE_MERGE_COMMITTED_SHA').length,1);
});
test('duplicate delivery after successful reconciliation cannot mint or submit again',async()=>{
  const s=scenario('merge');await s.invoke();await assert.rejects(s.invoke());
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('uncertain response cannot switch to a different observed result SHA after read lag',async()=>{
  let reads=0;
  const s=scenario('merge',{request:({method})=>method==='PUT'?{status:502,data:null}:undefined,
    readback:({path,readbackPR})=>{
      if(path.endsWith('/pulls/7')&&++reads>1)return {...readbackPR(),merge_commit_sha:SHA};
      if(path.endsWith('/git/commits/'+MERGED))throw new Error('simulated read lag');
    }});
  await assert.rejects(s.invoke(),{message:'LIVE_MERGE_SHA_CONFLICT'});assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('revocation error is reported without retry or false completion',async()=>{
  const s=scenario('merge',{request:({method})=>method==='DELETE'?{status:503,data:null}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_TOKEN_REVOCATION_UNCONFIRMED'});
  assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);assert.equal(s.reads.length,0);
});

test('PR creation compare race is detected after mutation with no provenance receipt or retry',async()=>{
  const s=scenario('create',{request:({method,path})=>method==='GET'&&path.endsWith('/pulls/10')?
    {status:200,data:{number:10,state:'open',draft:true,merged:false,head:{sha:'f'.repeat(40)}}}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_PR_IDENTITY_OR_TUPLE_INVALID'});
  assert.equal(mutations(s).length,3);assert.equal(revoked(s),1);
});
test('App receipt creation denied; leave draft unmergeable by this controller and revoke',async()=>{
  const s=scenario('create',{request:({method,path})=>method==='POST'&&path.endsWith('/issues/10/comments')?
    {status:403,data:null}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_API_POST_HTTP_403'});
  assert.equal(mutations(s).length,4);assert.equal(revoked(s),1);
});
test('receipt readback forged user fails; no successful creation result',async()=>{
  const s=scenario('create',{request:({method,path})=>method==='GET'&&path.endsWith('/issues/comments/88')?
    {status:200,data:{id:88,user:{id:12,login:'wrong'}}}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_CREATION_RECEIPT_INVALID'});
  assert.equal(mutations(s).length,4);assert.equal(revoked(s),1);
});
test('only a single pull read requests the schema that exposes the synthetic commit',async()=>{
  const reads=[];
  const request=makeRequest(async(url,opts)=>{
    reads.push([opts.method,opts.headers['X-GitHub-Api-Version']]);
    return {status:200,ok:true,headers:new Headers(),json:async()=>({})};
  });
  for(const route of ['/pulls/38','/pulls/7','/pulls','/pulls/38/reviews?per_page=100',
    '/pulls/38/reviews/123','/pulls/38?detail=1','/pulls/38/','/pulls/0','/git/commits/'+SHA])
    await request(TOKEN,'GET',C.ROOT+route);
  await request(TOKEN,'PUT',C.ROOT+'/pulls/38/merge',{sha:SHA,merge_method:'squash',
    commit_title:'Fix behavior (#38)',commit_message:OWNER_COAUTHOR});
  assert.deepEqual(reads,[
    ['GET','2022-11-28'],['GET','2022-11-28'],
    ...Array.from({length:7},()=>['GET','2026-03-10']),['PUT','2026-03-10']
  ]);
});
for(const kind of ['absent','null','malformed']) {
  test('unavailable synthetic commit stops the live merge before key access: '+kind,async()=>{
    const s=scenario('merge');
    if(kind==='absent')delete s.f.pr.merge_commit_sha;
    else s.f.pr.merge_commit_sha=kind==='null'?null:'bad';
    await assert.rejects(s.invoke(),{message:'SYNTHETIC_MERGE_MISSING'});
    assert.deepEqual(s.counts(),{keyReads:0,mints:0});
    assert.equal(mutations(s).length,0);
  });
}

test('transport deadline blocks ordinary calls but reserves a revocation window',async()=>{
  let clock=100, calls=0;
  const request=makeRequest(async(_url,opts)=>{
    calls++;assert.equal(opts.method,'DELETE');return {status:204,ok:true};
  },()=>clock);
  clock+=120001;
  await assert.rejects(request(TOKEN,'GET',C.ROOT+'/pulls/7'),{message:'LIVE_API_TIME_BUDGET_EXCEEDED'});
  assert.deepEqual(await request(TOKEN,'DELETE',C.REVOKE_PATH),{status:204,data:null});
  clock+=20000;
  await assert.rejects(request(TOKEN,'DELETE',C.REVOKE_PATH),{message:'LIVE_API_TIME_BUDGET_EXCEEDED'});
  assert.equal(calls,1);
});

test('GraphQL expected head CAS refusal leaves nonce branch, no PR, revokes once',async()=>{
  const s=scenario('create',{request:({method,path})=>method==='POST'&&path===C.GRAPHQL?
    {status:200,data:{errors:[{type:'CONFLICT'}]}}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_GRAPHQL_COMMIT_NOT_CONFIRMED'});
  assert.equal(mutations(s).length,2);assert.equal(revoked(s),1);
});
for(const [name,mutate,code] of [
  ['wrong GraphQL nonce',r=>r.clientMutationId='wrong','LIVE_GRAPHQL_REF_RESULT_INVALID'],
  ['wrong returned ref',r=>r.ref.name='main','LIVE_GRAPHQL_REF_RESULT_INVALID'],
  ['wrong returned ref head',r=>r.ref.target.oid='f'.repeat(40),'LIVE_GRAPHQL_REF_RESULT_INVALID'],
  ['missing signing proof',r=>r.commit.signature=null,'LIVE_GRAPHQL_SIGNATURE_INVALID'],
  ['invalid signing proof',r=>r.commit.signature.isValid=false,'LIVE_GRAPHQL_SIGNATURE_INVALID'],
  ['not GitHub-signed',r=>r.commit.signature.wasSignedByGitHub=false,'LIVE_GRAPHQL_SIGNATURE_INVALID'],
]){
  test('GraphQL commit rejects '+name+' and never opens PR',async()=>{
    const s=scenario('create',{request:({method,path,head,branch})=>{
      if(method!=='POST'||path!==C.GRAPHQL)return;
      const r={clientMutationId:branch.slice(16),commit:{oid:head,signature:{isValid:true,state:'VALID',wasSignedByGitHub:true}},ref:{name:branch,target:{oid:head}}};
      mutate(r);return {status:200,data:{data:{createCommitOnBranch:r}}};
    }});
    await assert.rejects(s.invoke(),{message:code});assert.equal(mutations(s).length,2);assert.equal(revoked(s),1);
  });
}
test('signed GraphQL commit with wrong actual tree stops before PR',async()=>{
  const s=scenario('create',{request:({method,path,head,base})=>method==='GET'&&path.endsWith('/git/commits/'+head)?
    {status:200,data:{sha:head,tree:{sha:'f'.repeat(40)},parents:[{sha:base}]}}:undefined});
  await assert.rejects(s.invoke(),{message:'LIVE_COMMIT_TREE_INVALID'});assert.equal(mutations(s).length,2);assert.equal(revoked(s),1);
});
test('changed main after nonce branch creation stops before GraphQL mutation',async()=>{
  const s=scenario('create',{request:({method,path,f})=>{if(method==='POST'&&path.endsWith('/git/refs'))f.routes['/branches/main'].commit.sha='f'.repeat(40)}});
  await assert.rejects(s.invoke());assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('transport permits only fixed GraphQL mutation, bounded exact repo nonce branch and additions',async()=>{
  const valid={query:C.CREATE_COMMIT,variables:{input:{branch:{repositoryNameWithOwner:C.REPO,branchName:'grace/candidate-'+'d'.repeat(32)},expectedHeadOid:SHA,clientMutationId:'d'.repeat(32),message:{headline:'Fix behavior',body:OWNER_COAUTHOR},fileChanges:{additions:[{path:'tests/test_new.py',contents:'dGVzdAo='}]}}}};
  let network=0;
  const request=makeRequest(async(url,opts)=>{network++;assert.equal(url,'https://api.github.com/graphql');assert.deepEqual(JSON.parse(opts.body),valid);return {status:200,ok:true,json:async()=>({data:{}})}});
  for(const edit of [
    x=>x.query='mutation { deleteRef }',
    x=>x.variables.input.branch.repositoryNameWithOwner='other/repo',
    x=>x.variables.input.branch.branchName='main',
    x=>x.variables.input.expectedHeadOid='short',
    x=>x.variables.input.clientMutationId='f'.repeat(32),
    x=>x.variables.input.message.body='extra',
    x=>delete x.variables.input.message.body,
    x=>x.variables.input.message.body=OWNER_COAUTHOR+'\n'+OWNER_COAUTHOR,
    x=>x.variables.input.message.body='Co-authored-by: other <other@example.invalid>',
    x=>x.variables.input.message.author='jlee-ax',
    x=>x.variables.input.message.headline='title\n'+OWNER_COAUTHOR,
    x=>x.variables.input.fileChanges.deletions=[{path:'tests/test_new.py'}],
    x=>x.variables.input.fileChanges.additions[0].path='.github/workflows/evil.yml',
    x=>x.variables.input.fileChanges.additions[0].contents='dGVzdAo',
    x=>x.variables.input.fileChanges.additions.push({...x.variables.input.fileChanges.additions[0]})
  ]){
    const bad=structuredClone(valid);edit(bad);await assert.rejects(request(TOKEN,'POST',C.GRAPHQL,bad));
  }
  assert.equal(network,0);
  await assert.rejects(request(TOKEN,'POST',C.ROOT+'/git/commits',{}));
  assert.equal(network,0);
  await request(TOKEN,'POST',C.GRAPHQL,valid);assert.equal(network,1);
});
test('transport permits only exact SHA-bound squash title and fixed owner trailer',async()=>{
  const valid={sha:SHA,merge_method:'squash',commit_title:'Fix behavior (#7)',commit_message:OWNER_COAUTHOR};
  let calls=0;const request=makeRequest(async(url,opts)=>{calls++;assert.equal(url,'https://api.github.com'+C.ROOT+'/pulls/7/merge');assert.deepEqual(JSON.parse(opts.body),valid);return {status:200,ok:true,json:async()=>({merged:true,sha:MERGED})};});
  for(const edit of [
    x=>delete x.commit_title,x=>delete x.commit_message,x=>x.commit_message='',
    x=>x.commit_message=OWNER_COAUTHOR+'\n'+OWNER_COAUTHOR,
    x=>x.commit_message='Co-authored-by: other <other@example.invalid>',
    x=>x.commit_title='Fix behavior (#8)',x=>x.commit_title='Fix behavior\n (#7)',
    x=>x.commit_title=' (#7)',x=>x.commit_title='Fix behavior #6 (#7)',
    x=>x.commit_title='Fix behavior\tthere (#7)',x=>x.author='jlee-ax',
  ]){const bad=structuredClone(valid);edit(bad);await assert.rejects(request(TOKEN,'PUT',C.ROOT+'/pulls/7/merge',bad),{message:'LIVE_MERGE_REQUEST_INVALID'});}
  assert.equal(calls,0);await request(TOKEN,'PUT',C.ROOT+'/pulls/7/merge',valid);assert.equal(calls,1);
});
test('JWT signature and bounded lifetime with synthetic in-memory key only',()=>{
  const {privateKey,publicKey}=crypto.generateKeyPairSync('rsa',{modulusLength:2048});
  const t=1800000000000, jwt=jwtForApp(privateKey,()=>t);
  const [h,p,sig]=jwt.split('.');
  assert.deepEqual(JSON.parse(Buffer.from(h,'base64url')),{alg:'RS256',typ:'JWT'});
  assert.deepEqual(JSON.parse(Buffer.from(p,'base64url')),{iat:t/1000-60,exp:t/1000+540,iss:String(C.APP_ID)});
  assert.ok(crypto.verify('RSA-SHA256',Buffer.from(h+'.'+p),publicKey,Buffer.from(sig,'base64url')));
});
test('transport rejects other repository, direct main ref update, and wrong branch/method without any network',async()=>{
  let network=0;
  const request=makeRequest(async()=>{network++;throw new Error('unexpected network')});
  for(const [method,path,body] of [
    ['GET','/repos/other/repo/pulls/1'],['PATCH',C.ROOT+'/git/refs/heads/main',{sha:SHA}],
    ['POST',C.ROOT+'/git/refs',{ref:'refs/heads/main',sha:SHA}],
    ['POST',C.ROOT+'/pulls',{head:'other',base:'main',draft:true}],
    ['PUT',C.ROOT+'/pulls/7/merge',{sha:SHA,merge_method:'merge'}],
    ['POST',C.ROOT+'/actions/workflows/x/dispatches',{}],
  ]) await assert.rejects(request(TOKEN,method,path,body));
  assert.equal(network,0);
});
test('workflow exact immutable loader, no candidate checkout, no key until validated execute step',()=>{
  const content=fs.readFileSync('.github/workflows/grace-maintainer-live.yml','utf8');
  const expected="name: Grace maintainer live controller\non:\n  issue_comment:\n    types: [created]\n\npermissions:\n  contents: read\n  pull-requests: read\n  issues: read\n  actions: read\n  checks: read\n  statuses: read\n\njobs:\n  preflight:\n    if: >-\n      github.repository_id == '1412646681' &&\n      github.event.repository.owner.id == 298689536 &&\n      github.event.sender.id == 298689536 &&\n      github.run_attempt == '1' &&\n      (\n        (github.event.issue.number == 6 && github.event.issue.id == 7238728226 &&\n         !github.event.issue.pull_request && startsWith(github.event.comment.body, '/grace-maintainer create ')) ||\n        (github.event.issue.pull_request && startsWith(github.event.comment.body, '/grace-maintainer merge '))\n      )\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - name: Load immutable trusted controller (no candidate checkout)\n        env:\n          GH_TOKEN: ${{ github.token }}\n        shell: bash\n        run: |\n          set -euo pipefail\n          [[ \"$GITHUB_SHA\" =~ ^[a-f0-9]{40}$ ]]\n          [[ \"$GITHUB_REF\" == refs/heads/main ]]\n          [[ \"$GITHUB_REPOSITORY\" == jlee-ax/jupyter-live-mcp ]]\n          dir=\"$RUNNER_TEMP/grace-live-trusted\"\n          mkdir -m 700 -- \"$dir\"\n          for file in grace-approval-gate.cjs grace-merge-gate.cjs grace-candidate-gate.cjs grace-live-runner.cjs grace-reviewer-publisher.cjs; do\n            curl --fail --silent --show-error --max-time 30 \\\n              --header \"Authorization: Bearer $GH_TOKEN\" \\\n              --header \"Accept: application/vnd.github.raw+json\" \\\n              --header \"X-GitHub-Api-Version: 2026-03-10\" \\\n              --output \"$dir/$file\" \\\n              \"https://api.github.com/repos/jlee-ax/jupyter-live-mcp/contents/.github/scripts/$file?ref=$GITHUB_SHA\"\n          done\n      - name: Validate owner command and exact evidence (no key)\n        env:\n          GH_TOKEN: ${{ github.token }}\n        run: node \"$RUNNER_TEMP/grace-live-trusted/grace-live-runner.cjs\" preflight\n\n  execute:\n    needs: preflight\n    # Serialize writes; if GitHub replaces a pending run, no retry is allowed.\n    concurrency:\n      group: grace-maintainer-jupyter\n      cancel-in-progress: false\n    if: needs.preflight.result == 'success'\n    runs-on: ubuntu-latest\n    timeout-minutes: 10\n    environment: grace-maintainer\n    steps:\n      - name: Independently load trusted controller at event main SHA\n        env:\n          GH_TOKEN: ${{ github.token }}\n        shell: bash\n        run: |\n          set -euo pipefail\n          [[ \"$GITHUB_SHA\" =~ ^[a-f0-9]{40}$ ]]\n          [[ \"$GITHUB_REF\" == refs/heads/main ]]\n          [[ \"$GITHUB_REPOSITORY\" == jlee-ax/jupyter-live-mcp ]]\n          dir=\"$RUNNER_TEMP/grace-live-trusted\"\n          mkdir -m 700 -- \"$dir\"\n          for file in grace-approval-gate.cjs grace-merge-gate.cjs grace-candidate-gate.cjs grace-live-runner.cjs grace-reviewer-publisher.cjs; do\n            curl --fail --silent --show-error --max-time 30 \\\n              --header \"Authorization: Bearer $GH_TOKEN\" \\\n              --header \"Accept: application/vnd.github.raw+json\" \\\n              --header \"X-GitHub-Api-Version: 2026-03-10\" \\\n              --output \"$dir/$file\" \\\n              \"https://api.github.com/repos/jlee-ax/jupyter-live-mcp/contents/.github/scripts/$file?ref=$GITHUB_SHA\"\n          done\n      - name: Repeat preflight without key\n        env:\n          GH_TOKEN: ${{ github.token }}\n        run: node \"$RUNNER_TEMP/grace-live-trusted/grace-live-runner.cjs\" preflight\n      - name: Execute one exact operation and revoke App token\n        env:\n          GH_TOKEN: ${{ github.token }}\n          GRACE_APP_KEY: ${{ secrets.GRACE_MAINTAINER_PRIVATE_KEY }}\n        run: node \"$RUNNER_TEMP/grace-live-trusted/grace-live-runner.cjs\" execute\n";
  assert.equal(content,expected,'review required for workflow change');
  assert.equal((content.match(/secrets\.GRACE_MAINTAINER_PRIVATE_KEY/g)||[]).length,1);
  const blocks=[...content.matchAll(/        run: \|\n((?: {10}.*\n)+)/g)].map(m=>m[1].split('\n').map(l=>l.slice(10)).join('\n'));
  assert.equal(blocks.length,2);assert.equal(blocks[0],blocks[1]);
  for(const script of blocks)assert.equal(spawnSync('bash',['-n'],{input:script}).status,0);
});

test('intrinsic review absent before key and no mutation',async()=>{
  const s=scenario('merge');s.f.reviews=[];await assert.rejects(s.invoke(),{message:'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(mutations(s).length,0);
});
test('intrinsic review dismissed after mint revokes once without merge',async()=>{
  const s=scenario('merge',{onMint:f=>f.review.state='DISMISSED'});
  await assert.rejects(s.invoke(),{message:'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT'});
  assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);assert.deepEqual(s.counts(),{keyReads:1,mints:1});
});
test('late final review readback changes after initial and post-mint proofs',async()=>{
  const s=scenario('merge'),get=s.f.get;let reads=0;
  s.f.get=async path=>{
    if(path.endsWith('/pulls/7/reviews/650')&&++reads===6)return {...s.f.review,state:'DISMISSED'};
    return get(path);
  };
  await assert.rejects(s.invoke(),{message:'INDEPENDENT_REVIEW_CHANGED'});
  assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('immutable owner age expires in final awaited review proof before key',async()=>{
  const s=scenario('merge'),get=s.f.get;let reads=0;
  s.f.get=async path=>{
    const r=await get(path);
    if(path.endsWith('/pulls/7/reviews/650')&&++reads===2)s.f.clock=Date.parse(s.f.event.comment.created_at)+15*60*1000+1;
    return r;
  };
  await assert.rejects(s.invoke(),{message:'INDEPENDENT_REVIEW_OR_OWNER_EXPIRED'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(mutations(s).length,0);
});
test('immutable owner age expires in final awaited review proof after mint without merge',async()=>{
  const s=scenario('merge'),get=s.f.get;let reads=0;
  s.f.get=async path=>{
    const r=await get(path);
    if(path.endsWith('/pulls/7/reviews/650')&&++reads===6)s.f.clock=Date.parse(s.f.event.comment.created_at)+15*60*1000+1;
    return r;
  };
  await assert.rejects(s.invoke(),{message:'INDEPENDENT_REVIEW_OR_OWNER_EXPIRED'});
  assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('complete live read proofs deny contradictory Link, including token repository scope',async()=>{
  for(const path of [C.ROOT+'/pulls/7/reviews?per_page=100',C.ROOT+'/issues/7/comments?per_page=100',
    C.ROOT+'/actions/workflows/467087077/runs?event=issue_comment&per_page=100&page=1',
    '/installation/repositories?per_page=100']){
    let requests=0;
    const request=makeRequest(async()=>{requests++;return {status:200,ok:true,headers:new Headers({Link:'<next>; rel="next"'}),json:async()=>{throw Error('must not parse');}};});
    await assert.rejects(request(TOKEN,'GET',path),{message:'LIVE_COMPLETE_LIST_PAGINATED'});
    assert.equal(requests,1);
  }
});

const observedCompareBase='3285d41262dba0ef01dbae1252471292f17d5b8f';
const observedCompareHead='312b480b2ee0e517f5dc57b5fa0c7139aa26d662';
const observedComparePath=C.ROOT+'/compare/'+observedCompareBase+'...'+observedCompareHead;
const actualSelfFirst='<https://api.github.com/repositories/1412646681/compare/'+observedCompareBase+'...'+observedCompareHead+'?per_page=100&page=1>; rel="first"';
test('live immutable compare unpaged exact route only; unsafe variants never reach network',async()=>{
  const requests=[];const request=makeRequest(async(url,opts)=>{
    requests.push({url,method:opts.method,redirect:opts.redirect});
    return {status:200,ok:true,headers:new Headers(),json:async()=>({total_commits:1,commits:[{sha:observedCompareHead}]})};
  });
  assert.deepEqual((await request(TOKEN,'GET',observedComparePath)).data,{total_commits:1,commits:[{sha:observedCompareHead}]});
  for(const path of [observedComparePath+'?per_page=100&page=1',observedComparePath+'?page=2',observedComparePath+'?',
    C.ROOT+'/compare/main...'+observedCompareHead,C.ROOT+'/compare/'+observedCompareBase.toUpperCase()+'...'+observedCompareHead,
    C.ROOT+'/compare/'+observedCompareBase,C.ROOT+'/compare',C.ROOT+'/Compare/'+observedCompareBase+'...'+observedCompareHead,
    C.ROOT+'/%63ompare/'+observedCompareBase+'...'+observedCompareHead,C.ROOT+'/x/../compare/'+observedCompareBase+'...'+observedCompareHead])
    await assert.rejects(request(TOKEN,'GET',path),{message:'LIVE_COMPARE_PATH_INVALID'});
  await assert.rejects(request(TOKEN,'POST',observedComparePath,{}),{message:'LIVE_COMPARE_PATH_INVALID'});
  assert.deepEqual(requests,[{url:'https://api.github.com'+observedComparePath,method:'GET',redirect:'error'}]);
});
test('live unpaged compare refuses any Link including observed self-first; all paged routes stay strict',async()=>{
  for(const link of [actualSelfFirst,'','<https://api.github.com'+observedComparePath+'?page=2>; rel="next"',
    '<https://example.invalid>; rel="first"',actualSelfFirst+', '+actualSelfFirst]){
    let requests=0;const request=makeRequest(async()=>{
      requests++;return {status:200,ok:true,headers:new Headers({Link:link}),json:async()=>{throw Error('must not parse');}};
    });
    await assert.rejects(request(TOKEN,'GET',observedComparePath),{message:'LIVE_COMPARE_PAGINATED'});
    await assert.rejects(request(TOKEN,'GET',C.ROOT+'/pulls/7/reviews?per_page=100'),{message:'LIVE_COMPLETE_LIST_PAGINATED'});
    assert.equal(requests,2);
  }
});
test('actual native mock merge transport uses unpaged compare throughout all fresh gates',async()=>{
  const comparisons=[];const s=scenario('merge',{timedMs:1,responseHeaders:({path,base,head})=>{
    if(path.includes('/compare/')){assert.equal(path,C.ROOT+'/compare/'+base+'...'+head);comparisons.push(path);}
    return new Headers();
  }});
  assert.equal((await s.invoke()).result,'BOT_PR_MERGED');
  assert.ok(comparisons.length>=3);assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});
});
test('observed compare self-first injected into actual full read-only merge gate denies before key',async()=>{
  const s=scenario('merge',{timedMs:1,responseHeaders:({path})=>path.includes('/compare/')?new Headers({Link:actualSelfFirst}):new Headers()});
  await assert.rejects(s.invoke(),{message:'LIVE_COMPARE_PAGINATED'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(mutations(s).length,0);assert.equal(revoked(s),0);
});

function conflictingHistoricalCommand(f,kind){
  const p=require('./grace-reviewer-publisher.cjs'),packet={...f.reviewPacket,nonce:'9'.repeat(32)};
  if(kind==='legacy'){packet.schema=1;delete packet.registration;}
  const raw=Buffer.from(p.encode(packet)),created_at='2026-12-23T23:58:22Z';
  const c={...f.reviewComment,id:58,created_at,updated_at:kind==='edited'?'2026-12-23T23:58:23Z':created_at,
    body:'/grace-reviewer publish digest='+p.hash(raw)+' packet='+raw.toString('base64url')};
  f.creationComments.push(c);f.pr.comments++;
}
for(const kind of ['legacy','edited'])test('canonical historical '+kind+' same-head command fails before key',async()=>{
  const s=scenario('merge');conflictingHistoricalCommand(s.f,kind);
  await assert.rejects(s.invoke(),{message:'INDEPENDENT_REVIEW_DUPLICATE_DISPATCH'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(mutations(s).length,0);
});
for(const [name,mutate,code] of [
  ['publisher rerun',f=>{f.publisherRun.run_attempt=2;f.publisherRun.status='in_progress';f.publisherRun.conclusion=null;},'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN'],
  ['CI rerun',f=>{f.runs.workflow_runs[0].run_attempt=2;f.runs.workflow_runs[0].status='in_progress';f.runs.workflow_runs[0].conclusion=null;},'CI_LATEST_NOT_SUCCESSFUL'],
  ['owner duplicate dispatch',f=>conflictingHistoricalCommand(f,'current'),'INDEPENDENT_REVIEW_DUPLICATE_DISPATCH'],
])test('late '+name+' during sixth direct review GET prevents one-shot PUT',async()=>{
  const s=scenario('merge'),get=s.f.get;let reads=0;
  s.f.get=async path=>{if(path.endsWith('/reviews/650')&&++reads===6)mutate(s.f);return get(path);};
  await assert.rejects(s.invoke(),{message:code});
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
});
test('E2E normal protected merge supports exact proven safe reviewer resume',async()=>{
  const s=scenario('merge');addSafeResume(s.f);
  const result=await s.invoke();assert.equal(result.result,'BOT_PR_MERGED');
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});assert.equal(mutations(s).length,1);assert.equal(revoked(s),1);
});
test('canonical unrelated-original recovery nonce reuse fails before key',async()=>{
  const s=scenario('merge'),{resume,packet}=addSafeResume(s.f),P=require('./grace-reviewer-publisher.cjs');
  const raw=Buffer.from(P.encode({...packet,original_comment:999,original_digest:'8'.repeat(64),prior_run:720}));
  const earlier={...resume,id:58,created_at:'2026-12-23T23:58:16Z',updated_at:'2026-12-23T23:58:16Z',
    body:'/grace-reviewer resume digest='+P.hash(raw)+' packet='+raw.toString('base64url')};
  s.f.creationComments.push(earlier);s.f.pr.comments++;
  await assert.rejects(s.invoke(),{message:'INDEPENDENT_RESUME_TUPLE_INVALID'});
  assert.deepEqual(s.counts(),{keyReads:0,mints:0});assert.equal(mutations(s).length,0);
});

function tenChangedPaths(f){
  const before=f.manifest;
  for(let i=0;i<8;i++){
    const path='tests/test_budget_'+i+'.py',bytes=Buffer.from('assert '+i+' == '+i+'\\n');
    const sha=crypto.createHash('sha1').update(Buffer.concat([Buffer.from('blob '+bytes.length+'\0'),bytes])).digest('hex');
    f.files.push({filename:path,status:'added'});
    f.newTree.tree.push({path,mode:'100644',type:'blob',sha,size:bytes.length});
    f.blobs[sha]={sha,size:bytes.length,encoding:'base64',content:bytes.toString('base64')};
    f.changes.push([path,null,sha,'100644']);
  }
  f.changes.sort((a,b)=>a[0]<b[0]?-1:a[0]>b[0]?1:0);
  f.manifest=crypto.createHash('sha256').update(JSON.stringify(f.changes)).digest('hex');
  f.pr.body=f.pr.body.replace(before,f.manifest);f.pr.changed_files=f.files.length;
  f.creationReceipt.body=f.creationReceipt.body.replace(before,f.manifest);
}
test('bounded measured ten-path inert HTTP gate within existing 120s at 500ms/read',async()=>{
  const s=scenario('merge',{timedMs:500});tenChangedPaths(s.f);
  assert.equal((await s.invoke()).result,'BOT_PR_MERGED');
  assert.equal(s.f.files.length,10);
  assert.equal(s.f.calls.filter(p=>p.includes('/git/blobs/')).length,10);
  assert.ok(s.timing().elapsed<120000);assert.equal(revoked(s),1);assert.equal(mutations(s).length,1);
  console.log('LIVE_TIMED_TEN_PATH_PASS '+JSON.stringify(s.timing()));
});
test('bounded slow ten-path HTTP gate denies PUT and revokes known token in reserved window',async()=>{
  const s=scenario('merge',{timedMs:1000});tenChangedPaths(s.f);
  await assert.rejects(s.invoke(),{message:'LIVE_API_TIME_BUDGET_EXCEEDED'});
  assert.deepEqual(s.counts(),{keyReads:1,mints:1});assert.equal(mutations(s).length,0);assert.equal(revoked(s),1);
  assert.ok(s.timing().elapsed<=140000);
  console.log('LIVE_TIMED_TEN_PATH_STOP '+JSON.stringify(s.timing()));
});
test('invalid blob bytes are not admitted before mint',async()=>{
  const s=scenario('merge'),blob=Object.values(s.f.blobs)[0];blob.content=Buffer.from('different').toString('base64');
  await assert.rejects(s.invoke());assert.deepEqual(s.counts(),{keyReads:0,mints:0});
});
