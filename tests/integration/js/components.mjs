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
assert.equal(items[0].querySelector('.task-row-meta').textContent.trim(), 't3 · planner working');
assert.equal(items[1].querySelector('.task-row-meta').textContent.trim(), 't5 · 7s');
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
assert.equal(chips[0].textContent.trim(), '受阻于 t1');
assert.equal(chips[0].getAttribute('title'), '等待 t1 解决');
assert.ok(chips[1].classList.contains('link-part-of') && !chips[1].classList.contains('is-held'));
assert.equal(chips[1].getAttribute('title'), '属于 t0');
for (const n of [2, 3, 5]) {
  const links = Array.from({length: n}, (_, i) => ({type: 'relates', label: 'relates', task: 't' + i}));
  ui.renderTasksList(c, base([row('a', {links: [...links, {type: 'blocks', label: 'blocks', task: 't9'}]})]));
  await tick();
  assert.equal(c.querySelectorAll('.link-relates').length, n < 3 ? n : 1);
  if (n >= 3) assert.equal(c.querySelector('.link-relates').textContent, '关联 ' + n);
  assert.ok(c.querySelector('.link-blocks'));
}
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
assert.equal(tc.querySelector('.tl-head span').textContent, '2 条记录');
const trows = tc.querySelectorAll('.nav-item');
assert.equal(trows.length, 2);
assert.equal(trows[0].querySelector('.label').innerHTML, 'Did <b>it</b>', 'head is inline HTML');
assert.equal(trows[0].querySelector('.tl-kind').textContent, '报告');
assert.equal(trows[0].querySelector('.aside').textContent, 'explorer');
trows[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(jumped, ['e2']);
ui.renderTimeline(tc, { groups: [{ ...groups[0], count: 1, rows: [{ ...groups[0].rows[0], author: 'x' }] }], onJump() {} });
await tick();
assert.equal(tc.querySelectorAll('.nav-item')[0], trows[0], 'timeline row keeps its node');
assert.equal(tc.querySelector('.tl-head span').textContent, '1 条记录');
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

assert.equal(ac.querySelector(".ts-models"), null, "models are configured on the settings page");

assert.equal(ac.querySelector('.rh'), null, 'no finished run, no health section');
const health = (category, warnings, extra = {}) => ({ category, warnings, ...extra });
ui.renderAudit(ac, { task: { id: 't_1', tags: [], items: [], runs: [
  { started: 't1#1', item: 'a', cost_usd: 3, health: health('first', [], { cache_hit: 0.9 }) },
  { started: 't1#2', item: 'a', cost_usd: 1, health: health('rework', ['ref_storm'], {
    prompt_sections: { materials: 1200, other: 3 }, refs_read: [{ path: 'refs/t1/a.diff', reads: 2, chars: 5000 }] }) },
] }, onConfig() {} });
await tick();
assert.deepEqual([...ac.querySelectorAll('.rh-seg')].map(s => [s.dataset.seg, s.style.width]),
  [['first', '75%'], ['rework', '25%'], ['cold_reload', '0%']]);
assert.deepEqual([...ac.querySelectorAll('[data-warning]')].map(b => b.dataset.warning), ['ref_storm']);
assert.match(ac.querySelector('[data-detail="sections"]').textContent, /materials1,200/);
assert.match(ac.querySelector('[data-detail="refs"]').textContent, /refs\/t1\/a\.diff25,000/);
assert.match(ac.textContent, /cache 90%/);
assert.ok(![...ac.querySelectorAll('.ts-label')].some(l => l.textContent === 'Run'), 'the Run row moved to the thread bottom');

// --- clear
ui.clear(ac);
assert.equal(ac.innerHTML, '');
ui.renderAudit(ac, { task: { id: 't_1', tags: [], runs: [], items: [] }, onConfig() {} });
await tick();
assert.ok(ac.querySelector('.ts-row'), 'renders again after clear');

// ---- thread blocks drawn from models ----
const ctx = { copyText: t => calls.push(['copy', t]), openFile: k => calls.push(['open', k]),
  openDiff: (k, p) => calls.push(['diff', k, p]), submitItemAction: (t, k, a) => calls.push(['act', t, k, a]) };
const stream = blocks => ui.renderStream(c, { blocks, taskId: 'T', emptyHtml: '<i>none</i>', ctx });
const story = (extra = {}) => ({ st: 'done', hue: 'red', eid: 'item:fix', tip: 'Done', anchors: ['t1.4'], mark: '●', stateTip: 'Done',
  title: 'Fix', role: 'implementer', model: '', tag: '', bad: '', meta: '', bodyHtml: '<p>done</p>', spec: null,
  actions: null, files: [], ...extra });

// a step's diff is one button that opens the Changes tab; the timeline draws no inline diff
stream([{ key: 's', kind: 'story', model: story({ key: 'fix', diff: { item: 'fix', files: '2 files', added: 5, deleted: 1 } }) }]); await tick();
assert.equal(c.querySelector('.msg details'), null, 'no inline diff block');
c.querySelector('.msg-diff').click();
assert.deepEqual(calls.filter(x => x[0] === 'diff'), [['diff', 'fix', undefined]], 'the diff opens through openDiff');
calls.length = 0;
stream([{ key: 's', kind: 'story', model: story({ key: 'fix', diff: null }) }]); await tick();
assert.equal(c.querySelector('.msg-diff'), null, 'a step with no diff has no Diff control');

// an item that needs a person: Answer / Reject… / Drop… open its thread with the composer focused (words are
// written there); Approve and Retry act here
const openedItems = [];
ctx.openItem = (k, o) => openedItems.push([k, o]);
const acts = { taskId: 'T', key: 'ok', id: 'T:ok', input: false, hint: 'Your answer…', waitsFor: 'answer',
  buttons: [{ act: 'reply', label: 'Send answer' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: acts }) }]); await tick();
