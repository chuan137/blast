import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node','Element','HTMLElement','Text','MouseEvent','Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');   // sets window.blastUI (window here is the jsdom one)
const ui = globalThis.window.blastUI;
assert.ok(ui && ui.renderTasksList, 'blastUI.renderTasksList is registered');

const c = document.getElementById('c');
const calls = [];
const base = (rows, extra = {}) => ({ rows, empty: '', toggle: null, onSelect: id => calls.push(['select', id]),
  onToggleAll: v => calls.push(['all', v]), shortAge: ts => ts + 's', ...extra });
const row = (id, o = {}) => ({ id, number: 0, title: 'Title ' + id, tip: 'tip ' + id, dot: 'dot-x', active: false,
  alert: false, waits: 0, waitsTitle: '', runningTitle: '', mode: '', items: 0, last: 0, ...o });
const tick = () => new Promise(r => setTimeout(r, 0));

// 1. renders two-line rows with all the badges
ui.renderTasksList(c, base([row('a', {number: 3, active: true, alert: true, waits: 2, waitsTitle: 'Waits for you: x, y',
  runningTitle: 'planner working', mode: 'auto', items: 4, last: 42}), row('b', {number: 5, mode: 'resolved', items: 1, last: 7})]));
await tick();
const items = c.querySelectorAll('.task-row');
assert.equal(items.length, 2);
assert.ok(items[0].classList.contains('is-active') && !items[1].classList.contains('is-active'));
assert.equal(items[0].getAttribute('title'), 'tip a');
assert.equal(items[0].querySelector('.task-row-title').textContent, 'Title a');
assert.equal(items[0].querySelector('.task-row-waits').textContent, '2');
assert.equal(items[0].querySelector('.task-row-waits').getAttribute('title'), 'Waits for you: x, y');
assert.ok(items[0].querySelector('.task-row-dot').classList.contains('is-running'));
assert.equal(items[0].querySelector('.task-row-meta').textContent.trim(), 't3 · auto · 4 items · planner working');
assert.equal(items[1].querySelector('.task-row-meta').textContent.trim(), 't5 · resolved · 1 item · 7s');
assert.equal(items[1].querySelectorAll('.task-row-waits, .task-row-alert, .is-running, .task-row-links').length, 0);

// 2. click calls back with the id
items[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['select', 'b']);

// 3. a refresh reuses the DOM nodes (this is what keeps scroll/selection/hover alive)
ui.renderTasksList(c, base([row('a', {title: 'Renamed a', number: 3, last: 50}), row('b', {active: true})]));
await tick();
const after = c.querySelectorAll('.task-row');
assert.equal(after[0], items[0], 'row a keeps its DOM node');
assert.equal(after[1], items[1], 'row b keeps its DOM node');
assert.equal(after[0].querySelector('.task-row-title').textContent, 'Renamed a');
assert.ok(after[1].classList.contains('is-active') && !after[0].classList.contains('is-active'));

// 4. reordering moves nodes instead of recreating them (keys work)
ui.renderTasksList(c, base([row('b', {active: true}), row('a', {title: 'Renamed a'})]));
await tick();
const re = c.querySelectorAll('.task-row');
assert.equal(re[0], items[1]); assert.equal(re[1], items[0]);

// 5. show-all toggle
ui.renderTasksList(c, base([row('a')], { toggle: { label: 'Show all 12', showAll: true } }));
await tick();
const btn = c.querySelector('button');
assert.equal(btn.textContent.trim(), 'Show all 12');
btn.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['all', true]);

// 6. empty state replaces the list; markup-looking titles are text, not HTML
ui.renderTasksList(c, base([], { empty: 'No matches' }));
await tick();
assert.equal(c.textContent.trim(), 'No matches');
ui.renderTasksList(c, base([row('x', { title: '<img src=x onerror=alert(1)>', tip: '"><b>' })]));
await tick();
assert.equal(c.querySelector('img'), null);
assert.equal(c.querySelector('.task-row-title').textContent, '<img src=x onerror=alert(1)>');

// 6b. task link chips: held-back blockers get .is-held and the explanatory title
ui.renderTasksList(c, base([row('a', {links: [{type: 'blocks', label: 'blocked by', task: 't1', held: true},
  {type: 'part-of', label: 'part-of', task: 't0', held: false}]})]));
