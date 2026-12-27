'use strict';
const { createHash } = require('node:crypto');
const { TextDecoder } = require('node:util');
const REPO = 'jlee-ax/jupyter-live-mcp';
const ROOT = '/repos/' + REPO;
const OWNER = 298689536, REPO_ID = 1412646681, ISSUE_ID = 7238728226, ISSUE = 6;
const TTL = 15 * 60 * 1000;
const { readCandidateProof, permitted, isReadmePath,
  constants: { README_PATHS, MAX_README, MAX_BLOB } } = require('./grace-approval-gate.cjs');
const digest = (algorithm, bytes) => createHash(algorithm).update(bytes).digest('hex');
const check = (condition, code) => { if (!condition) throw new Error(code); };
function parse(body) {
  const m = typeof body === 'string' && body.length <= 1000 && body.match(/^\/grace-maintainer create repo=jlee-ax\/jupyter-live-mcp base=([a-f0-9]{40}) tree=([a-f0-9]{40}) manifest=([a-f0-9]{64}) nonce=([a-f0-9]{32}) title=([A-Za-z0-9_-]{1,534})$/);
  check(m && m[0] === body, 'COMMAND_INVALID');
  const [, base, tree, manifest, nonce, encoded] = m;
  const bytes = Buffer.from(encoded, 'base64url');
  check(bytes.toString('base64url') === encoded, 'TITLE_NONCANONICAL');
  let title;
  try { title = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
  catch { throw new Error('TITLE_INVALID'); }
  check([...title].length > 0 && [...title].length <= 100 && title === title.trim()
    && !/[^\p{L}\p{M}\p{N}\p{P}\p{S} ]/u.test(title)
    && !/[@#<>]|:\/\//.test(title), 'TITLE_INVALID');
  return { base, tree, manifest, nonce, title, branch: 'grace/candidate-' + nonce };
}
const owner = user => user?.id === OWNER && user.login === 'jlee-ax';
function issueOK(issue) {
  check(issue?.id === ISSUE_ID && issue.number === ISSUE && issue.state === 'open'
    && !Object.hasOwn(issue, 'pull_request'), 'CONTROL_ISSUE_INVALID');
}
function commentOK(comment, original, now) {
  check(Number.isSafeInteger(comment?.id) && comment.id > 0 && comment.id === original.id
    && owner(comment.user) && comment.author_association === 'OWNER'
    && comment.issue_url === 'https://api.github.com' + ROOT + '/issues/' + ISSUE
    && comment.body === original.body && comment.created_at === original.created_at
    && comment.updated_at === original.updated_at && comment.created_at === comment.updated_at,
  'COMMENT_INVALID_OR_CHANGED');
  const created = Date.parse(comment.created_at);
  check(Number.isFinite(now) && Number.isFinite(created) && created <= now && now - created <= TTL, 'COMMENT_EXPIRED_OR_INVALID_TIME');
}
function eventOK(env, event, now) {
  check(env.GITHUB_EVENT_NAME === 'issue_comment' && event?.action === 'created'
    && env.GITHUB_RUN_ATTEMPT === '1' && env.GITHUB_REF === 'refs/heads/main'
    && env.GITHUB_REPOSITORY === REPO && env.GITHUB_REPOSITORY_ID === String(REPO_ID)
    && event.repository?.id === REPO_ID && event.repository.full_name === REPO
    && owner(event.repository.owner) && event.repository.default_branch === 'main'
    && env.GITHUB_ACTOR_ID === String(OWNER) && env.GITHUB_ACTOR === 'jlee-ax'
    && owner(event.sender), 'EVENT_INVALID');
  issueOK(event.issue);
  const command = parse(event.comment?.body);
  check(env.GITHUB_SHA === command.base, 'BASE_MISMATCH');
  commentOK(event.comment, event.comment, now);
  return command;
}
// Only existing root READMEs are added to routine scope. The manifest and
// blob SHA still bind the original bytes; normalized LF is for diagram parity.
function readmeText(bytes) {
  check(Buffer.isBuffer(bytes) && bytes.length > 0 && bytes.length <= MAX_README, 'README_SIZE_INVALID');
  let text;
  try { text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
  catch { throw new Error('README_TEXT_INVALID'); }
  check(!/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u0080-\u009f\ufeff]|\r(?!\n)/.test(text), 'README_TEXT_INVALID');
  return text.replace(/\r\n/g, '\n');
}
function architectureBlock(text) {
  // Recognize a visible top-level Mermaid fence, not text inside an example
  // code fence or HTML comment. Other fenced languages are never inspected.
  let fence=null, comment=false;
  const blocks=[];
  for (const line of text.split('\n')) {
    if (fence) {
      const close=line.match(/^ {0,3}(`{3,}|~{3,})[ \t]*$/);
      if (close && close[1][0]===fence.marker[0] && close[1].length>=fence.marker.length) {
        if (fence.diagram) blocks.push(fence.lines.join('\n'));
        fence=null;
      } else if (fence.diagram) fence.lines.push(line);
      continue;
    }
    if (comment || line.includes('<!--')) {
      const start=line.lastIndexOf('<!--'), end=line.lastIndexOf('-->');
      if (start!==-1 || end!==-1) comment=start>end;
      continue;
    }
    const open=line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
    if (open) fence={marker:open[1],diagram:/^```mermaid[ \t]*$/.test(line),lines:[]};
  }
  check(!fence && !comment && blocks.length===1 && blocks[0].length<=16384, 'README_DIAGRAM_BLOCK_INVALID');
  const block=blocks[0];
  // A bounded conservative flowchart subset, not a Mermaid renderer. Full
  // visual rendering against the exact candidate is a separate local gate.
  const lines = block.split('\n').map(line => line.trim()).filter(Boolean);
  check(lines.length <= 240 && /^flowchart (TB|TD|BT|LR|RL)$/.test(lines.shift() || ''), 'README_DIAGRAM_SYNTAX_INVALID');
  const ids = new Set(), nodes = new Set(), groups = [], edges = [];
  const labelOK = label => label.length > 0 && label.length <= 300 &&
    !/[<>\&\\`]/.test(label.replaceAll('<br/>', ''));
  const define = (id, label, node) => {
    check(!ids.has(id) && labelOK(label), 'README_DIAGRAM_SYNTAX_INVALID');
    ids.add(id); if (node) nodes.add(id);
  };
  for (const line of lines) {
    if (line === 'end') { check(groups.length > 0, 'README_DIAGRAM_SYNTAX_INVALID'); groups.pop(); continue; }
    if (/^direction (TB|TD|BT|LR|RL)$/.test(line)) { check(groups.length > 0, 'README_DIAGRAM_SYNTAX_INVALID'); continue; }
    let match = line.match(/^subgraph ([A-Za-z][A-Za-z0-9_]{0,63})\["([^"\n]+)"\]$/);
    if (match) { define(match[1], match[2], false); groups.push(match[1]); continue; }
    match = line.match(/^([A-Za-z][A-Za-z0-9_]{0,63})\["([^"\n]+)"\]$/);
    if (match) { define(match[1], match[2], true); continue; }
    match = line.match(/^([A-Za-z][A-Za-z0-9_]{0,63}) (?:-->|<-->|-\.->|---)\|"([^"\n]+)"\| ([A-Za-z][A-Za-z0-9_]{0,63})$/);
    check(match && labelOK(match[2]), 'README_DIAGRAM_SYNTAX_INVALID');
    edges.push([match[1], match[3]]);
  }
  check(groups.length === 0 && nodes.size >= 2 && edges.length > 0 &&
    edges.every(([from,to]) => ids.has(from) && ids.has(to)), 'README_DIAGRAM_SYNTAX_INVALID');
  return block;
}
function checkReadmePair(english, korean) {
  check(architectureBlock(readmeText(english)) === architectureBlock(readmeText(korean)), 'README_DIAGRAM_PARITY_MISMATCH');
}
function blobOK(blob, entry) {
  check(blob?.sha === entry.sha && blob.size === entry.size && blob.encoding === 'base64'
    && typeof blob.content === 'string' && blob.content.length <= MAX_BLOB * 2
    && /^[A-Za-z0-9+/=\r\n]*$/.test(blob.content), 'BLOB_INVALID');
  const content = blob.content.replace(/[\r\n]/g, '');
  const bytes = Buffer.from(content, 'base64');
  check(bytes.length === entry.size && bytes.toString('base64') === content
    && digest('sha1', Buffer.concat([Buffer.from('blob ' + bytes.length + '\0'), bytes])) === entry.sha, 'BLOB_CONTENT_MISMATCH');
  return content;
}
async function verifyCandidateContext({ env, event, get, now = Date.now }) {
  const cmd = eventOK(env, event, now());
  const read = path => get(ROOT + path);
  await read('/issues/' + ISSUE).then(issueOK);
  const branch = await read('/branches/main');
  check(branch?.name === 'main' && branch.commit?.sha === cmd.base, 'MAIN_CHANGED');
  commentOK(await read('/issues/comments/' + event.comment.id), event.comment, now());
  return cmd;
}
async function readCandidateTree({ get, base, tree, manifest }) {
  const { changes, oldFiles, newFiles } = await readCandidateProof({ get, base, tree, manifest });
  const read = path => get(ROOT + path);
  const additions = [], docs = new Map();
  for (const [path, , newSha] of changes) {
    const contents = blobOK(await read('/git/blobs/' + newSha), newFiles.get(path));
    additions.push({ path, contents });
    if (isReadmePath(path)) docs.set(path, Buffer.from(contents, 'base64'));
  }
  if (docs.size) {
    // Read both immutable candidate README blobs, including the unchanged
    // counterpart. Never rely on a mutable PR page or an untrusted test.
    for (const path of README_PATHS) {
      const entry = newFiles.get(path);
      check(entry && oldFiles.has(path) && entry.size > 0 && entry.size <= MAX_README, 'README_CHANGE_NOT_ALLOWED');
      if (!docs.has(path)) {
        const content = blobOK(await read('/git/blobs/' + entry.sha), entry);
        docs.set(path, Buffer.from(content, 'base64'));
      }
    }
    checkReadmePair(docs.get(README_PATHS[0]), docs.get(README_PATHS[1]));
  }
  return { changes, additions };
}
async function validateCandidateTree(args) {
  return (await readCandidateTree(args)).changes;
}
async function loadCandidateAdditions(args) {
  return (await readCandidateTree(args)).additions;
}
async function validateCandidate({ env, event, get, now = Date.now }) {
  const context = { env, event, get, now };
  const cmd = await verifyCandidateContext(context);
  const read = path => get(ROOT + path);
  const readReplay = async () => {
    const refs = await read('/git/matching-refs/heads/' + cmd.branch);
    check(Array.isArray(refs) && refs.length === 0, 'BRANCH_ALREADY_EXISTS_OR_COLLIDES');
    const pulls = await read('/pulls?state=all&head=' + encodeURIComponent('jlee-ax:' + cmd.branch) + '&per_page=100');
    check(Array.isArray(pulls) && pulls.length === 0, 'BRANCH_PR_HISTORY_EXISTS');
  };
  await readReplay();
  const changes = await validateCandidateTree({ get, base: cmd.base, tree: cmd.tree, manifest: cmd.manifest });
  await readReplay();
  await verifyCandidateContext(context);
  return { ...cmd, changes };
}
module.exports = { validateCandidate, verifyCandidateContext, validateCandidateTree, loadCandidateAdditions, permitted, isReadmePath, readmeText, architectureBlock, checkReadmePair };
