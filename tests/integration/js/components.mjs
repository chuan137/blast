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
  alert: false, waitsTitle: '', runningTitle: '', last: 0, ...o });
const tick = () => new Promise(r => setTimeout(r, 0));

// 1. renders rows with all the badges
ui.renderTasksList(c, base([row('a', {number: 3, active: true, alert: true, waitsTitle: 'Waits for you: x', runningTitle: 'planner running', last: 42}), row('b')]));
await tick();
const items = c.querySelectorAll('.nav-item');
assert.equal(items.length, 2);
assert.ok(items[0].classList.contains('is-active') && !items[1].classList.contains('is-active'));
assert.equal(items[0].getAttribute('title'), 'tip a');
assert.equal(items[0].querySelector('.mono').textContent, 't3');
assert.equal(items[0].querySelector('.label').textContent, 'Title a');
const asides = [...items[0].querySelectorAll('.aside')].map(e => e.textContent);
assert.deepEqual(asides, ['t3', '!', '?', '●', '42s']);
assert.match(items[0].querySelector('[title="Process alert"]').getAttribute('style'), /var\(--accent-amber\)/);
assert.equal(items[1].querySelectorAll('.aside').length, 0);

// 2. click calls back with the id
items[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['select', 'b']);

// 3. a refresh reuses the DOM nodes (this is what keeps scroll/selection/hover alive)
ui.renderTasksList(c, base([row('a', {title: 'Renamed a', number: 3, last: 50}), row('b', {active: true})]));
await tick();
const after = c.querySelectorAll('.nav-item');
assert.equal(after[0], items[0], 'row a keeps its DOM node');
assert.equal(after[1], items[1], 'row b keeps its DOM node');
assert.equal(after[0].querySelector('.label').textContent, 'Renamed a');
assert.ok(after[1].classList.contains('is-active') && !after[0].classList.contains('is-active'));

// 4. reordering moves nodes instead of recreating them (keys work)
ui.renderTasksList(c, base([row('b', {active: true}), row('a', {title: 'Renamed a'})]));
await tick();
const re = c.querySelectorAll('.nav-item');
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
assert.equal(c.querySelector('.label').textContent, '<img src=x onerror=alert(1)>');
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

// --- audit
const ac = document.createElement('div');
const picked = [];
ui.renderAudit(ac, { stats: { tasks: 3, entries: 9 }, alerts: [], onSelect: t => picked.push(t) });
await tick();
assert.deepEqual([...ac.querySelectorAll('.num')].map(e => e.textContent), ['3', '9', '0']);
assert.equal(ac.querySelector('.num[style]'), null);
assert.equal(ac.querySelector('.audit-row'), null);
assert.match(ac.textContent, /None detected\./);
ui.renderAudit(ac, { stats: { tasks: 3, entries: 9 }, onSelect: t => picked.push(t),
  alerts: [{ task: 't_1', label: '<i>stalled</i>', severity: 'warning' }] });
await tick();
assert.equal(ac.querySelector('.num[style]').textContent, '1');
assert.equal(ac.querySelectorAll('.audit-row').length, 1);
assert.equal(ac.querySelector('.audit-row i'), null, 'labels are text, not HTML');
ac.querySelector('.audit-row button').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(picked, ['t_1']);

// --- clear
ui.clear(ac);
assert.equal(ac.innerHTML, '');
ui.renderAudit(ac, { stats: { tasks: 1, entries: 1 }, alerts: [], onSelect() {} });
await tick();
assert.equal(ac.querySelectorAll('.num').length, 3, 'renders again after clear');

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

// reply box: what is typed is the store's, a render does not lose it, clearing it clears the box
const acts = { taskId: 'T', key: 'ok', id: 'T:ok', input: false, hint: 'Your answer…',
  buttons: [{ act: 'reply', label: 'Send answer' }, { act: 'reject', label: 'Reject' }] };
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: acts }) }]); await tick();
const ta = c.querySelector('textarea.sb-act-text'); assert.ok(ta); assert.equal(ta.getAttribute('placeholder'), 'Your answer…');
ta.value = 'hello'; ta.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
assert.equal(ui.store.drafts.peek('T:ok'), 'hello');
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: acts, tag: 'x' }) }]); await tick();
assert.equal(c.querySelector('textarea'), ta); assert.equal(ta.value, 'hello');
const bts = [...c.querySelectorAll('.sb-act-btn')];
assert.deepEqual(bts.map(b => [b.dataset.act, b.className.includes('is-primary')]), [['reply', true], ['reject', false]]);
bts[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['act', 'T', 'ok', 'reject']);
ui.store.drafts.delete('T:ok'); await tick(); assert.equal(ta.value, '');
stream([{ key: 's', kind: 'story', model: story({ st: 'you', actions: { ...acts, input: true } }) }]); await tick();
assert.ok(c.querySelector('input.sb-act-text[type=text]'));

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

const cs = box('div');
ui.renderConstraints(cs, { list: [] }); await tick(); assert.equal(cs.textContent, 'No constraints recorded.');
ui.renderConstraints(cs, { list: ['x < y', 'z'] }); await tick(); assert.equal(cs.textContent, '–x < y–z');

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
assert.deepEqual([...cmp.querySelectorAll('.cmp-btn')].map(b => b.dataset.act), ['drop', 'session', 'reply']);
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