assert.equal(c.querySelector('textarea'), null, 'no answer box on the timeline');
let bts = [...c.querySelectorAll('.msg-actions .msg-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.textContent.trim(), b.className.includes('is-primary')]),
  [['reply', 'Reply', true], ['reject', 'Reject…', false]]);
bts[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: true }], ['ok', { focus: true }]]);
const appr = { ...acts, input: true, waitsFor: 'approval', buttons: [{ act: 'approve', label: 'Approve' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: appr }) }]); await tick();
bts = [...c.querySelectorAll('.msg-actions .msg-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.className.includes('is-primary')]), [['approve', true], ['reject', false]]);
bts[0].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['act', 'T', 'ok', 'approve'], 'Approve needs no words: it acts here');
// a thread root (waits for a person): Reply and Resolve open its thread; the note is written there. A legacy question keeps Answer.
const root = { ...acts, human: false, waitsFor: 'approval', buttons: [{ act: 'reply', label: 'Reply' },
  { act: 'resolve', label: 'Resolve · approve', title: 'Approve the item' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: root }) }]); await tick();
bts = [...c.querySelectorAll('.msg-actions .msg-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.textContent.trim()]), [['reply', 'Reply'], ['resolve', 'Resolve · approve'], ['reject', 'Reject…']]);
const nCalls = calls.length;
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: true }]], 'Resolve needs a note: it opens the thread');
assert.equal(calls.length, nCalls, 'and acts on nothing');
const legacy = { ...root, human: true, waitsFor: 'answer', buttons: [{ act: 'reply', label: 'Reply' }, { act: 'resolve', label: 'Resolve' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: legacy }) }]); await tick();
bts = [...c.querySelectorAll('.msg-actions .msg-btn')];
assert.equal(bts[0].textContent.trim(), 'Answer');
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['act', 'T', 'ok', 'resolve'], 'a legacy question resolves here');
const blk = { ...acts, waitsFor: null, buttons: [{ act: 'reply', label: 'Reply' }, { act: 'drop', label: 'Drop' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'blocked', actions: blk }) }]); await tick();
assert.deepEqual([...c.querySelectorAll('.msg-actions .msg-btn')].map(b => [b.textContent.trim(), b.className.includes('is-ghost')]),
  [['Reply', false], ['Drop…', true]]);

// an item that waits for a person: before anyone wrote, a click on the row opens its thread with the cursor in the composer
stream([{ key: 's', kind: 'story', model: story({ st: 'you', thread: { key: 'ok', label: '', people: [], lastTs: 0, note: '', reply: true } }) }]); await tick();
assert.equal(c.querySelector('.msg-actions'), null);
assert.equal(c.querySelector('.msg-replies'), null, 'no replies bar at 0 replies');
c.querySelector('.msg-main').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: true }]]);
stream([{ key: 's', kind: 'story', model: story({ st: 'you', thread: { key: 'ok', label: '1 reply', people: [], lastTs: 0, note: '', reply: true } }) }]); await tick();
assert.equal(c.querySelectorAll('.msg-replies').length, 1); assert.equal(c.querySelector('.msg-reply-count').textContent.trim(), '1 reply');
c.querySelector('.msg-main').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.splice(0), [['ok', { focus: false }]]);

// a thread with a conversation: its reply bar sits with the summary below the title, with participant avatars and note; none without one
const th = { key: 'fix', label: '3 replies', people: [{ name: 'you', hue: 'c', person: true }, { name: 'implementer', hue: 'g', person: false }],
  lastTs: Date.now() / 1000 - 600, note: '1 reply queued · runs after this turn' };
stream([{ key: 's', kind: 'story', model: story({ thread: th }) }]); await tick();
assert.equal(c.querySelector('.msg-head .msg-chip.is-replies'), null, 'replies link is not in the header');
assert.equal(c.querySelector('.msg-replies .msg-reply-count').textContent.trim(), '3 replies');
assert.equal(c.querySelectorAll('.msg-replies .msg-reply-av').length, 2, 'participant mini-avatars');
assert.match(c.querySelector('.msg-replies').title, /last reply /, 'the time of the last reply is its tooltip');
assert.equal(c.querySelector('.msg-replies .msg-reply-note').textContent, '1 reply queued · runs after this turn');
c.querySelector('.msg-main').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(openedItems.pop(), ['fix', undefined], 'the row opens the thread without grabbing the cursor');
stream([{ key: 's', kind: 'story', model: story({ thread: null }) }]); await tick();
assert.equal(c.querySelector('.msg-replies'), null);

// the floating toolbar: Reply in thread (composer focused) and a copy icon for the session's command
stream([{ key: 's', kind: 'story', model: story({ key: 'fix', acts: { reply: true, session: 'claude --resume s1' } }) }]); await tick();
assert.ok(c.querySelector('.msg').classList.contains('has-tools'));
const hb = [...c.querySelectorAll('.msg-tools button')];
assert.deepEqual(hb.map(b => b.textContent.trim()), ['', 'Reply in thread']);
hb[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(openedItems.pop(), ['fix', { focus: true }]);
const cp = c.querySelector('.msg-tools [data-act="session"]');
assert.equal(cp.getAttribute('aria-label'), 'Copy session: claude --resume s1'); assert.ok(cp.querySelector('svg'), 'an icon, not text');
cp.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); assert.deepEqual(calls.pop(), ['copy', 'claude --resume s1']);
stream([{ key: 's', kind: 'story', model: story({ acts: null }) }]); await tick();
assert.equal(c.querySelector('.msg-tools'), null); assert.ok(!c.querySelector('.msg').classList.contains('has-tools'));

// messages: an agent is a role-hued avatar and a name; a person an avatar with initials (a figure for You), a name, and who typed it
const msgModel = (speaker) => ({ eid: 't1.5', cont: false, foldMeta: false, author: 'x', speaker, kind: { label: 'proposal' },
  model: '', time: '09:03', timeTitle: '', leadHtml: '<p>hi</p>', facts: [], files: [], counts: '' });
