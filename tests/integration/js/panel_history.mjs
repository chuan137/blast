// What content opens in the right panel is a history step of its own: Back and Forward move the panel alone.
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const S = process.env.STATIC;
const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;
const json = body => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); };

const DIFF = { task: 't_plan', source: 'run', added: 4, deleted: 1, shared: false, items: [{ item: 'audit', title: 'Audit', files: 2, added: 4, deleted: 1 }],
  files: [{ path: 'calc.py', status: 'modified', binary: false, added: 3, deleted: 1, hunks: [{ header: '@@ -1 +1,3 @@', lines: [
    { type: 'del', text: 'a', old: 1, new: null }, { type: 'add', text: 'b', old: null, new: 1 }, { type: 'add', text: 'c', old: null, new: 2 }, { type: 'add', text: 'd', old: null, new: 3 }] }] },
  { path: 'docs/n.md', status: 'added', binary: false, added: 1, deleted: 0, hunks: [{ header: '@@ -0,0 +1 @@', lines: [{ type: 'add', text: 'n', old: null, new: 1 }] }] }] };
async function open(hash, width) {
  const dom = new JSDOM(body, { url: 'http://localhost/?project=demo' + hash, runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      globalThis.window = w; globalThis.document = w.document;
      for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
      w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.EventSource = class { close() {} };
      if (width) Object.defineProperty(w, 'innerWidth', { configurable: true, get: () => width });
      w.fetch = url => /api\/projects/.test(url) ? json({ projects: [{ id: 'demo', name: 'demo' }] })
        : /api\/state/.test(url) ? json(state)
        : /api\/diff/.test(url) ? json(DIFF) : Promise.reject(new Error('unexpected fetch ' + url));
    } });
  const w = dom.window;
  w.blastUI = blastUI; Object.assign(w, blastUI.lib);
  await settle(); await settle();
  return w;
}

// ---- a board where every way into the panel is on screen -------------------------------------------------
const FILES = ['refs/brief.md', 'refs/prompt.md', 'refs/t1.15-handoff.md', 'refs/t1.34-review.md', 'refs/turn.diff', 'refs/zz.md'];
state.files = Object.fromEntries(FILES.map(k => [k, { path: k, filename: k.slice(5), lines: 1, lang: 'markdown', content: '# ' + k }]));
const plan = state.tasks.find(t => t.id === 't_plan');
plan.worktree = '/tmp/wt';
plan.drained_waiting = true;
plan.timeline_status = { state: 'decision', action: 'changes' };
plan.buddy_hint = { kind: 'merge', source: 'harness', text: 'Merge the diff?', created_at: 1 };
plan.files = ['refs/zz.md'];   // the task's own file: what the Files tab holds before anything is clicked
plan.refs = [{ type: 'file', value: 'refs/brief.md' }];
for (const e of [...plan.turns.flatMap(t => t.entries), ...(plan.events || [])]) {
  if (e.action === 'AGENT_STARTED' && e.item === 'audit') e.prompt_ref = 'refs/prompt.md';
  if (e.action === 'AGENT_FINISHED' && e.started === 't1#13') e.data = { ...e.data, git: { turn_diff_ref: 'refs/turn.diff', turn_files: 1,
    files: [{ path: 'calc.py', added: 3, deleted: 1 }], added: 3, deleted: 1, diff_ref: 'refs/t1/audit.diff' } };
  if (e.id === 't1.15') e.refs = [...e.refs, { type: 'record', value: 't1.14' }, { type: 'task', value: 't2' }];
}

// a second run of audit: its first turn's card then offers that turn's own diff
const run1 = plan.events.find(e => e.id === 't1#13');
const last = Math.max(...[...plan.events, ...plan.turns.flatMap(t => t.entries)].map(e => e.seq || 0));
plan.events.push({ ...run1, id: 't1#90', seq: last + 1, timestamp: run1.timestamp + 100 },
  { ...plan.events.find(e => e.id === 't1#16'), id: 't1#91', seq: last + 2, started: 't1#90', timestamp: run1.timestamp + 110, data: {} });