// ---- the main timeline's inline quick reply (app/story.js): one box open at a time, Esc, send
const st = box('div'); const inlineSent = []; let sendOk = true;
const data = { placeholder: 'Reply: the next turn reads it…', title: 'Resume the session with this reply', earlier: 2,
  messages: [{ id: 'r1', kind: 'reply', who: 'Chuan', ts: 1000, word: '', text: 'Use one lock', note: 'queued · runs after this turn' },
             { id: 'turn:3', kind: 'turn', who: 'implementer', ts: 1100, word: 'report', text: 'Switched to shard locks', note: '' }] };
const sctx = { openItem() {}, copyText() {}, openFile() {}, fetchDiff() {}, submitItemAction() {}, messagePlanner() {},
  inlineReply: (taskId, key) => ({ ...data, key }), candidates: () => [],
  sendReply: (taskId, key, text) => { inlineSent.push([taskId, key, text]); return Promise.resolve(sendOk); } };
const storyBlock = (key, reply) => ({ key: 'item:' + key, kind: 'story', model: { st: 'done', ready: false, result: false, logic: false, hue: '#000',
  eid: 'item:' + key, tip: '', anchors: [], running: false, mark: '●', stateTip: 'Done', title: 'Item ' + key, role: 'implementer', model: '', tag: '',
  bad: '', meta: '', bodyHtml: '', spec: null, changes: null, actions: null, files: [], thread: { key, label: '2 messages', note: '' }, reply } });
const rb = (key) => ({ taskId: 't1', key, draftKey: 't1:' + key });
const drawStory = async () => {
  ui.renderStream(st, { blocks: [storyBlock('a', rb('a')), storyBlock('b', rb('b')), storyBlock('c', null)], taskId: 't1', emptyHtml: '', ctx: sctx });
  await tick();
};
await drawStory();
const link = (key) => st.querySelector(`[data-eid="item:${key}"] .sb-reply-link`);
assert.ok(link('a') && link('b'), 'an item with a reply model has the link');
assert.equal(st.querySelector('[data-eid="item:c"] .sb-reply-link'), null, 'an item with none has no link');
assert.equal(st.querySelector('.sb-inline'), null, 'nothing is open at first');
link('a').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick();
const inl = () => st.querySelectorAll('.sb-inline');
assert.equal(inl().length, 1); assert.ok(st.querySelector('[data-eid="item:a"] .sb-inline'));
assert.deepEqual([...st.querySelectorAll('.sb-im')].map(e => e.querySelector('.sb-im-who').textContent + '|' + e.querySelector('.sb-im-text').textContent),
  ['Chuan|Use one lock', 'implementer|Switched to shard locks']);
assert.equal(st.querySelector('.sb-im-note').textContent, 'queued · runs after this turn');
assert.match(st.querySelector('.sb-im-more').textContent, /2 earlier messages/);
assert.ok(st.querySelector('.sb-inline .cmp.is-compact'), 'the thread composer in its compact form');
assert.deepEqual([...st.querySelectorAll('.sb-inline .cmp-btn')].map(b => b.dataset.act), ['reply'], 'Reply only: no fresh, session, drop');
assert.equal(st.querySelector('.sb-inline .cmp-quote'), null);
assert.equal(st.querySelector('.sb-inline textarea').placeholder, 'Reply: the next turn reads it…');
// one at a time: opening b closes a's box (its messages stay)
link('b').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick();
assert.equal(st.querySelectorAll('.cmp').length, 1); assert.ok(st.querySelector('[data-eid="item:b"] .cmp'));
assert.ok(st.querySelector('[data-eid="item:a"] .sb-im'), 'a keeps its messages');
// Esc closes without sending; the draft stays
let ta2 = st.querySelector('.cmp textarea');
ta2.value = 'draft text'; ta2.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
ta2.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await tick();
assert.equal(st.querySelectorAll('.cmp').length, 0); assert.equal(inlineSent.length, 0, 'Esc sends nothing');
assert.equal(ui.store.drafts.peek('t1:b'), 'draft text');
// reopen, send with Enter: the request goes to sendReply, the box closes, the draft clears
link('b').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick();
ta2 = st.querySelector('.cmp textarea'); assert.equal(ta2.value, 'draft text');
sendOk = false;
ta2.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); await tick(); await tick();
assert.deepEqual(inlineSent.pop(), ['t1', 'b', 'draft text']); assert.equal(st.querySelectorAll('.cmp').length, 1, 'a refused reply keeps the box open');
sendOk = true;
st.querySelector('.cmp [data-act=reply]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick(); await tick();
assert.deepEqual(inlineSent.pop(), ['t1', 'b', 'draft text']);
assert.equal(st.querySelectorAll('.cmp').length, 0, 'a taken reply closes the box'); assert.equal(ui.store.drafts.peek('t1:b'), '');
assert.ok(st.querySelector('[data-eid="item:b"] .sb-im'), 'its messages stay');
st.querySelector('[data-eid="item:b"] .sb-im-hide').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick();
assert.equal(st.querySelector('[data-eid="item:b"] .sb-inline'), null, 'Hide folds the messages');
ui.renderStream(st, { blocks: [], taskId: 't1', emptyHtml: '', ctx: sctx });

console.log('ALL OK');
process.exit(0);