await tick();
const chips = c.querySelectorAll('.task-row-links .link-chip');
assert.equal(chips.length, 2);
assert.ok(chips[0].classList.contains('link-blocks') && chips[0].classList.contains('is-held'));
assert.equal(chips[0].textContent.trim(), 'blocked by t1');
assert.equal(chips[0].getAttribute('title'), 'Held back until t1 is resolved');
assert.ok(chips[1].classList.contains('link-part-of') && !chips[1].classList.contains('is-held'));
assert.equal(chips[1].getAttribute('title'), 'part-of t0');
// --- files list
const fc = document.createElement('div');
const opened = [];
const frows = [{ key: 'refs/a.md', name: 'a.md', lines: 12, active: true }, { key: "refs/it's.md", name: "it's.md", lines: '', active: false }];
ui.renderFilesList(fc, { rows: frows, empty: '', onOpen: k => opened.push(k) });
await tick();
const fi = fc.querySelectorAll('.nav-item');
assert.equal(fi.length, 2);
assert.ok(fi[0].classList.contains('is-active') && !fi[1].classList.contains('is-active'));
assert.equal(fi[0].getAttribute('title'), 'refs/a.md');
assert.equal(fi[0].querySelector('.label').textContent, 'a.md');
assert.equal(fi[0].querySelector('.aside').textContent, '12');
assert.equal(fi[1].querySelector('.aside').textContent, '');
assert.ok(fi[0].querySelector('svg path').getAttribute('d').startsWith('M13.5'));
fi[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(opened, ["refs/it's.md"], 'a quote in a file name no longer breaks the click');
ui.renderFilesList(fc, { rows: frows.slice().reverse(), empty: '', onOpen() {} });
await tick();
assert.equal(fc.querySelectorAll('.nav-item')[0], fi[1], 'keyed reorder reuses nodes');
ui.renderFilesList(fc, { rows: [], empty: 'No files', onOpen() {} });
await tick();
assert.equal(fc.textContent.trim(), 'No files');
// --- timeline
const tc = document.createElement('div');
const jumped = [];
const groups = [{ title: 'Plan', count: 2, rows: [
  { id: 'e1', kind: 'report', headHtml: 'Did <b>it</b>', author: 'explorer' },
  { id: 'e2', kind: 'decider · stop', headHtml: '', author: '' }] }];
ui.renderTimeline(tc, { groups, onJump: id => jumped.push(id) });
await tick();
assert.equal(tc.querySelector('.tl-head b').textContent, 'Plan');
assert.equal(tc.querySelector('.tl-head span').textContent, '2 entries');
const trows = tc.querySelectorAll('.nav-item');
assert.equal(trows.length, 2);
assert.equal(trows[0].querySelector('.label').innerHTML, 'Did <b>it</b>', 'head is inline HTML');
assert.equal(trows[0].querySelector('.tl-kind').textContent, 'report');
assert.equal(trows[0].querySelector('.aside').textContent, 'explorer');
trows[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(jumped, ['e2']);
ui.renderTimeline(tc, { groups: [{ ...groups[0], count: 1, rows: [{ ...groups[0].rows[0], author: 'x' }] }], onJump() {} });
await tick();
assert.equal(tc.querySelectorAll('.nav-item')[0], trows[0], 'timeline row keeps its node');
assert.equal(tc.querySelector('.tl-head span').textContent, '1 entry');
ui.renderTimeline(tc, { groups: [], onJump() {} });
await tick();
assert.equal(tc.innerHTML, '');

// --- audit (the task-settings panel: Audit({ task, onConfig }) -> TaskSettings)
const ac = document.createElement('div');
ui.renderAudit(ac, { task: null, onConfig() {} });
await tick();
assert.match(ac.textContent, /No task selected\./);
assert.equal(ac.querySelector('.ts-row'), null);
ui.renderAudit(ac, { task: { id: 't_1', tags: [], runs: [], items: [] }, onConfig() {} });
await tick();
assert.ok(ac.querySelector('.ts-row'), 'a selected task draws its settings rows');

const defaultOption = (role) => [...ac.querySelectorAll('.ts-models label')].find(l => l.querySelector('span').textContent === role).querySelector('option[value=""]').textContent;
ui.renderAudit(ac, { task: { id: 't_1', tags: [], runs: [], items: [], model_roles: { planner: ['sonnet', 'opus'], reviewer: ['sonnet', 'opus'] },
  model_defaults: { planner: 'opus' }, models: { reviewer: 'sonnet' } }, onConfig() {} });
await tick();
assert.equal(defaultOption('planner'), 'default (opus)');
assert.equal(defaultOption('reviewer'), 'default', 'no known default: plain default');
assert.equal(ac.querySelectorAll('.ts-models select')[1].value, 'sonnet', 'an override still shows its own model');

assert.ok(![...ac.querySelectorAll('.ts-label')].some(l => l.textContent === 'Run'), 'the Run row moved to the thread bottom');

// --- Director bar at the thread's end
{
  const box = document.createElement('div');
  const calls = [];
  const draw = async (model) => { ui.renderStream(box, { blocks: [{ key: 'pb', kind: 'planner', model }], taskId: 'tx', emptyHtml: '', ctx: { configTask: (c) => { calls.push(c); return Promise.resolve(); } } }); await tick(); };
  await draw({ run: 'idle', director: null, hasDirector: false });
  assert.match(box.textContent, /No planner/);
  box.querySelector('select').value = 'chair'; box.querySelector('select').dispatchEvent(new window.Event('change', { bubbles: true })); await tick();
  box.querySelector('[data-act="auto-start"]').click();
  assert.deepEqual(calls.pop(), { state: 'start', director: 'chair' });
  assert.equal(box.querySelector('[data-act="pause"]'), null);
  await draw({ run: 'running', director: null, hasDirector: false });
  assert.ok(box.querySelector('[data-act="auto-start"]') && box.querySelector('[data-act="pause"]'));
  await draw({ run: 'running', director: 'chair', hasDirector: true });
  assert.match(box.textContent, /Auto · chair active/);
  box.querySelector('[data-act="pause"]').click();
  assert.deepEqual(calls.pop(), { state: 'pause' });
  await draw({ run: 'paused', director: 'chair', hasDirector: true });
  assert.match(box.textContent, /Paused/);
  box.querySelector('[data-act="resume"]').click();
  assert.deepEqual(calls.pop(), { state: 'resume' });
}

// --- clear
ui.clear(ac);
assert.equal(ac.innerHTML, '');
ui.renderAudit(ac, { task: { id: 't_1', tags: [], runs: [], items: [] }, onConfig() {} });
await tick();
assert.ok(ac.querySelector('.ts-row'), 'renders again after clear');

// ---- thread blocks drawn from models ----
const ctx = { copyText: t => calls.push(['copy', t]), openFile: k => calls.push(['open', k]),
  fetchDiff: r => calls.push(['diff', r]), submitItemAction: (t, k, a) => calls.push(['act', t, k, a]) };
const stream = blocks => ui.renderStream(c, { blocks, taskId: 'T', emptyHtml: '<i>none</i>', ctx });
const story = (extra = {}) => ({ st: 'done', hue: 'red', eid: 'item:fix', tip: 'Done', anchors: ['t1.4'], mark: '●', stateTip: 'Done',
  title: 'Fix', role: 'implementer', model: '', tag: '', bad: '', meta: '', bodyHtml: '<p>done</p>', spec: null, changes: null,
  actions: null, files: [], ...extra });
const git = { key: 'changes:T:fix', diffRef: 'refs/T/fix.diff', fileCount: '2 files', added: 5, deleted: 1, commitCount: '1 commit',
  files: [{ path: 'calc.py', added: 3, deleted: 1 }, { path: 't<x>.py', added: 2, deleted: 0 }] };
const DIFF = 'diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-a - b\n+a + <b>\n ctx\n';

stream([{ key: 's', kind: 'story', model: story({ changes: git }) }]); await tick();
let det = c.querySelector('details.sb-changes');
assert.match(det.querySelector('summary').textContent, /^2 files · \+5 −1 · 1 commit$/);
assert.equal(det.open, false); assert.equal(c.querySelector('.ch-diff'), null);
det.open = true; det.dispatchEvent(new dom.window.Event('toggle')); await tick();
assert.equal(ui.store.expand.peek('changes:T:fix'), true);
assert.ok(c.querySelector('details.sb-changes').textContent.includes('Loading diff'));
for (let i = 0; i < 50 && !calls.some(x => x[0] === 'diff'); i++) await new Promise(r => setTimeout(r, 10));  // effects run after paint
assert.deepEqual(calls.filter(x => x[0] === 'diff'), [['diff', 'refs/T/fix.diff']], 'the diff is asked for once opened');
assert.ok([...c.querySelectorAll('.ch-file span:first-child')].some(e => e.textContent === 't<x>.py'), 'paths are text, not markup');
ui.store.diffs.set('refs/T/fix.diff', { content: DIFF }); await tick();
assert.equal(c.querySelector('.d-add').textContent, '+a + <b>'); assert.equal(c.querySelector('.d-del').textContent, '-a - b');
assert.equal(c.querySelector('.d-hunk').textContent, '@@ -1 +1 @@'); assert.ok(c.querySelector('.d-file'));
ui.store.diffs.set('refs/T/fix.diff', { error: 'HTTP 404' }); await tick();
assert.ok(c.querySelector('.sb-changes').textContent.includes('HTTP 404'));

// an item that needs a person: Answer / Reject… / Drop… open its thread with the composer focused (words are
// written there); Approve and Retry act here
const openedItems = [];
ctx.openItem = (k, o) => openedItems.push([k, o]);
const acts = { taskId: 'T', key: 'ok', id: 'T:ok', input: false, hint: 'Your answer…', waitsFor: 'answer',
  buttons: [{ act: 'reply', label: 'Send answer' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: acts }) }]); await tick();
