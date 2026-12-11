// Task Buddy Workspace (app/buddy-workspace.js): the live strip, turns and their proposal buttons, pending
// questions, the dock, and the ? entries.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div><div id="d"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement', 'KeyboardEvent']) globalThis[k] = dom.window[k];
const posts = [];
let reply = { ok: true, body: { id: 'b2', ts: 20, kind: 'chat', question: 'q2', answer: 'fine' } };
let turns = [{ id: 'b1', ts: 10, kind: 'digest', answer: 'all **green**', proposals: [
  { type: 'dispatch', label: 'fix it', message: 'please fix', refs: ['docs/a.md'] },
  { type: 'todos', title: 'Release', items: [{ id: 'a', text: 'push' }] }] }];
globalThis.fetch = (url, opt) => {
  if (opt) posts.push([url, JSON.parse(opt.body)]);
  return Promise.resolve({ ok: reply.ok, json: () => Promise.resolve(opt ? reply.body : { turns, running: null }) });
};
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI, W = ui.buddy;
const tick = () => new Promise((r) => setTimeout(r, 5));
const [c, d] = ['c', 'd'].map((id) => document.getElementById(id));

let redraws = 0;
const redraw = () => { redraws += 1; };
await W.loadBuddy('p', 't1', redraw);
assert.equal(redraws, 1);
await W.loadBuddy('p', 't1', redraw);
assert.equal(redraws, 1, 'unchanged turns redraw nothing');
const blocks = W.buddyBlocks('t1');
assert.deepEqual(blocks.map((b) => [b.kind, b.ts]), [['buddy', 10]]);

// a digest card and its proposals, each used once
const done = [];
const ctx = { copyText() {}, canDispatch: true, dispatch: (m, refs) => { done.push([m, refs]); return Promise.resolve(true); },
  addTodos: (title, items) => { done.push([title, items.length]); return Promise.resolve(true); } };
const draw = async () => { ui.renderStream(c, { blocks: W.buddyBlocks('t1'), taskId: 't1', ctx, emptyHtml: '' }); await tick(); };
await draw();
assert.match(c.textContent, /总结/);
assert.equal(c.querySelector('strong').textContent, 'green');
c.querySelector('[data-act="dispatch"]').click(); await tick();
c.querySelector('[data-act="todos"]').click(); await tick();
assert.deepEqual(done, [['please fix', ['docs/a.md']], ['Release', 1]]);
assert.ok(c.querySelector('[data-act="dispatch"]').disabled && c.querySelector('[data-act="todos"]').disabled);

// background turns: their badge, finding, edited documents and task proposal; a proposal carried out dismisses
const first = turns;
turns = [
  { id: 'b3', ts: 30, kind: 'inspect', answer: 'drift', finding: { severity: 'problem', title: 'Spec drifts' }, proposals: [
    { type: 'dispatch', label: 'old', message: 'old' },
    { type: 'task', label: 'new task', title: 'Update bar.md', goal: 'as built' }] },
  { id: 'b4', ts: 40, kind: 'doc_sync', answer: 'synced', finding: { severity: 'warn', title: 'Index lags' },
    doc_edits: [{ path: 'docs/design/foo.md', status: 'modified', added: 3, deleted: 1 }] }];
await W.loadBuddy('p', 't9', redraw);
const closed = { id: 't9', run: 'closed', buddy_findings: [{ turn_id: 'b3' }, { turn_id: 'b4' }] };
const settled = [], declared = [];
ctx.dismissFinding = (turn, task) => { settled.push([turn, task]); return Promise.resolve(true); };
ctx.declareTask = (p) => { declared.push(p.title); return Promise.resolve(true); };
const drawT9 = async (state) => { ui.renderStream(c, { blocks: W.buddyBlocks('t9', state), taskId: 't9', ctx, emptyHtml: '' }); await tick(); };
await drawT9(closed);
assert.equal(c.querySelectorAll('.stream > .msg, .stream > .conv-box > .msg').length, 2, 'cards are direct children of the stream');
assert.match(c.textContent, /巡检[\s\S]*文档维护/);
assert.match(c.querySelector('[data-doc]').textContent, /docs\/design\/foo\.md \+3 −1/);
assert.equal(c.querySelector('[data-act="dispatch"]'), null, 'a closed task only offers a new task');
assert.equal(c.querySelectorAll('[data-act="dismiss"]').length, 2);
c.querySelector('[data-act="task"]').click(); await tick();
assert.deepEqual([declared, settled], [['Update bar.md'], [['b3', 't9']]]);
c.querySelectorAll('[data-finding="warn"] [data-act="dismiss"]')[0].click(); await tick();
assert.deepEqual(settled[1], ['b4', 't9']);
await drawT9({ ...closed, buddy_findings: [] });
assert.equal(c.querySelector('[data-act="dismiss"]'), null, 'a settled finding has no button');
assert.equal(c.querySelectorAll('[data-finding]').length, 2);

