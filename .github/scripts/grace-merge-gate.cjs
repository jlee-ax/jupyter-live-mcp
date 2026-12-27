'use strict';

// Read-only live preflight. The independently reviewed caller is responsible
// for issuing a one-shot SHA-bound merge, and only after recorded ChatGPT Allow.
const { isDeepStrictEqual } = require('node:util');
const { validate, requireEvidence, constants: C } = require('./grace-approval-gate.cjs');

const BOT = { id: 373008157, login: 'grace-maintainer[bot]' };
const REPO = 'jlee-ax/jupyter-live-mcp';
const ACTIONS_ID = 15368;
const RULESET_ID = 30399475;
// Owner-approved three-context rule amendment; exact timestamp read from GitHub.
const RULESET_UPDATED = Date.parse('2026-12-24T15:40:59.439+09:00');
const REQUIRED = [...C.JOBS, ...C.VALIDATOR_JOBS];
const PULL_PARAMETERS = {
  required_approving_review_count: 0, dismiss_stale_reviews_on_push: false,
  required_reviewers: [], require_code_owner_review: false, require_last_push_approval: false,
  required_review_thread_resolution: false, require_extra_approval_for_unattributed_changes: true,
  allowed_merge_methods: ['merge', 'squash', 'rebase'],
};

function bot(user) {
  return user?.id === BOT.id && user.login === BOT.login
    && (user.type === undefined || user.type === 'Bot');
}
function checkBotPR(pr) {
  requireEvidence(bot(pr.user) && /^grace\/candidate-[a-f0-9]{32}$/.test(pr.head.ref)
    && !/[\r\n]/.test(pr.head.ref), 'PR_NOT_BOT_CANDIDATE');
  requireEvidence(pr.mergeable === true && pr.mergeable_state === 'clean', 'PR_MERGEABLE_NOT_CLEAN');
}
function parseCandidateBody(body, cmd) {
  const m = typeof body === 'string' && body.match(
    /^Automated maintenance candidate\. Reviewed before creation; no auto-merge\.\n\nCandidate tree: ([a-f0-9]{40})\nManifest SHA-256: ([a-f0-9]{64})\nBase: ([a-f0-9]{40})\nExact owner approval is required before merging\.$/);
  requireEvidence(m && m[0] === body && m[3] === cmd.base, 'PR_CANDIDATE_BODY_INVALID');
  return { tree: m[1], manifest: m[2], base: m[3] };
}
// A linked Git commit author can be spoofed with commit metadata; PR
// conversation comments identify the actual API actor. Require an exact
// creation receipt issued by the app for this immutable candidate.
const RECEIPT_PREFIX = 'Grace maintainer creation receipt:';
function creationReceiptBody({ head, base, tree, manifest, nonce }) {
  const exactHex = (s, n) => typeof s === 'string' && s.length === n && /^[a-f0-9]+$/.test(s);
  requireEvidence(exactHex(head, 40) && exactHex(base, 40) && exactHex(tree, 40)
    && exactHex(manifest, 64) && exactHex(nonce, 32), 'CREATION_RECEIPT_TUPLE_INVALID');
  return RECEIPT_PREFIX + ' head=' + head + ' base=' + base + ' tree=' + tree
    + ' manifest=' + manifest + ' nonce=' + nonce;
}
function checkCreationReceipt(receipt, prNumber, expectedBody) {
  requireEvidence(receipt?.body === expectedBody && typeof expectedBody === 'string'
    && expectedBody.startsWith(RECEIPT_PREFIX) && bot(receipt.user) && receipt.user.type === 'Bot'
    && Number.isSafeInteger(receipt.id) && receipt.id > 0
    && Number.isSafeInteger(prNumber) && prNumber > 0
    && receipt.issue_url === 'https://api.github.com' + C.ROOT + '/issues/' + prNumber
    && receipt.created_at === receipt.updated_at
    && Number.isFinite(Date.parse(receipt.created_at))
    && (receipt.performed_via_github_app == null || receipt.performed_via_github_app.id === 6373254),
  'CREATION_RECEIPT_INVALID');
  return { id: receipt.id, body: receipt.body, created_at: receipt.created_at, updated_at: receipt.updated_at };
}
async function readCreationReceipt(read, pr, cmd, candidate, approvalComment) {
  const comments = await read('/issues/' + cmd.pr + '/comments?per_page=100');
  requireEvidence(Array.isArray(comments) && comments.length < 100
    && (pr.comments === undefined || (Number.isSafeInteger(pr.comments)
      && pr.comments === comments.length)), 'CREATION_RECEIPT_LIST_INCOMPLETE');
  const receipts = comments.filter(c => typeof c?.body === 'string' && c.body.startsWith(RECEIPT_PREFIX));
  requireEvidence(receipts.length === 1, 'CREATION_RECEIPT_MISSING_OR_DUPLICATED');
  const receipt = checkCreationReceipt(receipts[0], cmd.pr,
    creationReceiptBody({ head: cmd.head, base: cmd.base, tree: candidate.tree,
      manifest: candidate.manifest, nonce: pr.head.ref.slice('grace/candidate-'.length) }));
  requireEvidence(Date.parse(receipt.created_at) <= Date.parse(approvalComment.created_at),
    'CREATION_RECEIPT_INVALID');
  return receipt;
}
// GraphQL createCommitOnBranch derives the author from the authenticated
// caller, while GitHub signs web-style commits. Permit only that known signing
// identity or the bot itself, and require GitHub's REST verification evidence.
function checkCommitAttribution(display) {
  requireEvidence(bot(display?.author) && display.author.type === 'Bot',
    'COMMIT_NOT_BOT_AUTHORED');
  const signer = display.committer;
  requireEvidence((bot(signer) && signer.type === 'Bot')
    || (signer?.id === 19864447 && signer.login === 'web-flow' && signer.type === 'User'),
  'COMMIT_SIGNER_NOT_TRUSTED');
  requireEvidence(display.commit?.verification?.verified === true
    && display.commit.verification.reason === 'valid', 'COMMIT_SIGNATURE_NOT_VALID');
}
function checkBotAuthor(commit, cmd, candidate) {
  requireEvidence(commit?.sha === cmd.head, 'COMMIT_NOT_BOT_AUTHORED');
  checkCommitAttribution(commit);
  requireEvidence(commit.commit?.tree?.sha === candidate.tree, 'HEAD_CANDIDATE_TREE_MISMATCH');
}
function checkSafeFiles(files, manifest) {
  const { permitted, isReadmePath, releaseExtra, constants: { RELEASE } } = require('./grace-approval-gate.cjs');
  const seen = new Set();
  for (const file of files) {
    const extra = manifest === RELEASE.manifest && file.status === 'modified' && releaseExtra(file.filename);
    requireEvidence((permitted(file.filename) || extra) && !seen.has(file.filename)
      && ['added','modified'].includes(file.status) && file.previous_filename === undefined
      && (!isReadmePath(file.filename) || file.status === 'modified'),
    'CANDIDATE_PATH_OUTSIDE_SCOPE');
    seen.add(file.filename);
  }
}
async function verifyCandidateTreeProof(get, cmd, candidate, files) {
  const { validateCandidateTree } = require('./grace-candidate-gate.cjs');
  const proof = await validateCandidateTree({ get, base: cmd.base, tree: candidate.tree,
    manifest: candidate.manifest });
  const changes = Array.isArray(proof) ? proof : proof?.changes;
  requireEvidence(Array.isArray(changes) && changes.length === files.length
    && changes.every(([path, previous, next]) => files.some(f => f.filename === path
      && (candidate.manifest !== C.RELEASE.manifest || f.sha === next)
      && f.status === (previous === null ? 'added' : 'modified'))),
  'CANDIDATE_COMPARISON_TREE_MISMATCH');
}
function checkRuleDefinitions(rules) {
  requireEvidence(Array.isArray(rules) && rules.length === 4, 'RULES_MISSING_OR_CHANGED');
  const byType = new Map(rules.map(r => [r.type, r]));
  requireEvidence(byType.size === 4 && byType.has('deletion') && byType.has('non_fast_forward')
    && isDeepStrictEqual(byType.get('pull_request')?.parameters, PULL_PARAMETERS),
  'RULES_MISSING_OR_CHANGED');
  const status = byType.get('required_status_checks')?.parameters;
  requireEvidence(status?.strict_required_status_checks_policy === true
    && status.do_not_enforce_on_create === false && Array.isArray(status.required_status_checks)
    && status.required_status_checks.length === REQUIRED.length
    && REQUIRED.every(name => status.required_status_checks.filter(c =>
      c.context === name && c.integration_id === ACTIONS_ID).length === 1),
  'RULES_CHECKS_NOT_STRICT');
}
async function checkRules(read) {
  const set = await read('/rulesets/' + RULESET_ID);
  requireEvidence(set?.id === RULESET_ID && set.target === 'branch'
    && set.source_type === 'Repository' && set.source === REPO && set.enforcement === 'active'
    && Date.parse(set.updated_at) === RULESET_UPDATED
    && isDeepStrictEqual(set.conditions?.ref_name, { include: ['refs/heads/main'], exclude: [] })
    && (set.bypass_actors === undefined || (Array.isArray(set.bypass_actors) && set.bypass_actors.length === 0))
    && (set.current_user_can_bypass === undefined || set.current_user_can_bypass === 'never'),
  'RULESET_NOT_PINNED_OR_BYPASS');
  checkRuleDefinitions(set.rules);
  const effective = await read('/rules/branches/main?per_page=100&page=1');
  requireEvidence(Array.isArray(effective) && effective.every(r => r.ruleset_id === RULESET_ID
    && r.ruleset_source_type === 'Repository' && r.ruleset_source === REPO),
  'EFFECTIVE_RULES_MISMATCH');
  checkRuleDefinitions(effective);
}
async function checkAuthenticChecks(read, cmd, groups) {
  const all = await read('/commits/' + cmd.head + '/check-runs?filter=all&per_page=100');
  requireEvidence(Array.isArray(all?.check_runs) && Number.isSafeInteger(all.total_count)
    && all.total_count === all.check_runs.length && all.total_count <= 100, 'CHECK_RUN_LIST_INCOMPLETE');
  for (const { run, jobs } of groups) {
    requireEvidence(Number.isSafeInteger(run.check_suite_id), 'CHECK_SUITE_ID_MISSING');
    for (const job of jobs) {
      const checks = all.check_runs.filter(c => c.name === job.name);
      const matching = checks.filter(c => c.id === job.id);
      requireEvidence(Number.isSafeInteger(job.id) && matching.length === 1
        && checks.every(c => Number.isSafeInteger(c.id) && c.app?.id === ACTIONS_ID
          && c.head_sha === cmd.head && c.id <= job.id),
      'CHECK_RUN_MISSING_FORGED_OR_NEWER');
      const check = matching[0];
      requireEvidence(check.status === 'completed' && check.conclusion === 'success'
        && check.check_suite?.id === run.check_suite_id
        && check.details_url === 'https://github.com/' + REPO + '/actions/runs/' + run.id + '/job/' + job.id,
      'CHECK_RUN_NOT_AUTHENTIC_SUCCESS');
    }
  }
}
// Review proof is read-only and imports the existing trusted canonical publisher
// lazily: the publisher itself imports this gate for existing rules checks.
const positiveId = value => Number.isSafeInteger(value) && value > 0;
const exactSHA = value => typeof value === 'string' && /^[a-f0-9]{40}$/.test(value);
function githubStamp(value) {
  if(typeof value!=='string'||!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$/.test(value))return NaN;
  const stamp=Date.parse(value), normalized=value.length===20?value.slice(0,-1)+'.000Z':value;
  return Number.isFinite(stamp)&&new Date(stamp).toISOString()===normalized?stamp:NaN;
}
const isOwner = value => value?.id===C.OWNER_ID && value.login==='jlee-ax';
const REVIEW_ACTOR = {id:373222178,login:'grace-reviewer[bot]'};
const reviewActor = value => value?.id===REVIEW_ACTOR.id && value.login===REVIEW_ACTOR.login && value.type==='Bot';
const maybeReviewer = value => value?.id===REVIEW_ACTOR.id || value?.login===REVIEW_ACTOR.login;
const ownerComment = (comment,pr) => positiveId(comment?.id)&&isOwner(comment.user)&&
  comment.author_association==='OWNER'&&comment.issue_url==='https://api.github.com'+C.ROOT+'/issues/'+pr&&
  typeof comment.body==='string'&&Number.isFinite(githubStamp(comment.created_at))&&comment.updated_at===comment.created_at;