assert.equal(c.querySelector('textarea'), null, 'no answer box on the timeline');
let bts = [...c.querySelectorAll('.sb-actions .sb-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.textContent.trim(), b.className.includes('is-primary')]),
  [['reply', 'Reply', true], ['reject', 'Reject…', false]]);
bts[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: true }], ['ok', { focus: true }]]);
const appr = { ...acts, input: true, waitsFor: 'approval', buttons: [{ act: 'approve', label: 'Approve' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: appr }) }]); await tick();
bts = [...c.querySelectorAll('.sb-actions .sb-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.className.includes('is-primary')]), [['approve', true], ['reject', false]]);
bts[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['act', 'T', 'ok', 'approve'], 'Approve needs no words: it acts here');
// a thread root (waits for a person): Reply and Resolve open its thread; the note is written there. A legacy question keeps Answer.
const root = { ...acts, human: false, waitsFor: 'approval', buttons: [{ act: 'reply', label: 'Reply' },
  { act: 'resolve', label: 'Resolve · approve', title: 'Approve the item' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: root }) }]); await tick();
bts = [...c.querySelectorAll('.sb-actions .sb-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.textContent.trim()]), [['reply', 'Reply'], ['resolve', 'Resolve · approve'], ['reject', 'Reject…']]);
const nCalls = calls.length;
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: true }]], 'Resolve needs a note: it opens the thread');
assert.equal(calls.length, nCalls, 'and acts on nothing');
const legacy = { ...root, human: true, waitsFor: 'answer', buttons: [{ act: 'reply', label: 'Reply' }, { act: 'resolve', label: 'Resolve' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: legacy }) }]); await tick();
bts = [...c.querySelectorAll('.sb-actions .sb-btn')];
assert.equal(bts[0].textContent.trim(), 'Answer');
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['act', 'T', 'ok', 'resolve'], 'a legacy question resolves here');
const blk = { ...acts, waitsFor: null, buttons: [{ act: 'reply', label: 'Reply' }, { act: 'drop', label: 'Drop' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'blocked', actions: blk }) }]); await tick();
assert.deepEqual([...c.querySelectorAll('.sb-actions .sb-btn')].map(b => [b.textContent.trim(), b.className.includes('is-ghost')]),
  [['Reply', false], ['Drop…', true]]);

