// Side Thread (docs/design/sidetask.md): the thread + dock in a real DOM, the ? entries, and Promote.
// Asking calls only /api/tasks/sidetask; only a Promote click reaches the planner or an item.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="v"></div><div id="d"></div><div id="l"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement']) globalThis[k] = dom.window[k];
const calls = [];
globalThis.fetch = (url, opt) => {
  calls.push([url, opt && JSON.parse(opt.body)]);
  return Promise.resolve({ ok: true, json: () => Promise.resolve(url.startsWith('/api/tasks/sidetask?') ? { turns: [] } : { answer: 'A:' + JSON.parse(opt.body).mode, mode: JSON.parse(opt.body).mode }) });
};
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI, side = ui.side;
const tick = () => new Promise(r => setTimeout(r, 5));
const [v, d, l] = ['v', 'd', 'l'].map(id => document.getElementById(id));
const sent = [];
const ctx = { copyText() {}, setMode: m => { side.mode = m; draw(); },
  sendPlanner: t => sent.push(['planner', t]), replyItem: (k, t) => sent.push(['item', k, t]),
  ask: (q, mode) => side.ask({ project: 'p', task: 't1', question: q, mode: mode || side.mode, redraw: draw }) };
const draw = () => ui.renderSide(v, d, { task: 't1', ctx });
const links = () => { ui.renderSideLink(l, { n: side.turns.length, onOpen() {} }); return l.querySelector('.side-link'); };

await side.loadTurns('p', 't1');
assert.equal(links(), null, 'no side records: no timeline link');
side.target = { kind: 'item', item: 'a' };
draw(); await tick();
assert.match(v.textContent, /@a/, 'the pinned Target card names the item');
assert.deepEqual([...d.querySelectorAll('.side-chip')].map(b => b.textContent), ['Explain changes', 'Why this approach?']);
assert.ok(d.querySelector('[data-mode="fast"].is-active'), 'Fast is the default');

d.querySelector('.side-chip').click(); await tick();
const post = calls.find(c => c[0] === '/api/tasks/sidetask' && c[1]);
assert.equal(post[1].mode, 'fast'); assert.equal(post[1].question, 'Explain changes'); assert.deepEqual(post[1].target, side.target);
assert.ok(calls.every(c => !/message|reply/.test(c[0])), 'asking never reaches the planner or an item');
assert.match(v.textContent, /A:fast/);
assert.equal(links().textContent, 'Side · 1 message ›');

// Promote: item target gets all three; the body carries the answer
const btn = (a) => v.querySelector('[data-act="' + a + '"]');
assert.ok(btn('to-item') && btn('retry-deep'));
btn('to-planner').click(); btn('to-item').click();
assert.deepEqual(sent, [['planner', 'A:fast'], ['item', 'a', 'A:fast']]);
btn('retry-deep').click(); await tick();
assert.equal(calls.filter(c => c[1] && c[1].mode === 'deep')[0][1].question, 'Explain changes', 'Retry resends the same question as deep');
assert.match(v.textContent, /A:deep/);
assert.equal(links().textContent, 'Side · 2 messages ›');
assert.equal(v.querySelectorAll('[data-act="retry-deep"]').length, 1, 'a deep answer has no Retry with Deep');

// other targets: no Reply @item, their own chips
side.target = { kind: 'diff', path: 'x.py' }; side.turns.push({ target: side.target, mode: 'fast', question: 'q', answer: 'r' });
draw(); await tick();
assert.equal(v.querySelector('[data-act="to-item"]'), null, 'Reply @item only for an item target');
assert.match(d.textContent, /Explain this diff/);
d.querySelector('[data-mode="deep"]').click(); await tick();
assert.equal(side.mode, 'deep');

// a late answer from another task is dropped
let late; globalThis.fetch = (u) => u.includes('?') ? Promise.resolve({ json: () => Promise.resolve({ turns: [] }) }) : new Promise(r => { late = r; });
side.target = { kind: 'task' };
const pending = side.ask({ project: 'p', task: 't1', question: 'slow', mode: 'fast', redraw() {} });
await side.loadTurns('p', 't2');
late({ ok: true, json: () => Promise.resolve({ answer: 'stale', mode: 'fast' }) }); await pending;
assert.equal(side.turns.length, 0, 'the stale answer is not added to the new task');
assert.equal(side.busy, false);
// A -> B -> A: the first visit's answer must not touch the second visit
const pend2 = side.ask({ project: 'p', task: 't2', question: 'slow2', mode: 'fast', redraw() {} });
await side.loadTurns('p', 't1'); await side.loadTurns('p', 't2');
late({ ok: true, json: () => Promise.resolve({ answer: 'stale2', mode: 'fast' }) }); await pend2;
assert.equal(side.turns.length, 0, 'an answer from an earlier visit of the same task is dropped');

// entries: the ? tool on an item card and on a diff file header
const { runTools } = await import(S + '/app/blocks.js');
const opened = [];
const tool = runTools({ askKey: 'a' }, { openSide: t => opened.push(t) }).find(t => t.act === 'side');
tool.onClick();
assert.deepEqual(opened, [{ kind: 'item', item: 'a' }]);
ui.renderChanges(document.createElement('div'), { data: { files: [] }, items: [], source: '', focus: {}, taskId: 't1', onPick() {}, onSide() {} });
console.log('SIDE OK');