stream([{ key: 'm', kind: 'msg', model: msgModel({ person: false, name: 'explorer', hue: 'purple', via: '', title: 'claude-explorer' }) }]); await tick();
let msg = c.querySelector('.msg');
assert.ok(!msg.classList.contains('is-person') && !msg.querySelector('.msg-dot'));
assert.equal(msg.querySelector('.msg-avatar').textContent, 'E');
assert.equal(msg.querySelector('.msg-name').textContent, '调研'); assert.equal(msg.querySelector('.msg-name').getAttribute('title'), 'claude-explorer');
stream([{ key: 'm', kind: 'msg', model: msgModel({ person: true, name: 'Chuan', initials: 'CH', via: 'claude', title: 'Chuan via claude' }) }]); await tick();
msg = c.querySelector('.msg');
assert.ok(msg.classList.contains('is-person')); assert.equal(msg.querySelector('.msg-avatar').textContent, 'CH');
assert.equal(msg.querySelector('.msg-name').textContent, 'Chuan'); assert.equal(msg.querySelector('.msg-via').textContent, '经 claude');
stream([{ key: 'm', kind: 'msg', model: msgModel({ person: true, name: 'You', initials: '', via: '', title: 'human' }) }]); await tick();
assert.ok(c.querySelector('.msg-avatar svg'), '"You" gets a figure'); assert.equal(c.querySelector('.msg-via'), null);

// a file link opens the file; one with nothing to open is plain text
stream([{ key: 's', kind: 'story', model: story({ files: [{ path: 'a.py', key: 'a.py', modified: true, interactive: true }, { path: 'b.py', key: 'b.py', modified: false, interactive: false }] }) }]); await tick();
const fl = c.querySelectorAll('.msg-files .file-link');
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
ui.renderConstraints(cs, { list: ['x < y', 'run `pytest`'] }); await tick();
assert.deepEqual([...cs.children].map(e => [e.localName, e.textContent]), [['li', 'x < y'], ['li', 'run pytest']]);
assert.equal(cs.children[1].querySelector('code').textContent, 'pytest');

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
ui.renderTabs(tb, { tabs: [], onActivate() {}, onClose() {} }); await tick(); assert.equal(tb.textContent, '未打开文件');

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