// an item that waits for a person: before anyone wrote, its thread line is the Reply link (the cursor lands in the composer)
stream([{ key: 's', kind: 'story', model: story({ st: 'you', thread: { key: 'ok', label: '', people: [], lastTs: 0, note: '', reply: true } }) }]); await tick();
assert.equal(c.querySelector('.sb-actions'), null);
assert.equal(c.querySelector('.sb-thread-link').textContent.trim(), 'Reply');
c.querySelector('.sb-thread-link').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: true }]]);
stream([{ key: 's', kind: 'story', model: story({ st: 'you', thread: { key: 'ok', label: '1 reply', people: [], lastTs: 0, note: '', reply: true } }) }]); await tick();
assert.equal(c.querySelectorAll('.sb-thread-link').length, 1); assert.equal(c.querySelector('.sb-thread-link').textContent.trim(), '1 reply');
c.querySelector('.sb-thread-link').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: false }]]);

// a thread with a conversation: one line under the item; none without one
const th = { key: 'fix', label: '3 replies', people: [{ name: 'you', hue: 'c', person: true }, { name: 'implementer', hue: 'g', person: false }],
  lastTs: Date.now() / 1000 - 600, note: '1 reply queued · runs after this turn' };
stream([{ key: 's', kind: 'story', model: story({ thread: th }) }]); await tick();
assert.equal(c.querySelector('.sb-thread-link').textContent.trim(), '3 replies');
assert.deepEqual([...c.querySelectorAll('.sb-thread-ppl b')].map(e => [e.textContent, e.classList.contains('is-person')]), [['you', true], ['implementer', false]]);
assert.equal(c.querySelector('.sb-thread-last'), null, 'no "last reply" text on the line');
assert.equal(c.querySelector('.sb-thread-note').textContent, '1 reply queued · runs after this turn');
c.querySelector('.sb-thread-link').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.pop(), ['fix', undefined], 'the link opens the thread without grabbing the cursor');
stream([{ key: 's', kind: 'story', model: story({ thread: null }) }]); await tick();
assert.equal(c.querySelector('.sb-thread'), null);

