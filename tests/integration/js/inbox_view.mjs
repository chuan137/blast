// Inbox action rows in the board view, including checklist interactions.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window;
globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
await import(process.env.STATIC + '/app/index.js');
const ui = globalThis.window.blastUI;
const drawInbox = (container, { tasks, now, onOpen, ctx }) => ui.renderBacklog(container, {
  tasks, page: 'inbox', onOpen() {}, inbox: { now, onOpen, ctx },
});
const tick = () => new Promise((r) => setTimeout(r, 0));
const task = (over = {}) => ({ id: 't1', number: 1, title: 'T', tags: [], run: 'draft', blocked: [], waiting_on_person: [], items: [], turns: [], ...over });

test('rows show kind, title, note and wait in activity order; a click hands the row to onOpen', async () => {
  const c = document.getElementById('c');
  const opened = [];
  const tasks = [
    task({ id: 't2', number: 2, blocked: ['b'], items: [{ key: 'b', title: 'Build', state: 'blocked', added_at: 900 }] }),
    task({ id: 't1', waiting_on_person: ['q'], items: [{ key: 'q', title: 'Pick', goal: 'Which?', state: 'open', added_at: 100 }],
      events: [{ seq: 2, action: 'TASK_UPDATED', timestamp: 950 }] }),
  ];
  drawInbox(c, { tasks, now: 1000 + 7200, onOpen: (r) => opened.push(r) });
  await tick();
  const rows = [...c.querySelectorAll('[data-row]')];
  assert.deepEqual(rows.map((r) => r.dataset.kind), ['ask', 'blocked']);
  assert.match(rows[0].textContent, /Pick/);
  assert.match(rows[0].textContent, /Which\?/);
  assert.match(rows[0].querySelector('[data-wait]').textContent, /^\d+h$/);
  rows[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  assert.equal(opened.length, 1);
  assert.equal(opened[0].taskId, 't2');
  assert.equal(opened[0].kind, 'blocked');
});

test('a to-do list is ticked and copied from the row, without opening the task', async () => {
  const c = document.getElementById('c');
  const opened = [], checks = [], copied = [];
  const todo = (name) => ({ name, type: 'boolean', label: 'Do ' + name, fill: 'input', required: true, background: '`run ' + name + '`' });
  const list = (id) => task({ id, waiting_on_person: ['h'], items: [{ key: 'h', title: 'Release', role: 'human', state: 'waiting', stored: 'open',
    form: { fields: [todo('a'), todo('b')], values: { a: true } } }] });
  const ctx = { copyText: (t) => copied.push(t),
    checkItem: (key, patch, taskId) => { checks.push([taskId, key, patch]); return Promise.resolve({ ok: true, refreshed: new Promise(() => {}) }); } };
  drawInbox(c, { tasks: [list('t1'), list('t2')], now: 1, onOpen: (r) => opened.push(r), ctx });
  await tick();
  assert.deepEqual([...c.querySelectorAll('[data-todo]')].map((e) => e.dataset.todo), ['b', 'b'], 'only unticked to-dos, per task');
  const row = c.querySelector('[data-row="t2:ask:h"]');
  row.querySelector('[data-act="copy"]').click();
  row.querySelector('input[name="b"]').click();
  await tick();
  assert.deepEqual(copied, ['run b']);
  assert.deepEqual(checks, [['t2', 'h', { b: true }]]);
  assert.equal(row.querySelector('input[name="b"]').checked, true);
  assert.equal(opened.length, 0);
});

test('a second click waits for the first send, so the last click is what is stored', async () => {
  const c = document.getElementById('c');
  const sent = [], answer = [];
  const box = { name: 'a', type: 'boolean', label: 'Do a', fill: 'input', required: true };
  const tasks = [task({ id: 't9', waiting_on_person: ['h'], items: [{ key: 'h', title: 'Release', role: 'human', state: 'waiting', stored: 'open',
    form: { fields: [box, { ...box, name: 'b' }], values: {} } }] })];
  const ctx = { copyText() {}, checkItem: (key, patch) => { sent.push(patch); return new Promise((done) => answer.push(done)); } };
  const draw = async () => { drawInbox(c, { tasks, now: 1, onOpen() {}, ctx }); await tick(); };
  const input = () => c.querySelector('input[name="a"]');
  await draw();
  input().click(); await draw();
  input().click(); await draw();
  assert.deepEqual(sent, [{ a: true }], 'the untick is held back while the tick is on its way');
  assert.equal(input().checked, false);
  answer[0]({ ok: true }); await tick(); await draw();
  assert.deepEqual(sent, [{ a: true }, { a: false }]);
  assert.equal(input().checked, false, 'the first answer does not take back the later click');
  answer[1]({ ok: false, error: 'refused' }); await tick(); await draw();
  assert.match(c.textContent, /refused/);
});

test('permission card dispatches a scoped decision and expires with its run', async () => {
  const c = document.getElementById('c');
  const decisions = [];
  const events = [{ action: 'POLICY_REQUEST', id: 't1#2', started: 't1#1', item: 'a', role: 'reader',
    digest: 'abc123', resource: 'refs/t2/plan.md', reason: 'Read <b>plan</b>', timestamp: 100 }];
  const draw = () => drawInbox(c, { tasks: [task({ run: 'running', events })], now: 300, onOpen() {},
    ctx: { decidePolicy: async (...args) => decisions.push(args) } });
  draw();
  await tick();
  assert.equal(c.querySelectorAll('[data-policy]').length, 1);
  const card = c.querySelector('[data-col=waiting] [data-policy]');
  assert.ok(card);
  assert.match(card.textContent, /refs\/t2\/plan.md/);
  assert.equal(card.querySelector('b'), null);
  const buttons = card.querySelectorAll('.policy-actions button');
  assert.equal(buttons.length, 3);
  buttons[0].click();
  await tick();
  assert.deepEqual(decisions, [['t1', 't1#2', 'once']]);
  events.push({ action: 'AGENT_FINISHED', started: 't1#1' });
  draw();
  await tick();
  assert.equal(c.querySelector('[data-policy]'), null);
});

test('thread permission controls show errors and retain the recorded choice', async () => {
  const c = document.createElement('div');
  const events = [{ action: 'POLICY_REQUEST', id: 't1#2', task: 't1', started: 't1#1', item: 'a',
    role: 'reader', digest: 'abc123', resource: 'refs/t2/plan.md', reason: 'Confirm scope' }];
  const draw = () => ui.renderStream(c, { taskId: 't1',
    blocks: ui.lib.policyRequests(task({ events })).map(model => ({ kind: 'policy', key: model.id, model })),
    ctx: { decidePolicy: async () => { throw new Error('Already decided'); } } });
  draw();
  c.querySelector('.policy-actions button').click();
  await tick();
  assert.equal(c.querySelector('[role=alert]').textContent, 'Already decided');
  events.push({ action: 'POLICY_DECISION', request: 't1#2', decision: 'deny' });
  draw();
  assert.match(c.textContent, /Denied/);
  assert.equal(c.querySelector('button'), null);
});