// Changes tab: the one diff view. Its nav row (Tier 2) goes into the host it is given (#inspector-sub-changes
// on the page), every file's hunks render at once below
{
  const cc = document.createElement('div'); document.body.appendChild(cc);
  const sub = document.createElement('div'); sub.id = 'inspector-sub-changes'; document.body.appendChild(sub);
  const picks = [], focused = [];
  const big = { path: 'src/big.js', status: 'modified', binary: false, added: 320, deleted: 0, hunks: [{ header: '@@ -0,0 +1,320 @@',
    lines: Array.from({ length: 320 }, (_, k) => ({ type: 'add', text: 'x' + k, old: null, new: k + 1 })) }] };
  const files = [
    { path: 'pkg/a.py', status: 'modified', binary: false, added: 2, deleted: 1, hunks: [{ header: '@@ -1,2 +1,3 @@ def f():', lines: [
      { type: 'ctx', text: 'x', old: 1, new: 1 }, { type: 'del', text: 'y <b>', old: 2, new: null }, { type: 'add', text: 'z', old: null, new: 2 },
      { type: 'add', text: 'w', old: null, new: 3 }] }] },
    { path: 'b.py', status: 'added', binary: false, added: 1, deleted: 0, hunks: [{ header: '@@ -0,0 +1 @@', lines: [{ type: 'add', text: 'n', old: null, new: 1 }] }] },
    { path: 'logo.png', status: 'added', binary: true, added: 0, deleted: 0, hunks: [] },
    big];
  const data = { source: 'worktree', branch: 'blast/T', added: 323, deleted: 1, commit: null, files };
  const props = (x = {}) => ({ data, items: [{ item: 'k', title: 'Do k', added: 1, deleted: 0 }], source: '', taskId: 'T', sub,
    focus: { path: '', seq: 0 }, onPick: s => picks.push(s), onFocus: p => focused.push(p), ...x });
  const q = s => sub.querySelector(s), qa = s => [...sub.querySelectorAll(s)];
  const frame = () => new Promise(r => setTimeout(r, 150));   // effects run after paint (preact falls back to a timer)
  const down = el => el.dispatchEvent(new dom.window.MouseEvent('mousedown', { bubbles: true }));
  // Consulting on one file leaves the diff open, including its selected step and file.
  const ctx = { topicContext: () => ({ task: { id: 'T' }, project: 'demo', canDispatch: true }) };
  ui.renderChanges(cc, props({ ctx, source: 'k' })); await tick();
  const file = cc.querySelector('[data-path="pkg/a.py"]');
  file.querySelector('[data-act="ask-buddy"]').click(); await tick();
  assert.ok(file.querySelector('textarea'));
  assert.equal(cc.querySelectorAll('textarea').length, 1);
  assert.ok(file.querySelector('[data-act="ask"]'));
  assert.equal(file.querySelector('[data-recipient="dispatch"]'), null);
  assert.equal(file.querySelector('header').getAttribute('aria-expanded'), 'true');
  assert.deepEqual(picks, []);
  ui.renderChanges(cc, props()); await tick();
  // one row, in the host: picker, step arrows, file nav, stat, ⋯ — no boxed bar, no jump strip, nothing in the view
  assert.equal(cc.querySelector('.sub-inline, .sub-pick, .sub-count'), null, 'with a host, the row is not drawn in the view');
  assert.ok(q('label.project-pick.sub-pick select'), 'the source picker is a quiet .project-pick over a native select');
  assert.equal(q('.sub-pick-t').textContent, 'Task total');
  assert.ok(q('.icon-btn.sub-src-prev') && q('.icon-btn.sub-src-next') && q('.icon-btn.sub-file-prev') && q('.icon-btn.sub-file-next') && q('.icon-btn.sub-more'));
  assert.match(q('.sub-stat').textContent, /4 files.*\+323.*−1/, 'the stat (shown >= 720px by CSS)');
  assert.match(q('.sub-count').title, /pkg\/a\.py · 4 files \+323 −1 · jump to a file/, 'and in the counter tooltip');
  assert.equal(q('.menu'), null, 'no popover until asked');
  assert.equal(cc.querySelectorAll('.dv-file').length, 4, 'every file is in the one scroll');
  // no per-file click: small text files are open with their hunks right away
  const fa = cc.querySelector('.dv-file[data-path="pkg/a.py"]');
  assert.equal(fa.querySelector('.dv-dir').textContent, 'pkg/'); assert.equal(fa.querySelector('.dv-path b').textContent, 'a.py');
  assert.equal(fa.querySelectorAll('.dv-row.is-add').length, 2); assert.equal(fa.querySelectorAll('.dv-row.is-del').length, 1);
  const del = fa.querySelector('.dv-row.is-del');
  assert.equal(del.querySelectorAll('.dv-ln')[0].dataset.n, '2'); assert.equal(del.querySelectorAll('.dv-ln')[1].dataset.n, '');
  assert.equal(del.querySelector('.dv-code').textContent, 'y <b>', 'code is text, not markup');
  assert.equal(fa.querySelector('.dv-hunk-r').textContent, '@@ -1,2 +1,3 @@'); assert.equal(fa.querySelector('.dv-hunk-c').textContent, ' def f():');
  assert.ok(cc.querySelector('.dv-file[data-path="b.py"] .dv-badge.is-added'));
  // binary and large files start collapsed; one click expands
  const bin = cc.querySelector('.dv-file[data-path="logo.png"]'), bg = cc.querySelector('.dv-file[data-path="src/big.js"]');
  assert.ok(bin.classList.contains('is-collapsed') && bg.classList.contains('is-collapsed'));
  assert.equal(bg.querySelectorAll('.dv-row').length, 0);
  bg.querySelector('.dv-file-h').click(); await tick();
  assert.equal(cc.querySelector('.dv-file[data-path="src/big.js"]').querySelectorAll('.dv-row').length, 320);
  // ⋯: where the diff was read, Wrap (a .check item, on by default), Collapse / Expand all; a pick closes it
  cc.querySelector('.dv-file[data-path="pkg/a.py"] .dv-file-h').click(); await tick();
  assert.equal(cc.querySelector('.dv-file[data-path="pkg/a.py"]').querySelectorAll('.dv-row').length, 0);
  q('.sub-more').click(); await tick();
  assert.equal(q('.sub-more').getAttribute('aria-expanded'), 'true');
  assert.match(q('.sub-more-menu .menu-label.sub-where').textContent, /live worktree · blast\/T/);
  assert.equal(q('.sub-shared'), null, 'no shared warning unless shared');
  assert.equal(q('.sub-dot'), null);
  assert.ok(q('.menu-item.sub-wrap').classList.contains('is-active') && q('.sub-wrap svg.check'), 'Wrap is checked by default');
  assert.equal(q('.sub-wrap').getAttribute('aria-checked'), 'true');
  assert.ok(q('.sub-keys .kbd'), 'the menu names the keys');
  assert.equal(q('.sub-fold-all').textContent.trim(), 'Expand all');
  q('.sub-fold-all').click(); await tick();
  assert.equal(q('.sub-more-menu'), null, 'a pick closes the menu');
  assert.equal(cc.querySelectorAll('.dv-file.is-collapsed').length, 0, 'Expand all opens every file');
  q('.sub-more').click(); await tick();
  assert.equal(q('.sub-fold-all').textContent.trim(), 'Collapse all');
  q('.sub-fold-all').click(); await tick();
  assert.equal(cc.querySelectorAll('.dv-file.is-collapsed').length, 4);
  // Wrap: on by default (the diff reads top-down, no horizontal scroll); toggled from ⋯, same store key
  assert.ok(cc.querySelector('.dv').classList.contains('is-wrap'), 'wrap is on by default');
  q('.sub-more').click(); await tick(); q('.sub-wrap').click(); await tick();
  assert.ok(!cc.querySelector('.dv').classList.contains('is-wrap'), 'Wrap off: long lines scroll sideways');
  assert.equal(ui.store.expand.peek('diff-wrap'), false);
  q('.sub-more').click(); await tick();
  assert.ok(!q('.sub-wrap').classList.contains('is-active'));
  q('.sub-wrap').click(); await tick();
  assert.ok(cc.querySelector('.dv').classList.contains('is-wrap'), 'and back on');
  // the file-jump popover: n / N opens it, one .menu-item per file, the active one checked and scrolled to
  let scrolled = 0; dom.window.HTMLElement.prototype.scrollIntoView = function (o) { if (this.classList.contains('is-active') && o.block === 'nearest') scrolled++; };
  q('.sub-count').click(); await frame();
  assert.equal(q('.sub-count').getAttribute('aria-expanded'), 'true');
  assert.ok(q('.menu-wrap.sub-pop > .menu.sub-jump'), 'a .menu in a .menu-wrap');
  assert.equal(qa('.sub-jump .menu-item.sub-jf').length, 4, 'one row per file');
  assert.match(q('.sub-jump .sub-head').textContent, /4 files \+323 −1/, 'the header carries the stat');
  assert.deepEqual(qa('.sub-jf.is-active').map(a => a.dataset.path), ['pkg/a.py']);
  assert.ok(q('.sub-jf.is-active svg.check'));
  const ra = q('.sub-jf[data-path="pkg/a.py"]');
  assert.equal(ra.querySelector('.sub-jf-p b').textContent, 'a.py'); assert.equal(ra.querySelector('.sub-jf-d').textContent, 'pkg/');
  assert.ok(ra.querySelector('.dv-badge') && ra.querySelector('.dv-stat'));
  assert.equal(scrolled, 1, 'the active row is scrolled into view');
  q('.sub-jf[data-path="b.py"]').click(); await tick();
  assert.equal(q('.sub-jump'), null, 'a pick closes it');
  assert.ok(!cc.querySelector('.dv-file[data-path="b.py"]').classList.contains('is-collapsed'), 'and expands that file');
  assert.deepEqual(focused, ['b.py']);
  // Esc and a press outside close it; a press inside does not
  q('.sub-count').click(); await frame();
  assert.equal(ui.changesMenuOpen(), true);
  assert.equal(ui.changesKey('Escape'), true); await tick();
  assert.equal(q('.sub-jump'), null, 'Esc closes it'); assert.equal(ui.changesMenuOpen(), false);
  assert.equal(ui.changesKey('Escape'), false, 'Esc with nothing open is not the diff\'s');
  q('.sub-count').click(); await frame();
  down(q('.sub-jf')); await tick();
  assert.ok(q('.sub-jump'), 'a press inside keeps it');
  down(cc.querySelector('.dv-body')); await tick();
  assert.equal(q('.sub-jump'), null, 'a press outside closes it');
  q('.sub-more').click(); await frame();
  down(document.body); await tick();
  assert.equal(q('.sub-more-menu'), null, 'the ⋯ menu too');
  // focus from openDiff(source, path) expands and focuses that file
  ui.renderChanges(cc, props({ focus: { path: 'pkg/a.py', seq: 1 } })); await tick();
  const isOpen = () => !cc.querySelector('.dv-file[data-path="pkg/a.py"]').classList.contains('is-collapsed');
  for (let i = 0; i < 50 && !isOpen(); i++) await new Promise(r => setTimeout(r, 10));   // the jump runs after a frame
  assert.ok(isOpen(), 'the focused file opens');
  // the source picker
  const sel = q('select');
  assert.equal(sel.options.length, 2);
  sel.value = 'k'; sel.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  assert.deepEqual(picks, ['k']);
  // step navigation: ‹ › cycle '' (task total) -> each step -> back, titled with the target and key; All changes only on a step
  const two = [{ item: 'k', title: 'Do k', added: 1, deleted: 0 }, { item: 'm', title: 'Do m', added: 2, deleted: 1 }];
  ui.renderChanges(cc, props({ items: two })); await tick();
  assert.equal(q('.sub-src-prev').title, 'Previous diff: Do m (,)', 'from the total, ‹ wraps to the last step');
  assert.equal(q('.sub-src-next').title, 'Next diff: Do k (.)');
  assert.equal(q('.sub-all'), null, 'the total has no All changes');
  q('.sub-src-next').click(); q('.sub-src-prev').click();
  assert.deepEqual(picks.slice(1), ['k', 'm']);
  ui.renderChanges(cc, props({ items: two, source: 'k' })); await tick();
  assert.equal(q('.sub-pick-t').textContent, 'Do k');
  assert.equal(q('.sub-src-prev').title, 'Previous diff: Task total (,)');
  assert.ok(q('button.sub-ghost.sub-all .sub-all-t') && q('.sub-all svg'), 'All changes: a text ghost with its narrow-width icon');
  q('.sub-all').click();
  assert.deepEqual(picks.slice(3), [''], 'All changes goes back to the task total');
  // keys: . , step through the sources, j k through the files (each returns whether it was the diff's)
  picks.length = 0;
  assert.equal(ui.changesKey('.'), true); assert.equal(ui.changesKey(','), true);
  assert.deepEqual(picks, ['m', ''], 'from step k: . is m, , is the total');
  assert.equal(ui.changesKey('['), false, '[ and ] are not the diff\'s'); assert.equal(ui.changesKey(']'), false);
  ui.renderChanges(cc, props({ items: [] })); await tick();
  assert.equal(q('.sub-src-prev'), null, 'no steps: no step arrows');
  assert.equal(ui.changesKey('.'), false, 'and no step keys');
  // file navigation: ↑ n / N ↓, the active file marked in the popover, quiet ↑ ↓ on each file header
  ui.renderChanges(cc, props()); await tick();
  const count = () => q('.sub-count').textContent;
  const activeJump = async () => { q('.sub-count').click(); await tick(); const r = qa('.sub-jf.is-active').map(a => a.dataset.path); ui.changesKey('Escape'); await tick(); return r; };
  ui.renderChanges(cc, props({ source: 'k' })); await frame(); ui.renderChanges(cc, props()); await frame();   // a source switch starts on file 1
  assert.equal(count(), '1 / 4');
  assert.ok(q('.sub-file-prev').disabled, 'no file before the first (shown, not hidden)');
  assert.deepEqual(await activeJump(), ['pkg/a.py']);
  focused.length = 0;
  q('.sub-file-next').click(); await tick();
  assert.equal(count(), '2 / 4'); assert.deepEqual(focused, ['b.py']); assert.deepEqual(await activeJump(), ['b.py']);
  assert.ok(!q('.sub-file-prev').disabled);
  q('.sub-file-prev').click(); await tick();
  assert.equal(count(), '1 / 4');
  assert.equal(ui.changesKey('j'), true); await tick();
  assert.equal(count(), '2 / 4', 'j: next file');
  assert.equal(ui.changesKey('k'), true); await tick();
  assert.equal(count(), '1 / 4', 'k: previous file');
  assert.deepEqual(focused, ['b.py', 'pkg/a.py', 'b.py', 'pkg/a.py']);
  // header arrows move to the neighbour file without folding this one
  const hb = () => cc.querySelector('.dv-file[data-path="b.py"]');
  const wasOpen = hb().classList.contains('is-collapsed');
  hb().querySelector('.dv-fnav-next').click(); await tick();
  assert.equal(hb().classList.contains('is-collapsed'), wasOpen, 'the header arrow does not toggle the file');
  assert.equal(focused.at(-1), 'logo.png'); assert.equal(count(), '3 / 4');
  const fa1 = () => cc.querySelector('.dv-file[data-path="pkg/a.py"]'), fa1Closed = fa1().classList.contains('is-collapsed');
  assert.equal(fa1().querySelector('.dv-fnav-prev').getAttribute('aria-disabled'), 'true');
  fa1().querySelector('.dv-fnav-prev').click(); await tick();
  assert.equal(fa1().classList.contains('is-collapsed'), fa1Closed, 'an end arrow does nothing, not even fold');
  assert.equal(focused.at(-1), 'logo.png');
  // reading along: scrolling makes the file whose header reached the top the active one
  await new Promise(r => setTimeout(r, 300));   // past the jump's settle time
  const dvb = cc.querySelector('.dv-body');
  Object.defineProperty(dvb, 'scrollTop', { configurable: true, get: () => 500, set() {} });
  dvb.getBoundingClientRect = () => ({ top: 0, bottom: 400 });
  [-300, -100, 4, 400].forEach((y, i) => { cc.querySelectorAll('.dv-file')[i].getBoundingClientRect = () => ({ top: y }); });
  dvb.dispatchEvent(new dom.window.Event('scroll')); await new Promise(r => setTimeout(r, 30)); await tick();
  assert.equal(count(), '3 / 4'); assert.deepEqual(await activeJump(), ['logo.png']);
  [-300, -2, 300, 700].forEach((y, i) => { cc.querySelectorAll('.dv-file')[i].getBoundingClientRect = () => ({ top: y }); });
  dvb.dispatchEvent(new dom.window.Event('scroll')); await new Promise(r => setTimeout(r, 30)); await tick();
  assert.equal(count(), '2 / 4', 'scrolling back up moves the active file');
  delete dvb.scrollTop;
  // a source switch returns to the top and the first file
  ui.renderChanges(cc, props({ source: 'k' })); await frame();
  assert.equal(count(), '1 / 4');
  ui.renderChanges(cc, props()); await frame();
  // a shared run: an amber dot on ⋯ and the warning as the menu's first line; one file: no file arrows, no n / N
  ui.renderChanges(cc, props({ source: 'k', data: { source: 'run', shared: true, added: 1, deleted: 0, files: [files[1]] } })); await tick();
  assert.ok(q('.sub-more .sub-dot'), 'a shared run marks ⋯');
  assert.equal(qa('.sub-file-prev, .sub-file-next, .sub-count').length, 0, 'one file needs no file nav');
  assert.equal(ui.changesKey('j'), false, 'nor j / k');
  q('.sub-more').click(); await tick();
  assert.ok(q('.sub-more-menu').firstElementChild.classList.contains('sub-shared'), 'the warning leads the menu');
  assert.match(q('.sub-shared').textContent, /Shared worktree/);
  ui.changesKey('Escape'); await tick();
  // a non-worktree task total: no files, a pointer to the steps; the picker stays to reach them
  ui.renderChanges(cc, props({ data: { source: 'none', added: 0, deleted: 0, files: [] } })); await tick();
  assert.match(cc.querySelector('.dv-note').textContent, /Pick a step/);
  assert.ok(q('.sub-pick') && q('.sub-src-next'), 'no files but steps: the row keeps the picker');
  assert.equal(qa('.sub-count, .sub-stat, .sub-more').length, 0);
  // no changes at all: the host stays empty (Tier 2 hides)
  ui.renderChanges(cc, props({ items: [], data: { source: 'worktree', added: 0, deleted: 0, files: [] } })); await tick();
  assert.equal(cc.querySelector('.dv-note').textContent, 'No changes');
  assert.equal(sub.childNodes.length, 0, 'N=0: nothing in Tier 2');
  ui.renderChanges(cc, props({ data: { loading: true } })); await tick();
  assert.equal(cc.querySelector('.dv-note').textContent, 'Loading…');
  // clearing the view empties its Tier 2 row too, and the keys go with it
  ui.clear(cc); await tick();
  assert.equal(sub.childNodes.length, 0, 'unmount clears the host');
  assert.equal(ui.changesKey('j'), false); assert.equal(ui.changesMenuOpen(), false);
  // drawn without a host, the row leads the view
  ui.renderChanges(cc, props({ sub: null })); await tick();
  assert.ok(cc.querySelector('.dv > .sub-inline .sub-pick'), 'no host: the row is inline');
  ui.clear(cc); await tick();
  // highlighting: with hljs present an expanded file's lines are highlighted; without it, plain text
  window.hljs = { highlight: (t) => ({ value: '<span class="hljs-keyword">' + t + '</span>' }) };
  ui.renderChanges(cc, props({ data: { source: 'worktree', added: 1, deleted: 0, files: [files[1]] } })); await tick();
  assert.ok(cc.querySelector('.dv-row.is-add .dv-code .hljs-keyword'), 'hljs highlights by extension');
  window.hljs = { highlight: () => { throw new Error('no'); } };
  ui.renderChanges(cc, props({ data: { source: 'worktree', added: 2, deleted: 1, files: [files[0]] } })); await tick();
  assert.equal(cc.querySelector('.dv-row.is-del .dv-code').textContent, 'y <b>', 'falls back to text when hljs fails');
  delete window.hljs;

  // word-level diff: a 1:1 del/add pair highlights only the changed words, in plain text and inside hljs markup
  const C = await import(S + '/app/changes.js');
  const st = [{ item: 'a' }, { item: 'b' }];
  assert.deepEqual(C.sourceOrder(st), ['', 'a', 'b']);
  assert.deepEqual([C.stepSource(st, '', 1), C.stepSource(st, 'b', 1), C.stepSource(st, '', -1), C.stepSource(st, 'a', -1), C.stepSource(st, 'gone', 1)],
    ['a', '', 'b', '', 'a'], 'step sources cycle; an unknown source counts as the total');
  assert.deepEqual(C.wordRanges('const total = sum(a)', 'const total = sum(b)'), { del: [18, 19], add: [18, 19] });
  assert.deepEqual(C.wordRanges('x = oldName + 1', 'x = newName + 1'), { del: [4, 11], add: [4, 11] }, 'whole identifier');
  assert.equal(C.wordRanges('same', 'same'), null);
  assert.equal(C.wordRanges('alpha beta', 'zzz qqq'), null, 'an unrelated rewrite highlights nothing');
  const pairs = C.pairWords([{ type: 'ctx', text: 'a' }, { type: 'del', text: 'let v = 1;' }, { type: 'add', text: 'let v = 22;' },
    { type: 'del', text: 'only del' }, { type: 'add', text: 'x1' }, { type: 'add', text: 'x2' }]);
  assert.deepEqual(pairs, { 1: [8, 9], 2: [8, 10] }, 'only equal-length del/add runs pair');
  assert.equal(C.markRange('<span class="k">let</span> a &lt; b', 4, 9), '<span class="k">let</span> <span class="dv-w">a &lt; b</span>');
  assert.equal(C.markRange('<span class="k">foo</span>bar', 2, 4),
    '<span class="k">fo<span class="dv-w">o</span></span><span class="dv-w">b</span>ar', 'closes and reopens around tags');
  const wd = { path: 'w.py', status: 'modified', binary: false, added: 1, deleted: 1, hunks: [{ header: '@@ -1 +1 @@', lines: [
    { type: 'del', text: 'if a < old_value:', old: 1, new: null }, { type: 'add', text: 'if a < new_value:', old: null, new: 1 }] }] };
  ui.renderChanges(cc, props({ data: { source: 'worktree', added: 1, deleted: 1, files: [wd] } })); await tick();
  assert.equal(cc.querySelector('.dv-row.is-del .dv-w').textContent, 'old_value');
  assert.equal(cc.querySelector('.dv-row.is-add .dv-w').textContent, 'new_value');
  assert.equal(cc.querySelector('.dv-row.is-del .dv-code').textContent, 'if a < old_value:', 'text stays escaped and whole');
  window.hljs = { highlight: (t) => ({ value: '<span class="hljs-keyword">if</span>' + t.slice(2).replace(/</g, '&lt;') }) };
  ui.renderChanges(cc, props({ data: { source: 'worktree', added: 1, deleted: 1, files: [{ ...wd }] } })); await tick();
  const hl = cc.querySelector('.dv-row.is-add .dv-code');
  assert.ok(hl.querySelector('.hljs-keyword'), 'syntax colours kept');
  assert.equal(hl.querySelector('.dv-w').textContent, 'new_value');
  assert.equal(hl.textContent, 'if a < new_value:');
  delete window.hljs;

  // many files: the popover lists them all (it scrolls, max-height 320px), no fold state, nothing inline
  const many = Array.from({ length: 30 }, (_, k) => ({ path: 'd/m' + k + '.py', status: 'modified', binary: false, added: 1, deleted: 0,
    hunks: [{ header: '@@ -0,0 +1 @@', lines: [{ type: 'add', text: 'n', old: null, new: 1 }] }] }));
  ui.renderChanges(cc, props({ taskId: 'J30', data: { source: 'worktree', added: 30, deleted: 0, files: many } })); await tick();
  assert.equal(q('.sub-count').textContent, '1 / 30');
  assert.equal(qa('.sub-jf').length, 0);
  q('.sub-count').click(); await tick();
  assert.equal(qa('.sub-jf').length, 30, 'one click lists every file');
  ui.changesKey('Escape'); await tick();
  ui.clear(cc); await tick();
}

