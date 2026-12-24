'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {createHash}=require('node:crypto');
const {fixture}=require('./grace-candidate-gate.test.cjs');
const {permitted,isReadmePath,readmeText,architectureBlock,checkReadmePair,validateCandidateTree,loadCandidateAdditions}=require('./grace-candidate-gate.cjs');
const {checkSafeFiles}=require('./grace-merge-gate.cjs');
const {makeRequest,constants:C}=require('./grace-live-runner.cjs');
const BASE='a'.repeat(40),OLD='b'.repeat(40),TREE='c'.repeat(40);
const FILES=['README.md','README.ko.md'];
const chart='flowchart TB\n    A["Controller"]\n    B["Server"]\n    A -->|"Authenticated REST"| B';
const nextChart=chart.replace('"Server"','"Jupyter Server"');
const markdown=(heading,diagram=chart)=>Buffer.from('# '+heading+'\n\n```mermaid\n'+diagram+'\n```\n','utf8');
const hash=(alg,bytes)=>createHash(alg).update(bytes).digest('hex');
const blob=(bytes)=>({sha:hash('sha1',Buffer.concat([Buffer.from('blob '+bytes.length+'\0'),bytes])),size:bytes.length,encoding:'base64',content:bytes.toString('base64')});
function docsFixture({english=markdown('EN updated',nextChart),korean=markdown('KO updated',nextChart),add=false}={}){
  const f=fixture(), old=f.routes['/git/trees/'+OLD+'?recursive=1'].tree;
  const next=f.routes['/git/trees/'+TREE+'?recursive=1'].tree;
  next.splice(next.findIndex(x=>x.path==='tests/test_new.py'),1);
  const before=[markdown('EN'),markdown('KO')], after=[english,korean], changes=[];
  for(let i=0;i<FILES.length;i++){
    const name=FILES[i],b=blob(before[i]),n=blob(after[i]);
    if(!(add&&i===0))old.push({path:name,type:'blob',mode:'100644',sha:b.sha,size:b.size});
    next.push({path:name,type:'blob',mode:'100644',sha:n.sha,size:n.size});
    f.routes['/git/blobs/'+n.sha]=n;
    if(b.sha!==n.sha || (add&&i===0))changes.push([name,add&&i===0?null:b.sha,n.sha,'100644']);
  }
  changes.sort((a,b)=>a[0]<b[0]?-1:a[0]>b[0]?1:0);
  const manifest=hash('sha256',JSON.stringify(changes));
  return {...f,manifest,changes,after:new Map(FILES.map((p,i)=>[p,after[i]]))};
}
const prove=f=>validateCandidateTree({get:f.get,base:BASE,tree:TREE,manifest:f.manifest});