// the dock's check button
let checks = 0;
ctx.checkBuddy = () => { checks += 1; return Promise.resolve(true); };

// the dock: Enter asks Buddy, even for a closed task; dispatch only where the planner takes messages
turns = first;
await W.loadBuddy('p', 't1', redraw);
const asked = [], dispatched = [], driven = [];
const dock = async (model) => {
  ui.renderBuddyDock(d, { model, draftKey: 'buddy:t1', ctx, onAsk: (t) => { asked.push(t); return true; },
    onDispatch: (a, t) => { dispatched.push([a, t]); return true; }, onDrive: (ch) => driven.push(ch) });
  await tick();
};
const type = async (v) => { const box = d.querySelector('textarea'); box.value = v; box.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick(); };
await dock({ input: false, status: 'Closed', drive: [{ act: 'resume', label: 'Resume', change: { state: 'resume' } }] });
assert.equal(d.querySelector('[data-act="send"]'), null);
d.querySelector('[data-act="resume"]').click();
assert.deepEqual(driven, [{ state: 'resume' }]);
d.querySelector('[data-act="check"]').click(); await tick();
assert.equal(checks, 1);
await type('what happened?');
d.querySelector('textarea').dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); await tick();
assert.deepEqual(asked, ['what happened?']);
ui.store.contexts.set('buddy:t1', [{ key: 'diff:x.py', token: 'diff:x.py', path: 'x.py' }]);
assert.deepEqual(W.targetOf(ui.store.contexts.peek('buddy:t1')), { kind: 'diff', path: 'x.py' });
assert.deepEqual(W.targetOf([{ key: 'impl' }]), { kind: 'item', item: 'impl' });
await dock({ input: true, status: '', drive: [] });
await type('do it');
d.querySelector('[data-act="send"]').click(); await tick();
assert.deepEqual(dispatched, [['send', 'diff:x.py do it']]);

// a question is pending until answered; a failed one goes back into the box
let p = W.askBuddy({ project: 'p', task: 't1', question: 'q2', target: { kind: 'task' }, redraw });
assert.equal(W.buddy.pending.length, 1);
await p;
assert.deepEqual(posts.pop(), ['/api/tasks/buddy', { project: 'p', task: 't1', question: 'q2', target: { kind: 'task' } }]);
assert.deepEqual([W.buddy.pending.length, W.buddy.turns.length], [0, 2]);
await draw();
const cards = c.querySelectorAll('.stream > .msg, .stream > .conv-box > .msg');
assert.equal(cards.length, 3);
assert.match(cards[0].textContent, /all green/);
assert.match(cards[1].textContent, /q2/);
assert.match(cards[2].textContent, /fine/);
reply = { ok: false, body: { error: 'claude failed' } };
await W.askBuddy({ project: 'p', task: 't1', question: 'q3', target: { kind: 'task' }, redraw });
assert.deepEqual([W.buddy.error, ui.store.drafts.peek('buddy:t1')], ['claude failed', 'q3']);

// the live strip comes from the board alone
const task = { id: 't1', items: [{ key: 'impl', title: 'Build' }], changed_files: [{ path: 'a' }, { path: 'b' }],
  runs: [{ item: 'impl', role: 'implementer', active: true, started_at: 100 }],
  turns: [{ entries: [{ action: 'PROGRESS', item: 'impl', timestamp: 110, summary: { title: 'wiring', points: [] } }] }], events: [] };
assert.deepEqual(W.liveRows(task, 160).map((r) => [r.role, r.title, r.steps, r.note, r.secs, r.files]), [['implementer', 'Build', 1, 'wiring', 60, 2]]);

// ? on a card asks Buddy about that item
const { runTools } = await import(S + '/app/blocks.js');
const opened = [];
runTools({ askKey: 'a' }, { askBuddy: (t) => opened.push(t) }).find((t) => t.act === 'ask-buddy').onClick();
assert.deepEqual(opened, [{ kind: 'item', item: 'a' }]);
console.log('BUDDY OK');
process.exit(0);