const validList = (values) => Array.isArray(values)&&values.length<100&&values.every(x=>positiveId(x?.id))&&
  new Set(values.map(x=>x.id)).size===values.length;
function exactReviewHistory(list,head) {
  requireEvidence(validList(list),'INDEPENDENT_REVIEW_HISTORY_INCOMPLETE');
  const own=list.filter(r=>maybeReviewer(r.user));
  requireEvidence(own.every(r=>reviewActor(r.user)&&exactSHA(r.commit_id)), 'INDEPENDENT_REVIEW_ACTOR_INVALID');
  const exact=own.filter(r=>r.commit_id===head);
  requireEvidence(exact.length===1&&exact[0].state==='APPROVED'&&typeof exact[0].body==='string'&&
    Number.isFinite(githubStamp(exact[0].submitted_at)), 'INDEPENDENT_APPROVAL_MISSING_OR_CONFLICT');
  return {own,review:exact[0]};
}
function freshMergeReview(proof,approvalComment,now) {
  const reviewed=githubStamp(proof?.reviewedAt), approved=githubStamp(approvalComment?.created_at);
  requireEvidence(Number.isFinite(reviewed)&&Number.isFinite(approved)&&reviewed<=approved&&approved<=now&&
    now-approved<=C.TTL_MS&&now-reviewed<=24*60*60*1000,'INDEPENDENT_REVIEW_OR_OWNER_EXPIRED');
}
const REVIEW_STEPS={
  preflight:['Load trusted immutable main reviewer only (no candidate checkout)',
    'Validate exact independent review dispatch and public visibility without key'],
  publish:['Independently reload exact trusted main reviewer','Revalidate without reviewer key',
    'Publish at most one exact-head review and revoke token']
};
const runTitle=(pr,comment)=>'Grace reviewer PR '+pr+' comment '+comment;
function validPublisherRun(r,p,comment,constants) {
  return positiveId(r?.id)&&r.workflow_id===constants.REVIEW_WORKFLOW_ID&&r.path===constants.REVIEW_WORKFLOW_PATH&&
    r.display_title===runTitle(p.pr,comment.id)&&r.event==='issue_comment'&&r.head_sha===p.base&&r.head_branch==='main'&&
    r.repository?.id===C.REPO_ID&&r.head_repository?.id===C.REPO_ID&&isOwner(r.actor)&&isOwner(r.triggering_actor)&&
    r.run_attempt===1&&r.status==='completed'&&Number.isFinite(githubStamp(r.run_started_at))&&
    Number.isFinite(githubStamp(r.updated_at))&&githubStamp(comment.created_at)<=githubStamp(r.run_started_at)&&
    githubStamp(r.run_started_at)<=githubStamp(r.updated_at);
}
async function publisherRun(read,history,p,comment,constants,success,expectedId) {
  const found=history.filter(r=>r.display_title===runTitle(p.pr,comment.id));
  requireEvidence(found.length===1&&validPublisherRun(found[0],p,comment,constants)&&
    found[0].conclusion===(success?'success':'failure')&&(!expectedId||found[0].id===expectedId),
    'INDEPENDENT_PUBLISHER_RUN_NOT_PROVEN');
  const run=await read('/actions/runs/'+found[0].id);
  requireEvidence(validPublisherRun(run,p,comment,constants)&&run.id===found[0].id&&run.conclusion===found[0].conclusion&&
    run.run_started_at===found[0].run_started_at&&run.updated_at===found[0].updated_at,'INDEPENDENT_PUBLISHER_RUN_CHANGED');
  const result=await read('/actions/runs/'+run.id+'/attempts/1/jobs?per_page=100');
  requireEvidence(result?.total_count===2&&validList(result.jobs)&&result.jobs.length===2,'INDEPENDENT_PUBLISHER_JOB_MATRIX');
  const pre=result.jobs.filter(j=>j.name==='preflight'),pub=result.jobs.filter(j=>j.name==='publish');
  requireEvidence(pre.length===1&&pub.length===1&&[pre[0],pub[0]].every(j=>
    j.run_id===run.id&&j.run_attempt===1&&j.head_sha===p.base&&j.status==='completed'&&Array.isArray(j.steps)),
    'INDEPENDENT_PUBLISHER_JOB_IDENTITY');
  const preflight=pre[0],publish=pub[0];
  const begin=githubStamp(run.run_started_at), end=githubStamp(run.updated_at);
  const preStart=githubStamp(preflight.started_at),preEnd=githubStamp(preflight.completed_at);
  requireEvidence(Number.isFinite(preStart)&&Number.isFinite(preEnd)&&begin<=preStart&&preStart<=preEnd&&preEnd<=end,
    'INDEPENDENT_PUBLISHER_JOB_TIME');
  if(success){
    const pubStart=githubStamp(publish.started_at),pubEnd=githubStamp(publish.completed_at);
    requireEvidence([preflight,publish].every(j=>j.conclusion==='success'&&REVIEW_STEPS[j.name].every(name=>{
      const steps=j.steps.filter(s=>s.name===name);
      return steps.length===1&&steps[0].status==='completed'&&steps[0].conclusion==='success';
    }))&&Number.isFinite(pubStart)&&Number.isFinite(pubEnd)&&preEnd<=pubStart&&pubStart<=pubEnd&&pubEnd<=end,
      'INDEPENDENT_PUBLISHER_JOB_FAILED');
  }else{
    requireEvidence(preflight.conclusion==='failure'&&publish.conclusion==='skipped'&&publish.steps.length===0&&
      (publish.runner_id===null||publish.runner_id===0)&&(publish.runner_name===null||publish.runner_name===''),
      'INDEPENDENT_PRIOR_PUBLISHER_MAY_HAVE_STARTED');
  }
  return {run,preflight,publish};
}
// Historical uniqueness is deliberately schema-independent: exactly the
// canonical raw decision, not the current packet parser's accepted schema or
// the other comment's current freshness/edit state, determines conflicts.
function canonicalHistoricalPublish(body,publisher){
  const m=typeof body==='string'&&body.match(/^\/grace-reviewer publish digest=([a-f0-9]{64}) packet=([A-Za-z0-9_-]{1,20000})$/);
  if(!m||m[0]!==body)return null;
  try{
    const raw=Buffer.from(m[2],'base64url');
    if(raw.toString('base64url')!==m[2]||publisher.hash(raw)!==m[1])return null;
    const value=JSON.parse(raw.toString('utf8'));
    return Buffer.from(publisher.encode(value)).equals(raw)?value:null;
  }catch{return null;}
}
async function readIndependentReview(read,pr,cmd,candidate,approvalComment,groups,now,observed=null) {
  const publisher=require('./grace-reviewer-publisher.cjs'),constants=publisher.constants;
  const {own,review}=exactReviewHistory(observed?.history??await read('/pulls/'+cmd.pr+'/reviews?per_page=100'),cmd.head);
  const direct=observed?.direct??await read('/pulls/'+cmd.pr+'/reviews/'+review.id);
  const suffix=review.body.match(/\nReview decision digest: ([a-f0-9]{64})\nReview nonce: ([a-f0-9]{32})$/);
  requireEvidence(suffix&&suffix.index+suffix[0].length===review.body.length,'INDEPENDENT_REVIEW_BODY_INVALID');
  const digest=suffix[1],nonce=suffix[2];
  requireEvidence(!own.some(r=>r.id!==review.id&&typeof r.body==='string'&&r.body.includes('Review nonce: '+nonce)),
    'INDEPENDENT_REVIEW_NONCE_REUSED');
  const comments=await read('/issues/'+cmd.pr+'/comments?per_page=100');
  requireEvidence(validList(comments)&&Number.isSafeInteger(pr.comments)&&pr.comments===comments.length,
    'INDEPENDENT_REVIEW_COMMENT_HISTORY_INCOMPLETE');
  const originals=comments.filter(c=>typeof c.body==='string'&&c.body.startsWith('/grace-reviewer publish digest='+digest+' '));
  requireEvidence(originals.length===1&&ownerComment(originals[0],cmd.pr),'INDEPENDENT_REVIEW_OWNER_PACKET_MISSING');
  const original=originals[0];
  let p;
  try{p=publisher.parse(original.body,original.created_at,now());}
  catch{requireEvidence(false,'INDEPENDENT_REVIEW_PACKET_INVALID');}
  requireEvidence(p&&p.mode==='routine'&&p.verdict==='APPROVE'&&p.pr===cmd.pr&&p.head===cmd.head&&
    p.base===cmd.base&&p.tree===candidate.tree&&p.digest===digest&&p.nonce===nonce&&publisher.body(p)===review.body&&
    p.workflow_runs.ci===groups[0].run.id&&p.workflow_runs.validator===groups[1].run.id,
    'INDEPENDENT_REVIEW_PACKET_TUPLE_MISMATCH');
  const reviewed=githubStamp(p.reviewed_at), approved=githubStamp(approvalComment.created_at), submitted=githubStamp(review.submitted_at);
  requireEvidence(Number.isFinite(reviewed)&&Number.isFinite(approved)&&reviewed<=githubStamp(original.created_at)&&
    githubStamp(original.created_at)<=submitted&&submitted<=approved&&
    groups.every(g=>g.jobs.every(j=>Number.isFinite(githubStamp(j.completed_at))&&githubStamp(j.completed_at)<=reviewed)),
    'INDEPENDENT_REVIEW_CAUSAL_TIME');
  // Check every authenticated same-head owner command, not unrelated public reviews.
  for(const c of comments){
    if(c.id===original.id||!isOwner(c.user))continue;
    const other=canonicalHistoricalPublish(c.body,publisher);
    if(other?.repo===REPO&&other.pr===cmd.pr)
      requireEvidence(other.head!==p.head&&other.nonce!==p.nonce,'INDEPENDENT_REVIEW_DUPLICATE_DISPATCH');
  }
  const resumes=[],otherResumes=[];
  for(const c of comments){
    if(!isOwner(c.user)||typeof c.body!=='string'||!c.body.startsWith('/grace-reviewer resume '))continue;
    let decoded;try{decoded=publisher.parseResume(c.body);}catch{requireEvidence(false,'INDEPENDENT_RESUME_HISTORY_INVALID');}
    if(decoded.original_comment===original.id||decoded.original_digest===digest)resumes.push({c,decoded});
    else otherResumes.push(decoded);
  }
  requireEvidence(resumes.length<=1,'INDEPENDENT_RESUME_AMBIGUOUS');
  const h=await read('/actions/workflows/'+constants.REVIEW_WORKFLOW_ID+'/runs?event=issue_comment&head_sha='+cmd.base+'&per_page=100&page=1');
  requireEvidence(validList(h?.workflow_runs)&&h.total_count===h.workflow_runs.length,'INDEPENDENT_PUBLISHER_HISTORY_INCOMPLETE');
  let dispatch=original,prior=null;
  if(resumes.length){
    const {c,decoded}=resumes[0];
    requireEvidence(ownerComment(c,cmd.pr)&&decoded.pr===cmd.pr&&decoded.original_comment===original.id&&decoded.original_digest===digest&&
      decoded.nonce!==nonce&&!otherResumes.some(x=>x.nonce===decoded.nonce)&&githubStamp(original.created_at)<githubStamp(c.created_at),
      'INDEPENDENT_RESUME_TUPLE_INVALID');
    prior=await publisherRun(read,h.workflow_runs,p,original,constants,false,decoded.prior_run);
    requireEvidence(githubStamp(prior.run.updated_at)<=githubStamp(c.created_at),'INDEPENDENT_RESUME_TIME_INVALID');
    dispatch=c;
  }
  const published=await publisherRun(read,h.workflow_runs,p,dispatch,constants,true);
  requireEvidence(githubStamp(published.publish.started_at)<=submitted&&submitted<=githubStamp(published.publish.completed_at)&&
    githubStamp(published.run.updated_at)<=approved,'INDEPENDENT_REVIEW_PUBLICATION_TIME');
  // The direct review read was acquired before checking current history and
  // publisher evidence, rather than treating an earlier approval snapshot as
  // proof that those independent mutable resources are still current.
  const proof={reviewId:review.id,digest,nonce,bodyHash:publisher.hash(Buffer.from(review.body)),
    submittedAt:review.submitted_at,reviewedAt:p.reviewed_at,originalId:original.id,dispatchId:dispatch.id,
    originalBodyHash:publisher.hash(Buffer.from(original.body)),dispatchBodyHash:publisher.hash(Buffer.from(dispatch.body)),
    originalCreatedAt:original.created_at,dispatchCreatedAt:dispatch.created_at,
    publisherRunId:published.run.id,publisherJobId:published.publish.id,preflightJobId:published.preflight.id,
    priorRunId:prior?.run.id??null,ciRunId:groups[0].run.id,validatorRunId:groups[1].run.id,
    ciAttempt:groups[0].run.run_attempt,validatorAttempt:groups[1].run.run_attempt,
    ciJobIds:groups[0].jobs.map(j=>j.id),validatorJobIds:groups[1].jobs.map(j=>j.id)};
  checkReviewReadback(direct,cmd.head,proof);
  freshMergeReview(proof,approvalComment,now());
  return proof;
}
function checkReviewReadback(review,head,proof){
  const {hash}=require('./grace-reviewer-publisher.cjs');
  requireEvidence(review?.id===proof.reviewId&&reviewActor(review.user)&&review.state==='APPROVED'&&
    review.commit_id===head&&review.submitted_at===proof.submittedAt&&typeof review.body==='string'&&
    hash(Buffer.from(review.body))===proof.bodyHash,'INDEPENDENT_REVIEW_CHANGED');
}
async function recheckIndependentReview(get,receipt,approvalComment,now){
  const read=path=>get(C.ROOT+path);
  const proof=receipt.reviewProof,{hash}=require('./grace-reviewer-publisher.cjs');
  const cmd={pr:receipt.pr,head:receipt.head,base:receipt.base};
  // Re-read the direct review BEFORE the independent mutable resources below.
  // A new run attempt or duplicate dispatch observed at that boundary cannot
  // pass on the basis of the earlier preflight's list/check snapshots.
  const history=await read('/pulls/'+receipt.pr+'/reviews?per_page=100');
  const {review}=exactReviewHistory(history,receipt.head);
  checkReviewReadback(review,receipt.head,proof);
  const direct=await read('/pulls/'+receipt.pr+'/reviews/'+proof.reviewId);
  checkReviewReadback(direct,receipt.head,proof);
  const gates=require('./grace-approval-gate.cjs');
  const pr=await read('/pulls/'+receipt.pr);
  gates.checkPR(pr,cmd);checkBotPR(pr);
  const candidate=parseCandidateBody(pr.body,cmd);
  requireEvidence(candidate.tree===receipt.tree&&candidate.manifest===receipt.manifest,'INDEPENDENT_CANDIDATE_CHANGED');
  requireEvidence(await verifySynthetic(read,pr,cmd,candidate.tree)===receipt.synthetic,'SYNTHETIC_MERGE_CHANGED');
  const runs=await read('/actions/runs?event=pull_request&head_sha='+receipt.head+'&per_page=100');
  requireEvidence(await gates.validatorIdentity(read)===receipt.validatorWorkflowId,'INDEPENDENT_VALIDATOR_CHANGED');
  const run=gates.checkCIRun(runs,cmd,pr),validator=gates.checkCIRun(runs,cmd,pr,C.VALIDATOR_ID,C.VALIDATOR_PATH);
  requireEvidence(run.id===proof.ciRunId&&run.run_attempt===proof.ciAttempt&&
    validator.id===proof.validatorRunId&&validator.run_attempt===proof.validatorAttempt,'INDEPENDENT_CI_ATTEMPT_CHANGED');
  const ciJobs=gates.checkCIJobs(await read('/actions/runs/'+run.id+'/attempts/'+run.run_attempt+'/jobs?per_page=100'),run,cmd,C.JOBS,C.STEPS);
  const validatorJobs=gates.checkCIJobs(await read('/actions/runs/'+validator.id+'/attempts/'+validator.run_attempt+'/jobs?per_page=100'),validator,cmd,C.VALIDATOR_JOBS,C.VALIDATOR_STEPS);
  const groups=[{run,jobs:ciJobs},{run:validator,jobs:validatorJobs}];
  await checkAuthenticChecks(read,cmd,groups);
  const finalProof=await readIndependentReview(read,pr,cmd,candidate,approvalComment,groups,now,{history,direct});
  requireEvidence(isDeepStrictEqual(finalProof,proof),'INDEPENDENT_REVIEW_EVIDENCE_CHANGED');
  for(const [id,bodyHash,createdAt] of [[proof.originalId,proof.originalBodyHash,proof.originalCreatedAt],
    ...(proof.dispatchId===proof.originalId?[]:[[proof.dispatchId,proof.dispatchBodyHash,proof.dispatchCreatedAt]])]){
    const c=await read('/issues/comments/'+id);
    requireEvidence(ownerComment(c,receipt.pr)&&c.id===id&&c.created_at===createdAt&&hash(Buffer.from(c.body))===bodyHash,
      'INDEPENDENT_REVIEW_OWNER_PACKET_CHANGED');
  }
  const latest=exactReviewHistory(await read('/pulls/'+receipt.pr+'/reviews?per_page=100'),receipt.head);
  checkReviewReadback(latest.review,receipt.head,proof);
  gates.checkBranch(await read('/branches/main'),receipt.base,'main');
  const owner=await read('/issues/comments/'+approvalComment.id);
  requireEvidence(ownerComment(owner,receipt.pr)&&owner.id===approvalComment.id&&owner.body===approvalComment.body&&
    owner.created_at===approvalComment.created_at,'INDEPENDENT_MERGE_OWNER_COMMAND_CHANGED');
  // Every resource read is still individually observed, not a native atomic
  // review precondition on the final SHA-bound PUT.
  freshMergeReview(proof,approvalComment,now());
}
async function verifySynthetic(read,pr,cmd,tree){
  requireEvidence(exactSHA(pr.merge_commit_sha),'SYNTHETIC_MERGE_MISSING');
  const synthetic=await read('/git/commits/'+pr.merge_commit_sha);
  requireEvidence(synthetic?.sha===pr.merge_commit_sha&&synthetic.tree?.sha===tree&&
    Array.isArray(synthetic.parents)&&synthetic.parents.length===2&&synthetic.parents[0].sha===cmd.base&&
    synthetic.parents[1].sha===cmd.head,'SYNTHETIC_MERGE_TUPLE_MISMATCH');
  return synthetic.sha;
}

// Always select the merge validation command explicitly; caller cannot turn off
// stricter rules by supplying an alternate verb.
async function validateMerge({ env, event, get, now }) {
  return validate({ env, event, get, now, verb: 'merge' });
}
async function validateMainRules(get) {
  return checkRules(path => get(C.ROOT + path));
}
module.exports = { validateMerge, validateMainRules, checkBotPR, checkBotAuthor, checkCommitAttribution, checkSafeFiles, parseCandidateBody, creationReceiptBody, checkCreationReceipt, readCreationReceipt, verifyCandidateTreeProof, checkRules,
  checkAuthenticChecks, readIndependentReview, recheckIndependentReview, freshMergeReview, verifySynthetic, constants: { BOT, ACTIONS_ID, RULESET_ID, RULESET_UPDATED, REQUIRED, PULL_PARAMETERS } };