const wait = async () => { await new Promise(r => setTimeout(r, 30)); await settle(); };
const click = async (w, el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(); };
const go = async (w, n) => { w.history.go(n); await new Promise(r => setTimeout(r, 60)); await settle(); };
const ev = (w, x) => w.eval(x);
const panel = w => JSON.parse(ev(w, `JSON.stringify({ open: rightInspectorOpen, tab: rightTab, file: currentFileKey, peek: rightPeek })`));
const main = w => ({ ...JSON.parse(ev(w, `JSON.stringify({ task: currentTaskId, item: currentItemKey, view: currentViewMode })`)),
  scroll: w.document.getElementById('center-scroll').scrollTop });
async function at(hash) {
  const w = await open(hash, 1600);
  w.localStorage.clear();
  await wait();
  // count the main column's route applications: a panel step must not make one
  w.eval('var routed = 0; const applied = applyItemRoute; applyItemRoute = function() { routed++; return applied(); }');
  w.document.getElementById('center-scroll').scrollTop = 120;
  return w;
}
const seen = [];
// open `find` from `hash`: the panel changes, the main column does not; Back restores the panel, Forward redoes it
async function step(name, hash, find, { before = () => {} } = {}) {
  const w = await at(hash);
  await before(w);
  const p0 = panel(w), m0 = main(w), url0 = w.location.hash, depth = ev(w, 'routeDepth');
  const el = find(w.document);
  assert.ok(el, name + ': the control is on the page');
  await click(w, el);
  const p1 = panel(w);
  assert.notDeepEqual(p1, p0, name + ': the panel shows something else');
  assert.deepEqual(main(w), m0, name + ': opening leaves the main column');
  assert.equal(ev(w, 'routeDepth'), depth + 1, name + ': one history entry');
  await go(w, -1);
  assert.deepEqual(panel(w), p0, name + ': Back restores the panel');
  assert.deepEqual(main(w), m0, name + ': Back leaves the main column');
  assert.equal(w.location.hash, url0, name + ': and the URL');
  await go(w, 1);
  assert.deepEqual(panel(w), p1, name + ': Forward opens it again');
  assert.deepEqual(main(w), m0, name + ': Forward leaves the main column');
  assert.equal(ev(w, 'routed'), 0, name + ': the route was never applied to the main column');
  seen.push(name);
  return w;
}
const q = sel => d => d.querySelector(sel);
const fileRef = path => `button.file-link[data-path="${path}"]`;

