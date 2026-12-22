// Task Buddy Workspace (app/buddy-workspace.js): the live strip, turns and their proposal buttons, pending
// questions, the dock, and the ? entries.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div><div id="d"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement', 'KeyboardEvent']) globalThis[k] = dom.window[k];
const posts = [];
let reply = { ok: true, body: { id: 'b2', ts: 20, kind: 'chat', question: 'q2', answer: 'fine' } };
let turns = [{ id: 'b1', ts: 10, kind: 'chat', question: 'status?', answer: 'all **green**', proposals: [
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
const done = [], handoffs = [];
const ctx = { copyText() {}, canDispatch: true, dispatch: (m, refs, topic) => { handoffs.push(topic); done.push([m, refs]); return Promise.resolve(true); },
  addTodos: (title, items) => { done.push([title, items.length]); return Promise.resolve(true); } };
const draw = async () => { ui.renderStream(c, { blocks: W.buddyBlocks('t1'), taskId: 't1', ctx, emptyHtml: '' }); await tick(); };
await draw();
assert.match(c.textContent, /status\?/);
assert.equal(c.querySelector('strong').textContent, 'green');
c.querySelector('[data-act="dispatch"]').click(); await tick();
c.querySelector('[data-act="todos"]').click(); await tick();
assert.equal(handoffs[0].conversation_id, 'b1');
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
assert.deepEqual(W.buddyBlocks('t9'), []);
turns = [{ id: 'bg', kind: 'digest', answer: 'hidden' }];
await W.loadBuddy('p', 't9', redraw);
assert.deepEqual(W.buddyBlocks('t9'), []);

// the dock: Enter asks Buddy, even for a closed task; dispatch only where the planner takes messages
turns = first;
await W.loadBuddy('p', 't1', redraw);
const asked = [], dispatched = [], driven = [], topics = [];
const dock = async (model) => {
  ui.renderBuddyDock(d, { model, draftKey: 'buddy:t1', ctx, onAsk: (t, topic) => { topics.push(topic); asked.push(t); return true; },
    onDispatch: (a, t, topic) => { topics.push(topic); dispatched.push([a, t]); return true; }, onDrive: (ch) => driven.push(ch) });
  await tick();
};
const type = async (v) => { const box = d.querySelector('textarea'); box.value = v; box.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick(); };
await dock({ input: false, status: 'Closed', drive: [{ act: 'resume', label: 'Resume', change: { state: 'resume' } }] });
assert.equal(d.querySelector('[data-act="send"]'), null);
d.querySelector('[data-act="resume"]').click();
assert.deepEqual(driven, [{ state: 'resume' }]);
assert.equal(d.querySelector('[data-act="check"]'), null);
await type('what happened?');
d.querySelector('textarea').dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); await tick();
assert.deepEqual(asked, ['what happened?']);
ui.store.contexts.set('buddy:t1', [{ key: 'diff:x.py', token: 'diff:x.py', path: 'x.py' }]);
assert.deepEqual(W.targetOf(ui.store.contexts.peek('buddy:t1')), { kind: 'diff', path: 'x.py' });
assert.deepEqual(W.targetOf([{ key: 'impl' }]), { kind: 'item', item: 'impl' });
await dock({ input: true, status: '', drive: [] });
await type('do it');
d.querySelector('[data-recipient="dispatch"]').click(); await tick();
d.querySelector('[data-act="send"]').click(); await tick();
assert.deepEqual(dispatched, [['send', 'diff:x.py do it']]);

assert.ok(topics[0].conversation_id && topics[1].conversation_id);
assert.equal(topics[0].conversation_id, topics[1].conversation_id);

assert.equal(d.querySelector('[data-recipient="dispatch"]').getAttribute('aria-pressed'), 'true');
// An item consultation only writes to Buddy.
const { render, h } = await import('preact');
const inline = document.createElement('div');
const inlineCtx = { ...ctx, topicContext: () => ({ task: { id: 't1' }, project: 'p', canDispatch: true, redraw }) };
render(h(W.TopicComposer, { ctx: inlineCtx, conversationId: 'wire-topic', anchorItem: 'wire' }), inline);
const submit = async () => {
  const box = inline.querySelector('textarea');
  box.value = 'continue';
  box.dispatchEvent(new Event('input', { bubbles: true }));
  await tick();
  box.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await tick();
};
assert.equal(inline.querySelector('[data-recipient="dispatch"]'), null);
await submit();
assert.deepEqual(posts.pop()[1], { project: 'p', task: 't1', conversation_id: 'wire-topic', anchor_item: 'wire',
  question: 'continue', target: { kind: 'item', item: 'wire' }, fresh: false });
await W.loadBuddy('p', 't1', redraw);

// a question is pending until answered; a failed one goes back into the box
let p = W.askBuddy({ project: 'p', task: 't1', question: 'q2', target: { kind: 'task' }, redraw });
assert.equal(W.buddy.pending.length, 1);
await p;
assert.deepEqual(posts.pop(), ['/api/tasks/buddy', { project: 'p', task: 't1', question: 'q2', target: { kind: 'task' } }]);
assert.deepEqual([W.buddy.pending.length, W.buddy.turns.length], [0, 2]);
await draw();
const cards = c.querySelectorAll('.stream .is-buddy');
assert.equal(cards.length, 2);
assert.match(cards[0].textContent, /all green/);
assert.ok(cards[1].matches('.activity-entry > .msg.is-activity'));
assert.equal(cards[1].previousElementSibling.querySelector('.msg-name').textContent, '你');
assert.equal(cards[1].previousElementSibling.querySelector('.msg-title').textContent, 'q2');
assert.match(cards[1].textContent, /fine/);
reply = { ok: false, body: { error: 'claude failed' } };
await W.askBuddy({ project: 'p', task: 't1', question: 'q3', target: { kind: 'task' }, redraw });
assert.deepEqual([ui.store.notes.peek('buddy:t1'), ui.store.drafts.peek('buddy:t1')], ['claude failed', 'q3']);

// the next-step hint above the composer: nothing without one; [×] dismisses a patrol one on the server
const used = [];
const hctx = { ...ctx, openDiff: (k) => used.push(['diff', k]), focusComposer: () => used.push(['focus']),
  declareTask: (p) => { used.push(['task', p.title]); return Promise.resolve(true); } };
const hinted = async (task) => {
  ui.renderBuddyDock(d, { task, model: null, draftKey: 'buddy:t1', ctx: hctx, onAsk() {}, onDispatch() {}, onDrive() {} });
  await tick();
};
const act = (name) => d.querySelector('[data-act="' + name + '"]');
await hinted({ id: 't1', buddy_hint: null });
assert.equal(d.querySelector('[class^="bd-hint"]'), null);
const patrol = { id: 't1', run: 'running', worktree: true, drained_waiting: true, merge: null, buddy_hint: { source: 'patrol',
  id: 'b9', turn_id: 'b9', text: 'Start Phase B.', doc_edits: [], proposals: [{ type: 'task', label: 'next', title: 'Phase B', goal: 'g' }] } };
await hinted(patrol);
assert.equal(d.querySelectorAll('.bd-hint').length, 1);
assert.ok(d.querySelector('.bd-hint').compareDocumentPosition(d.querySelector('textarea')) & Node.DOCUMENT_POSITION_FOLLOWING);
assert.match(d.querySelector('.bd-hint').textContent, /Start Phase B\./);
act('review-changes').click(); act('task').click(); await tick();
ui.store.drafts.delete('buddy:t1');
act('ask-next').click();
assert.deepEqual(used, [['diff', ''], ['task', 'Phase B'], ['focus']]);
assert.equal(ui.store.drafts.peek('buddy:t1'), '下一步该怎么做？');
reply = { ok: false, body: { error: 'no such turn' } };
act('dismiss-hint').click(); await tick();
assert.ok(d.querySelector('.bd-hint'), 'a refused dismiss brings the hint back');
assert.match(d.querySelector('.bd-hint').textContent, /no such turn/);
posts.length = 0;
reply = { ok: true, body: { status: 'ok', dismissed: true } };
act('dismiss-hint').click(); await tick();
assert.equal(d.querySelector('.bd-hint'), null);
assert.deepEqual(posts, [['/api/tasks/buddy', { project: 'p', task: 't1', action: 'dismiss', turn_id: 'b9' }]]);
// a fallback hint is only folded away here; a new one (another id) shows again
const fallback = (id) => ({ ...patrol, buddy_hint: { source: 'fallback', id, kind: 'merge', text: 'Not merged.', items: [], proposals: [], doc_edits: [] } });
posts.length = 0;
await hinted(fallback('fallback:merge:t1:t1.5'));
assert.ok(act('review-changes'));
assert.equal(act('ask-next'), null);
act('dismiss-hint').click(); await tick();
await hinted(fallback('fallback:merge:t1:t1.5'));
assert.equal(d.querySelector('.bd-hint'), null);
assert.deepEqual(posts, []);
await hinted(fallback('fallback:merge:t1:t1.9'));
assert.ok(d.querySelector('.bd-hint'));
await draw();
assert.doesNotMatch(c.textContent, /Start Phase B|Not merged/);

ui.renderConclusion(d, { task: { ...patrol, timeline_status: {state: 'decision', action: 'item', item: 'bm-ui', reason: '请检查'},
  buddy_hint: {...patrol.buddy_hint, id: 'markdown', text: '**重点**：检查 `ui`'} }, ctx: hctx, draftKey: 'buddy:t1' });
await tick();
assert.equal(d.querySelector('.bd-hint').open, false);
assert.equal(d.querySelector('.bd-hint strong').textContent, '重点');
assert.equal(d.querySelector('.bd-hint code').textContent, 'ui');
assert.equal(act('review-changes'), null);
console.log('BUDDY OK');
process.exit(0);