test('trusted checkout has one identical bilingual architecture flowchart',()=>{
  const root=path.resolve(__dirname,'../..');
  checkReadmePair(fs.readFileSync(path.join(root,FILES[0])),fs.readFileSync(path.join(root,FILES[1])));
});
test('README allowance is exact and case-sensitive; other Markdown never qualifies',()=>{
  for(const p of FILES){assert.equal(isReadmePath(p),true);assert.equal(permitted(p),true);}
  for(const p of ['README.MD','readme.md','README.ja.md','README.ko.md.bak','docs/README.md','.github/README.md','CHANGELOG.md','../README.md','README.md\n','README.md\0','./README.md','README.md/extra']){
    assert.equal(isReadmePath(p),false);assert.equal(permitted(p),false,p);
  }
  assert.equal(permitted('src/jupyter_live_mcp/session.py'),true);
  assert.equal(permitted('tests/test_session.py'),true);
});
test('accepts immutable paired root README modifications only, returns exact bytes',async()=>{
  const f=docsFixture();
  assert.deepEqual(await prove(f),f.changes);
  assert.deepEqual(await loadCandidateAdditions({get:f.get,base:BASE,tree:TREE,manifest:f.manifest}),
    f.changes.map(([name])=>({path:name,contents:f.after.get(name).toString('base64')})));
});
test('unchanged paired counterpart is still read and parity checked',async()=>{
  const f=docsFixture({english:markdown('EN prose only'),korean:markdown('KO')});
  assert.equal(f.changes.length,1);
  assert.deepEqual(await prove(f),f.changes);
  const unchanged=blob(markdown('KO')).sha;
  assert.ok(f.reads.includes('/git/blobs/'+unchanged));
});
for(const [name,opts,code] of [
  ['one changed diagram with unchanged counterpart',{korean:markdown('KO')},'README_DIAGRAM_PARITY_MISMATCH'],
  ['new README instead of existing file',{add:true},'README_CHANGE_NOT_ALLOWED'],
  ['binary content',{english:Buffer.from([0xff,0x00])},'README_TEXT_INVALID'],
  ['NUL content',{english:Buffer.concat([markdown('EN'),Buffer.from([0])])},'README_TEXT_INVALID'],
  ['empty README',{english:Buffer.alloc(0)},'README_CHANGE_NOT_ALLOWED'],
  ['too large',{english:Buffer.alloc(64*1024+1,65)},'README_CHANGE_NOT_ALLOWED'],
])test('reject immutable README candidate: '+name,async()=>{
  await assert.rejects(prove(docsFixture(opts)),{message:code});
});
for(const [name,mutate,code] of [
  ['symlink',e=>e.mode='120000','TREE_MODE_INVALID'],
  ['executable',e=>e.mode='100755','TREE_MODE_INVALID'],
  ['nested path',e=>e.path='docs/README.md','TREE_TOPOLOGY_INVALID'],
  ['traversal',e=>e.path='../README.md','TREE_ENTRY_INVALID'],
  ['case collision',(e,f)=>f.routes['/git/trees/'+TREE+'?recursive=1'].tree.push({...e,path:'readme.md'}),'TREE_ENTRY_INVALID'],
])test('reject README tree mode/path: '+name,async()=>{
  const f=docsFixture();const entry=f.routes['/git/trees/'+TREE+'?recursive=1'].tree.find(e=>e.path===FILES[0]);mutate(entry,f);
  await assert.rejects(prove(f),{message:code});
});
test('merge comparison permits both exact paths only as modifications',()=>{
  checkSafeFiles(FILES.map(filename=>({filename,status:'modified'})));
  for(const file of [{filename:FILES[0],status:'added'},{filename:FILES[1],status:'removed'},
    {filename:FILES[0],status:'renamed',previous_filename:'other.md'},
    {filename:'docs/README.md',status:'modified'},{filename:'README.fr.md',status:'modified'}])
    assert.throws(()=>checkSafeFiles([file]),{message:'CANDIDATE_PATH_OUTSIDE_SCOPE'});
});
for(const [name,bad] of [
  ['missing Mermaid',Buffer.from('# plain text\n')],
  ['Mermaid hidden by HTML comment',Buffer.from('<!--\n'+markdown('hidden').toString()+'-->\n')],
  ['Mermaid hidden inside outer backtick fence',Buffer.from('````markdown\n'+markdown('hidden').toString()+'````\n')],
  ['Mermaid hidden inside outer tilde fence',Buffer.from('~~~~markdown\n'+markdown('hidden').toString()+'~~~~\n')],
  ['two Mermaid blocks',Buffer.concat([markdown('one'),markdown('two')])],
  ['unclosed group',markdown('bad',chart.replace('    A[','    subgraph Group["missing end"]\n    A['))],
  ['unknown endpoint',markdown('bad',chart.replace('| B','| Missing'))],
  ['duplicate node',markdown('bad',chart.replace('    B[','    A['))],
  ['unsafe directive',markdown('bad',chart+'\n%%{init: {"securityLevel":"loose"}}%%')],
  ['unsafe HTML label',markdown('bad',chart.replace('"Controller"','"<script>"'))],
  ['click command',markdown('bad',chart+'\n    click A "https://example.invalid"')],
])test('reject unsupported diagram syntax: '+name,()=>{
  assert.throws(()=>architectureBlock(readmeText(bad)),/README_DIAGRAM_(?:BLOCK|SYNTAX)_INVALID/);
});
test('parity handles localized prose and conventional CRLF, not different graph edges',()=>{
  checkReadmePair(markdown('English'),Buffer.from(markdown('한국어').toString().replaceAll('\n','\r\n')));
  assert.throws(()=>checkReadmePair(markdown('EN'),markdown('KO',nextChart)),{message:'README_DIAGRAM_PARITY_MISMATCH'});
});
test('GraphQL transport accepts exact bounded README text and rejects unsafe payloads before network',async()=>{
  const input={query:C.CREATE_COMMIT,variables:{input:{branch:{repositoryNameWithOwner:C.REPO,branchName:'grace/candidate-'+'d'.repeat(32)},expectedHeadOid:BASE,clientMutationId:'d'.repeat(32),message:{headline:'Update architecture',body:'Co-authored-by: jlee-ax <298689536+jlee-ax@users.noreply.github.com>'},fileChanges:{additions:FILES.map(p=>({path:p,contents:markdown(p).toString('base64')}))}}}};
  let calls=0;
  const request=makeRequest(async(url,opts)=>{calls++;assert.equal(url,'https://api.github.com/graphql');assert.deepEqual(JSON.parse(opts.body),input);return {status:200,ok:true,json:async()=>({data:{}})};});
  for(const mutate of [
    v=>v.variables.input.fileChanges.additions[0].path='docs/README.md',
    v=>v.variables.input.fileChanges.additions[0].contents=Buffer.from([0]).toString('base64'),
    v=>v.variables.input.fileChanges.additions[0].contents=Buffer.alloc(64*1024+1,65).toString('base64'),
    v=>v.variables.input.fileChanges.additions[0].contents=Buffer.from('not a diagram').toString('base64'),
    v=>v.variables.input.fileChanges.additions[0].contents=markdown('Different',nextChart).toString('base64'),
  ]){const bad=structuredClone(input);mutate(bad);await assert.rejects(request('mock-token','POST',C.GRAPHQL,bad));}
  assert.equal(calls,0);await request('mock-token','POST',C.GRAPHQL,input);assert.equal(calls,1);
});