// the main column: the task's goal, the timeline's cards, an item's thread
await step('goal file ref', '#t_plan', q('#task-brief-refs ' + fileRef('refs/brief.md')));
await step('timeline file ref', '#t_plan', q('#view-thread ' + fileRef('refs/t1.34-review.md')));
await step('timeline ± files', '#t_plan', q('#view-thread .msg-diff'));
await step('timeline prompt tool', '#t_plan', q('#view-thread [data-act="prompt"]'));
await step('thread file ref', '#t_plan/audit', q('#view-item ' + fileRef('refs/t1.15-handoff.md')));
await step('thread ± turn files', '#t_plan/audit', d => [...d.querySelectorAll('#view-item .msg-diff')].find(b => /turn/.test(b.textContent)));
await step('thread ± files changed', '#t_plan/audit', d => [...d.querySelectorAll('#view-item .msg-diff')].find(b => !/turn/.test(b.textContent)));
await step('thread record ref', '#t_plan/audit', q('#view-item a.ref-chip[data-ref="t1.14"]'));
await step('thread task ref', '#t_plan/audit', q('#view-item a.ref-chip[data-ref="t2"]'));
// the right panel's Timeline tab
await step('panel file row', '#t_plan/audit', d => [...d.querySelectorAll('#right-timeline button.rt-art:not(.is-diff)')].find(b => /refs\//.test(b.title)));
await step('panel diff row', '#t_plan/audit', q('#right-timeline .rt-art.is-diff'));
await step('panel record ref', '#t_plan/audit', q('#right-timeline a.ref-chip[data-ref="t1.14"]'));
await step('panel task ref', '#t_plan/audit', q('#right-timeline a.ref-chip[data-ref="t2"]'));
// outside the board column
await step('sidebar file list', '#t_plan', d => [...d.querySelectorAll('#nav-view-files .nav-item')].find(e => /brief/.test(e.textContent)));
await step('buddy review changes', '#t_plan', q('[data-act="review-changes"]'));
// a closed panel opens, and Back closes it again
await step('file ref with the panel closed', '#t_plan/audit', q('#view-item ' + fileRef('refs/t1.15-handoff.md')),
  { before: async w => { w.toggleRightInspector(); await wait(); } });

// inside a ref's view: the next ref is a further step
{
  const w = await at('#t_plan/audit');
  const p0 = panel(w);
  await click(w, w.document.querySelector('#view-item a.ref-chip[data-ref="t2"]'));
  const p1 = panel(w);
  await click(w, w.document.querySelector('#view-item ' + fileRef('refs/t1.15-handoff.md')));
  assert.equal(panel(w).peek, null); assert.equal(panel(w).tab, 'files');
  await go(w, -1); assert.deepEqual(panel(w), p1, 'back to the ref view');
  await go(w, -1); assert.deepEqual(panel(w), p0, 'back to the tabs');
}

// a file ref inside a ref's view is a step too, and Back returns to that view
await step('file ref in a ref view', '#t_plan/audit', q('#right-peek ' + fileRef('refs/t1.15-handoff.md')),
  { before: async w => { w.openRef('t1.15'); await wait(); } });

// the panel's own controls replace the entry: tabs, file tabs, the file picker, the diff's steps
{
  const w = await at('#t_plan/audit');
  await click(w, w.document.querySelector('#view-item ' + fileRef('refs/t1.15-handoff.md')));
  const depth = ev(w, 'routeDepth');
  const tab = name => [...w.document.querySelectorAll('#right-tabs [role=tab]')].find(t => t.textContent.includes(name));
  await click(w, tab('时间线')); await click(w, tab('改动')); await click(w, tab('文件'));
  await click(w, w.document.querySelector('#file-tabs [role=tab]'));
  w.pickWorkspaceFile('refs/brief.md'); await wait();
  assert.equal(ev(w, 'routeDepth'), depth, 'no entry for the panel\'s own controls');
  await go(w, -1);
  assert.equal(panel(w).tab, 'timeline', 'Back undoes the content open, whatever the tabs did since');
  assert.equal(ev(w, 'currentItemKey'), 'audit');
}

// a file, then another page: Back walks the page back first, then the panel
{
  const w = await at('#t_plan/audit');
  await click(w, w.document.querySelector('#view-item ' + fileRef('refs/t1.15-handoff.md')));
  w.openItem('fix'); await wait();
  await go(w, -1);
  assert.equal(ev(w, 'currentItemKey'), 'audit'); assert.equal(panel(w).tab, 'files'); assert.equal(panel(w).file, 'refs/t1.15-handoff.md');
  await go(w, -1);
  assert.equal(ev(w, 'currentItemKey'), 'audit'); assert.equal(panel(w).tab, 'timeline');
}

// an inbox row is one entry: the task it opens, diff included
{
  const w = await at('');
  const depth = ev(w, 'routeDepth');
  w.openInboxRow({ taskId: 't_plan', target: { tab: 'changes' } }); await wait();
  assert.equal(panel(w).tab, 'changes');
  assert.equal(ev(w, 'routeDepth'), depth + 1);
  await go(w, -1);
  assert.equal(ev(w, 'currentViewMode'), 'INBOX', 'one Back returns to the inbox');
}
console.log('PANEL OK', seen.length); process.exit(0);