// the hover bar: Reply in thread (composer focused); the session's command is a quiet copy icon on the first line
stream([{ key: 's', kind: 'story', model: story({ key: 'fix', acts: { reply: true, session: 'claude --resume s1' } }) }]); await tick();
assert.ok(c.querySelector('.sb').classList.contains('has-hover'));
const hb = [...c.querySelectorAll('.sb-hover button')];
assert.deepEqual(hb.map(b => b.textContent.trim()), ['Reply in thread']);
hb[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(openedItems.pop(), ['fix', { focus: true }]);
const cp = c.querySelector('.sb-head .sb-copy');
assert.equal(cp.getAttribute('aria-label'), 'Copy session'); assert.ok(cp.querySelector('svg'), 'an icon, not text');
cp.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(calls.pop(), ['copy', 'claude --resume s1']);
stream([{ key: 's', kind: 'story', model: story({ acts: null }) }]); await tick();
assert.equal(c.querySelector('.sb-hover'), null); assert.equal(c.querySelector('.sb-copy'), null); assert.ok(!c.querySelector('.sb').classList.contains('has-hover'));

// messages: an agent is a role pill and a dot; a person a face, a name, who typed it, and a card
const msgModel = (speaker) => ({ eid: 't1.5', cont: false, foldMeta: false, author: 'x', speaker, kind: { label: 'proposal' },
  model: '', time: '09:03', timeTitle: '', leadHtml: '<p>hi</p>', facts: [], files: [], counts: '' });
stream([{ key: 'm', kind: 'msg', model: msgModel({ person: false, name: 'explorer', hue: 'purple', via: '', title: 'claude-explorer' }) }]); await tick();
let msg = c.querySelector('.msg');
assert.ok(!msg.classList.contains('is-person') && msg.querySelector('.msg-dot') && !msg.querySelector('.face'));
assert.equal(msg.querySelector('.msg-who').textContent, 'explorer'); assert.equal(msg.querySelector('.msg-who').getAttribute('title'), 'claude-explorer');
stream([{ key: 'm', kind: 'msg', model: msgModel({ person: true, name: 'Chuan', initials: 'CH', via: 'claude', title: 'Chuan via claude' }) }]); await tick();
msg = c.querySelector('.msg');
assert.ok(msg.classList.contains('is-person')); assert.equal(msg.querySelector('.face').textContent, 'CH');
assert.equal(msg.querySelector('.msg-author').textContent, 'Chuan'); assert.equal(msg.querySelector('.msg-via').textContent, 'via claude');
stream([{ key: 'm', kind: 'msg', model: msgModel({ person: true, name: 'You', initials: '', via: '', title: 'human' }) }]); await tick();
assert.ok(c.querySelector('.face svg'), '"You" gets a figure'); assert.equal(c.querySelector('.msg-via'), null);

// a finished attempt folds to one line and opens on click
const prior = { key: 'prior:T:bot:1', eid: 'prior:bot:1', attempt: 1, hue: 'x', anchors: [], mark: '✕', title: 'Bot', role: 'implementer',
  model: '', tag: 'attempt 1 · blocked', head: 'Cannot reach', meta: '@1', bodyHtml: '<p>why</p>', files: [], retryHtml: '<p>again</p>' };
stream([{ key: 'p', kind: 'prior', model: prior }]); await tick();
const pb = c.querySelector('.sb-prior'); assert.ok(!pb.classList.contains('is-open'));
assert.equal(pb.querySelector('.sb-head').getAttribute('title'), 'Click to expand attempt 1');
pb.querySelector('.sb-head').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick();
assert.ok(pb.classList.contains('is-open')); assert.equal(pb.querySelector('.sb-head').getAttribute('title'), 'Click to collapse attempt 1');
assert.ok(pb.querySelector('.sb-prior-retry').textContent.includes('again'));

// a file link opens the file; one with nothing to open is plain text
stream([{ key: 's', kind: 'story', model: story({ files: [{ path: 'a.py', key: 'a.py', modified: true, interactive: true }, { path: 'b.py', key: 'b.py', modified: false, interactive: false }] }) }]); await tick();
const fl = c.querySelectorAll('.sb-files .file-link');
assert.equal(fl[0].localName, 'button'); assert.ok(fl[0].classList.contains('is-modified')); assert.equal(fl[1].localName, 'span');
fl[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(calls.pop(), ['open', 'a.py']);


// ---- header and inspector pieces ----
const box = tag => { const e = document.createElement(tag); document.body.append(e); return e; };
const tg = box('div'); const pickedTags = [];
ui.renderTags(tg, { tags: ['a', 'b<i>'], onPick: g => pickedTags.push(g) }); await tick();
assert.deepEqual([...tg.children].map(e => e.textContent), ['a', 'b<i>']);
tg.children[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(pickedTags, ['b<i>']);
ui.renderTags(tg, { tags: [], onPick() {} }); await tick(); assert.equal(tg.children.length, 0);

const cs = box('ol');  // the goal card's numbered list: one <li> per constraint, none when empty
ui.renderConstraints(cs, { list: [] }); await tick(); assert.equal(cs.children.length, 0);
ui.renderConstraints(cs, { list: ['x < y', 'z'] }); await tick();
assert.deepEqual([...cs.children].map(e => [e.localName, e.textContent]), [['li', 'x < y'], ['li', 'z']]);

const sel = box('select');
ui.renderOptions(sel, [{ value: '', label: 'Any tag' }, { value: 'a', label: 'a' }, { value: 'b', label: 'b', selected: true }]); await tick();
assert.equal(sel.options.length, 3); assert.equal(sel.value, 'b');
sel.value = 'a'; ui.renderOptions(sel, [{ value: '', label: 'Any tag' }, { value: 'a', label: 'a (open)' }, { value: 'b', label: 'b' }]); await tick();
assert.equal(sel.options[1].textContent, 'a (open)'); assert.equal(sel.value, 'a', 'a re-render keeps what was picked');

const tb = box('div'); const tabCalls = [];
const tabsOf = (active) => ({ tabs: [{ key: 'x/a.md', active: active === 'x/a.md', dir: 'x/', name: 'a.md' }, { key: 'b.md', active: active === 'b.md', dir: '', name: 'b.md' }],
  onActivate: k => tabCalls.push(['on', k]), onClose: k => tabCalls.push(['close', k]) });
ui.renderTabs(tb, tabsOf('b.md')); await tick();
const tabEls = tb.querySelectorAll('.file-tab');
assert.equal(tabEls.length, 2); assert.ok(tabEls[1].classList.contains('is-active')); assert.equal(tabEls[0].querySelector('.tab-dir').textContent, 'x/');
assert.equal(tabEls[0].getAttribute('aria-selected'), 'false');
tabEls[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(tabCalls.pop(), ['on', 'x/a.md']);
tabEls[1].querySelector('.tab-close').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(tabCalls, [['close', 'b.md']], 'closing does not also activate');
ui.renderTabs(tb, tabsOf('x/a.md')); await tick();
assert.equal(tb.querySelectorAll('.file-tab')[0], tabEls[0]); assert.ok(tabEls[0].classList.contains('is-active') && !tabEls[1].classList.contains('is-active'));
ui.renderTabs(tb, { tabs: [], onActivate() {}, onClose() {} }); await tick(); assert.equal(tb.textContent, 'No file open');

const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); document.body.append(svg);
ui.renderThemeIcon(svg, true); await tick(); assert.equal(svg.querySelectorAll('path').length, 1); assert.equal(svg.querySelector('path').namespaceURI, 'http://www.w3.org/2000/svg');
ui.renderThemeIcon(svg, false); await tick(); assert.ok(svg.querySelector('circle')); assert.equal(svg.querySelectorAll('path').length, 1);

// ---- the reply composer (app/composer.js): completion, the quote, the buttons, the draft
for (const k of ['KeyboardEvent', 'InputEvent']) globalThis[k] = dom.window[k];
const cmp = box('div'); const sent = [];
let answer = true;
const cprops = (extra = {}) => ({ draftKey: 't1:fix',
  buttons: [{ act: 'drop', label: 'Drop', kind: 'ghost' }, { act: 'session', label: 'Open session', kind: '' }, { act: 'reply', label: 'Reply', kind: 'primary' }],
  candidates: (trigger, query) => trigger === '@' ? [{ value: '@fix', label: 'fix', hint: 'Fix add()' }, { value: '@flaky', label: 'flaky', hint: '' }].filter(c => c.label.startsWith(query)) : [],
  onAction: (act, text) => { sent.push([act, text]); return Promise.resolve(answer); }, placeholder: 'Reply…', ...extra });
ui.renderComposer(cmp, cprops()); await tick();
const area = cmp.querySelector('textarea');
assert.deepEqual([...cmp.querySelectorAll('.cmp-btn')].map(b => b.dataset.act), ['drop', 'reply'], 'session is a tool, not a cmp-btn');
assert.deepEqual([...cmp.querySelectorAll('.cmp-tool')].map(b => b.dataset.act), ['session'], 'session sits above the box as a tool');
assert.ok(cmp.querySelector('[data-act=reply]').classList.contains('is-primary'));
area.value = 'ask @f'; area.setSelectionRange(6, 6); area.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
assert.deepEqual([...cmp.querySelectorAll('.cmp-opt-l')].map(e => e.textContent), ['fix', 'flaky'], 'completion lists the items');
area.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true })); await tick();
area.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); await tick();
assert.equal(ui.store.drafts.peek('t1:fix'), 'ask @flaky ', 'Enter takes the selected candidate'); assert.equal(cmp.querySelector('.cmp-pop'), null);
assert.equal(sent.length, 0, 'Enter in the list does not send');
ui.store.quotes.set('t1:fix', { source: 'refs/notes.md', lines: 'L3', text: 'one lock' }); await tick();
assert.match(cmp.querySelector('.cmp-quote').textContent, /notes\.md · L3/);
cmp.querySelector('[data-act=session]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick();
assert.deepEqual(sent.pop(), ['session', ''], 'Open session sends no text');
answer = false;
area.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); await tick(); await tick();
assert.deepEqual(sent.pop(), ['reply', '> [[refs/notes.md]] · L3\n> one lock\n\nask @flaky'], 'Enter sends the quote and the text');
assert.equal(ui.store.drafts.peek('t1:fix'), 'ask @flaky ', 'a refused reply keeps the draft');
answer = true;
cmp.querySelector('[data-act=reply]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick(); await tick();
assert.equal(ui.store.drafts.peek('t1:fix'), '', 'a taken reply clears the draft'); assert.equal(ui.store.quotes.peek('t1:fix'), null, 'and the quote');
assert.equal(cmp.querySelector('.cmp-quote'), null);
ui.renderComposer(cmp, cprops({ disabled: true, note: 'not yet' })); await tick();
assert.ok(cmp.querySelector('textarea').disabled && cmp.querySelector('[data-act=reply]').disabled); assert.equal(cmp.querySelector('.cmp-note').textContent, 'not yet');

// Changes tab: header, picker, compact file list (no hunks); picking calls back, a file click opens its diff tab
{
  const cc = document.createElement('div'); document.body.appendChild(cc);
  const picks = [], opened = [];
  const files = [
    { path: 'a.py', status: 'modified', binary: false, added: 2, deleted: 1, hunks: [{ header: '@@ -1,2 +1,3 @@', lines: [
      { type: 'ctx', text: 'x', old: 1, new: 1 }, { type: 'del', text: 'y', old: 2, new: null }, { type: 'add', text: 'z', old: null, new: 2 }] }] },
    { path: 'b.py', status: 'added', binary: false, added: 1, deleted: 0, hunks: [] }];
  const data = { source: 'worktree', added: 3, deleted: 1, commit: null, files };
  ui.renderChanges(cc, { data, items: [{ item: 'k', title: 'Do k', added: 1, deleted: 0 }], source: '', onPick: s => picks.push(s), onOpenFile: p => opened.push(p) });
  await tick();
  assert.equal(cc.querySelector('.ch-head b').textContent, '2 files changed');
  assert.equal(cc.querySelectorAll('.ch-list li').length, 2);
  assert.equal(cc.querySelectorAll('.ch-line').length, 0, 'the right tab shows no hunks');
  assert.equal(cc.querySelectorAll('.ch-hunk').length, 0);
  const sel = cc.querySelector('select');
  assert.equal(sel.options.length, 2);
  sel.value = 'k'; sel.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  assert.deepEqual(picks, ['k']);
  cc.querySelectorAll('.ch-list a')[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  assert.deepEqual(opened, ['b.py'], 'clicking a file asks for its diff tab');
  // the centre-panel tab: hunks with line numbers and add/delete colouring
  const dv = document.createElement('div'); document.body.appendChild(dv);
  ui.renderDiffFile(dv, { file: files[0] }); await tick();
  assert.equal(dv.querySelectorAll('.ch-line.is-add').length, 1);
  assert.equal(dv.querySelectorAll('.ch-line.is-del').length, 1);
  assert.equal(dv.querySelector('.ch-line.is-del .ch-n').textContent, '2');
  assert.equal(dv.querySelector('.ch-hh').textContent, '@@ -1,2 +1,3 @@');
}

// Artifacts under the timeline: a handoff opens the file, a diff opens the Changes tab on its item
{
  const rt = document.createElement('div'); document.body.appendChild(rt);
  const calls = [];
  ui.renderRightTimeline(rt, { needs: null, rows: [], title: 'Artifacts', artifacts: [
    { path: 'refs/t1-handoff.md', from: 'turn 1', diff: false, item: '' },
    { path: 'refs/t1/impl.diff', from: '+96 −31', diff: true, item: 'impl' }],
    onOpen() {}, onOpenFile: p => calls.push('file:' + p), onOpenDiff: k => calls.push('diff:' + k) });
  await tick();
  const arts = rt.querySelectorAll('.rt-art');
  assert.equal(arts.length, 2);
  assert.equal(arts[1].querySelector('.rt-art-from').textContent, '+96 −31');
  arts[0].click(); arts[1].click();
  assert.deepEqual(calls, ['file:refs/t1-handoff.md', 'diff:impl']);

  // Feature group header rows and item acceptance lines in the right timeline
  ui.renderRightTimeline(rt, { needs: null, rows: [
    { kind: 'group', key: 'group:auth', name: 'auth', count: 2 },
    { kind: 'item', key: 'a', title: 'Audit', role: 'explorer', st: 'done', meta: '1m', accept: 'Verify token expiry', preview: '', tone: '', count: 0, open: false, question: false }
  ], title: '', artifacts: [], onOpen() {}, onOpenFile() {}, onOpenDiff() {} });
  await tick();
  assert.equal(rt.querySelector('.rt-group-n').textContent, 'auth');
  assert.equal(rt.querySelector('.rt-group-c').textContent, '2');
  assert.equal(rt.querySelector('.rt-acc').textContent, 'Verify token expiry');
}
// Story block: item diff metadata that opens the Changes tab
{
  const sb = document.createElement('div'); document.body.appendChild(sb);
  const calls = [];
  ui.renderStream(sb, { taskId: 't', blocks: [{ key: 'impl', kind: 'story', model: { st: 'done', hue: 'red', key: 'impl', eid: 'item:impl', anchors: [],
    title: 'Implement', files: [], thread: null, acts: null, diff: { item: 'impl', files: '3 files', added: 96, deleted: 31 } } }],
    ctx: { openDiff: k => calls.push(k), openFile() {}, copyText() {}, openItem() {} } });
  await tick();
  const b = sb.querySelector('.sb-diff');
  assert.ok(b, 'diff metadata shown');
  assert.match(b.textContent, /3 files.*\+96.*31/);
  b.click();
  assert.deepEqual(calls, ['impl']);
}
console.log('ALL OK');