// Timeline artifacts appear only for the selected item.
{
  const rt = document.createElement('div'); document.body.appendChild(rt);
  const calls = [];
  const arts = [
    { path: 'refs/t1-handoff.md', from: 'turn 1', diff: false, item: 'review', kind: 'doc' },
    { path: 'refs/t1/impl.diff', from: '+96 −31', diff: true, item: 'impl' },
    { path: 'refs/t1/run.log', from: 'turn 1', diff: false, item: 'impl', kind: 'log' }];
  ui.renderRightTimeline(rt, { needs: null, rows: [], artifacts: arts, onOpen() {}, onOpenFile: p => calls.push('file:' + p) });
  await tick();
  assert.ok(!rt.querySelector('.rt-io-card'), 'no fallback output without a selection');
  ui.renderRightTimeline(rt, { rows: [], openKey: 'review', artifacts: arts, onOpenFile: p => calls.push('file:' + p) });
  await tick();
  const els = rt.querySelectorAll('.rt-art');
  assert.equal(els.length, 1);
  els[0].click();
  assert.deepEqual(calls, ['file:refs/t1-handoff.md']);
  // an open item: only its own Output (no Other task artifacts)
  ui.renderRightTimeline(rt, { needs: null, rows: [], openKey: 'impl', taskId: 'tA', artifacts: arts, onOpen() {}, onOpenFile() {} });
  await tick();
  const secs = [...rt.querySelectorAll('.rt-sec')].map(e => e.textContent.replace(/\s+/g, ' ').trim());
  assert.equal(secs.length, 1);
  assert.match(secs[0], /^引用\s*1$/);
  assert.equal(rt.querySelectorAll('.rt-art').length, 1, 'only this item artifacts shown');
  assert.ok(!/Other task artifacts/.test(rt.textContent));
  // nothing of its own: card is hidden
  ui.renderRightTimeline(rt, { needs: null, rows: [], openKey: 'zzz', taskId: 'tB', artifacts: arts, onOpen() {}, onOpenFile() {} });
  await tick();
  assert.equal(rt.querySelectorAll('.rt-art').length, 0);
  assert.ok(!rt.querySelector('.rt-io-card'));

  // Strictly 1-line restrained checklist rows (no inline metadata sub-lines, no summary footer)
  const row = (o) => ({ kind: 'item', key: 'a', title: 'Audit', role: 'explorer', st: 'done', meta: '1m', accept: '', preview: '', tone: '', count: 0, open: false, question: false, ...o });
  ui.renderRightTimeline(rt, { needs: null, taskId: 'tC', artifacts: [], onOpen() {}, onOpenFile() {}, rows: [
    row({ verdict: { v: 'pass', tone: 'pass', icon: '✓' }, facts: [{ k: 'replies', v: '2 replies' }], diff: { item: 'a', files: '2 files', added: 17, deleted: 0 } }),
    row({ key: 'b', title: 'Implement', st: 'running', meta: 'working', open: true }),
    row({ key: 'c', title: 'Review', st: 'done', verdict: { v: 'fail', tone: 'fail', icon: '✕' } })] });
  await tick();
  const items = rt.querySelectorAll('.rt-row');
  assert.equal(items.length, 3);
  assert.ok(items[0].classList.contains('is-done') && items[0].querySelector('.rt-glyph.is-done'));
  assert.ok(items[1].classList.contains('is-open') && items[1].querySelector('.rt-trail.is-running').textContent === '运行中');
  assert.ok(items[2].querySelector('.rt-glyph.is-fail'));
  for (const sel of ['.rt-summary', '.rt-sub', '.rt-diff', '.rt-fact', '.rt-card', '.rt-owes', '.rt-acc']) assert.ok(!rt.querySelector(sel), 'restrained 1-line rows omit ' + sel);

  // Unified Input / Output card (prompt, upstream item, source refs + diff and output files)
  const ctxCalls = [];
  const ctx = [
    { kind: 'prompt', path: 'refs/t1/impl-1-prompt.md', label: 'impl-1-prompt.md', note: 'prompt' },
    { kind: 'after', key: 'audit', label: 'Audit', note: 'after' },
    { kind: 'ref', path: 'docs/design/spec.md', label: 'spec.md', note: 'spec' },
  ];
  const outs = [
    { kind: 'diff', item: 'impl', files: '21 files', added: 900, deleted: 489 },
    { kind: 'file', path: 'refs/t1/handoff.md', label: 'handoff.md', note: 'handoff', fileKind: 'doc' },
  ];
  ui.renderRightTimeline(rt, { needs: null, rows: [], openKey: 'impl', context: ctx, outputs: outs, artifacts: [],
    onOpen: k => ctxCalls.push('item:' + k), onOpenFile: p => ctxCalls.push('file:' + p), onOpenDiff: k => ctxCalls.push('diff:' + k) });
  await tick();
  assert.equal(rt.querySelectorAll('.rt-ctx .rt-art').length, 3);
  assert.equal(rt.querySelectorAll('.rt-out .rt-art').length, 2);
  rt.querySelectorAll('.rt-ctx .rt-art').forEach(b => b.click());
  rt.querySelectorAll('.rt-out .rt-art').forEach(b => b.click());
  assert.deepEqual(ctxCalls, ['file:refs/t1/impl-1-prompt.md', 'item:audit', 'file:docs/design/spec.md', 'diff:impl', 'file:refs/t1/handoff.md']);

  ui.renderRightTimeline(rt, { needs: null, rows: [], artifacts: [], onOpen() {}, onOpenFile() {} }); await tick();
  assert.ok(!rt.querySelector('.rt-summary') && !rt.querySelector('.rt-list') && !rt.querySelector('.rt-io-card'));

  // Feature group header rows in the right timeline
  ui.renderRightTimeline(rt, { needs: null, rows: [
    { kind: 'group', key: 'group:auth', name: 'auth', count: 2 },
    { kind: 'item', key: 'a', title: 'Audit', role: 'explorer', st: 'done', meta: '1m', accept: 'Verify token expiry', preview: '', tone: '', count: 0, open: false, question: false }
  ], title: '', artifacts: [], onOpen() {}, onOpenFile() {}, onOpenDiff() {} });
  await tick();
  assert.equal(rt.querySelector('.rt-group-n').textContent, 'auth');
  assert.equal(rt.querySelector('.rt-group-c').textContent, '2');
  assert.equal(rt.querySelector('.rt-title').textContent, 'Audit');
  // Detour branch rows (`is-detour` + `↳` marker) and planned/staged dimming
  ui.renderRightTimeline(rt, { needs: null, taskId: 'tDet', rows: [
    row({ key: 'rev1', title: 'Review Phase 1', st: 'done', kids: 1, verdict: { v: 'fail', tone: 'fail', icon: '✕' } }),
    row({ key: 'fix1', title: 'Fix Phase 1', st: 'running', meta: 'working', parent: 'rev1', depth: 1, detour: true }),
    row({ key: 'p2', title: 'Phase 2', st: 'planned', meta: 'staged' }),
  ], artifacts: [], onOpen() {}, onOpenFile() {}, onOpenDiff() {} });
  await tick();
  const detRows = rt.querySelectorAll('.rt-row');
  assert.equal(detRows.length, 3);
  assert.ok(detRows[1].classList.contains('is-detour') && detRows[1].classList.contains('is-nested'));
  assert.equal(detRows[1].querySelector('.rt-branch').textContent, '↳');
  assert.ok(detRows[2].classList.contains('is-planned'), 'staged row dims with is-planned');
}
// Story block: item diff metadata that opens the Changes tab
{
  const sb = document.createElement('div'); document.body.appendChild(sb);
  const calls = [];
  ui.renderStream(sb, { taskId: 't', blocks: [{ key: 'impl', kind: 'story', model: { st: 'done', hue: 'red', key: 'impl', eid: 'item:impl', anchors: [],
    title: 'Implement', files: [], thread: null, acts: null, diff: { item: 'impl', files: '3 files', added: 96, deleted: 31 } } }],
    ctx: { openDiff: k => calls.push(k), openFile() {}, copyText() {}, openItem() {} } });
  await tick();
  const b = sb.querySelector('.msg-diff');
  assert.ok(b, 'diff metadata shown');
  assert.match(b.textContent, /3 files.*\+96.*31/);
  b.click();
  assert.deepEqual(calls, ['impl']);
}
console.log('ALL OK');
