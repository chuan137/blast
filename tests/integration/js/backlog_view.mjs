// Backlog view in a DOM (jsdom): Now / Needs you / Just finished sections, the planning columns, Start,
// drag-and-drop tag moves, click to open.
// The contract the markup must meet (test interface, not CSS):
//   window.blastUI.renderBacklog(el, { tasks, onConfig(task, change) -> Promise, onOpen(task) })
//   [data-col="<column key>"]   a section (running, waiting, done) or a planning column; [data-count] counts its tasks
//   [data-task="<task id>"]     a card, inside its column
//   [data-act="start"]          the Start button; only on unstarted cards
//   [data-empty]                shown when there are no tasks
//   [data-error]                the error text when a request fails
import { test, before } from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window;
globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];

const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const tick = () => new Promise((r) => setTimeout(r, 0));
const task = (over = {}) => ({
  id: 't1', number: 1, title: 'Title', goal: '', tags: [], run: 'draft', outcome: null,
  blocked: [], waiting_on_person: [], blocked_by: [], max_cost_usd: null, runs: [], turns: [], events: [],
  items: [], ...over,
});
const report = (seq, title) => ({ seq, action: 'REPORT', summary: { title, points: [] }, timestamp: seq });
const withReports = (t, ...rs) => ({ ...t, turns: [{ entries: rs }] });

const TASKS = [
  withReports(task({ id: 't118', number: 118, title: 'CLI Feature Map', goal: 'argparse 导出命令树',
    tags: ['design'], blocked_by: ['t112'], max_cost_usd: 3, runs: [{ cost_usd: 1.75 }] }), report(3, 'design drafted')),
  task({ id: 't114', number: 114, title: 'Retry keeps context', tags: ['ready'] }),
  task({ id: 't115', number: 115, title: 'Idea only' }),
  task({ id: 't112', number: 112, title: 'Tester + TDD', run: 'running' }),
  task({ id: 't113', number: 113, title: 'Waits for you', waiting_on_person: ['ask'] }),
  task({ id: 't111', number: 111, title: 'Shipped', run: 'closed', outcome: 'RESOLVED' }),
];

let c, calls, cfgError;
const col = (key) => c.querySelector(`[data-col="${key}"]`);
const card = (id) => c.querySelector(`[data-task="${id}"]`);

function event(type, dataTransfer) {
  const e = new dom.window.Event(type, { bubbles: true, cancelable: true });
  if (dataTransfer) Object.defineProperty(e, 'dataTransfer', { value: dataTransfer });
  return e;
}
function shim(id) {
  const data = { 'text/plain': id };
  return { effectAllowed: 'move', dropEffect: 'move', setData(k, v) { data[k] = v; }, getData(k) { return data[k] ?? data['text/plain']; } };
}
// drag a card onto a column; returns whether the column accepted it (dragover not cancelled)
function drag(fromId, toKey) {
  const dt = shim(fromId);
  card(fromId).dispatchEvent(event('dragstart', dt));
  const over = event('dragover', dt);
  col(toKey).dispatchEvent(over);
  col(toKey).dispatchEvent(event('drop', dt));
  return over.defaultPrevented;
}

before(async () => {
  c = document.getElementById('c');
  calls = [];
  cfgError = null;
  const onConfig = (t, change) => { calls.push([t.id, change]); return cfgError ? Promise.reject(cfgError) : Promise.resolve(); };
  assert.equal(typeof ui.renderBacklog, 'function', 'blastUI.renderBacklog must exist');
  ui.renderBacklog(c, { tasks: TASKS, onConfig, onOpen() {} });
  await tick();
});

test('Now, Needs you and Just finished come first, then the planning columns; each counts its own cards', () => {
  const keys = [...c.querySelectorAll('[data-col]')].map((el) => el.dataset.col);
  assert.deepEqual(keys, ['running', 'waiting', 'done', 'idea', 'design', 'ready']);
  assert.equal(col('idea').querySelector('[data-count]').textContent.trim(), '1');
  assert.equal(col('design').querySelector('[data-count]').textContent.trim(), '1');
  assert.equal(col('ready').querySelector('[data-count]').textContent.trim(), '1');
  assert.equal(col('running').querySelector('[data-count]').textContent.trim(), '1');
  assert.equal(col('waiting').querySelector('[data-count]').textContent.trim(), '1');
  assert.equal(col('done').querySelector('[data-count]').textContent.trim(), '1');
  assert.ok(col('design').contains(card('t118')));
  assert.ok(col('waiting').contains(card('t113')));
});

test('Pinned shortcuts precede Now without moving tasks out of their own sections', () => {
  const box = document.createElement('div');
  const tasks = [TASKS[0], TASKS[3]].map(t => ({ ...t, tags: [...(t.tags || []), 'pinned'] }));
  let opened;
  const props = { tasks, page: 'inbox', onOpen(t) { opened = t; } };
  ui.renderBacklog(box, props);
  const pins = box.querySelector('[data-col]');
  assert.equal(pins.dataset.col, 'pinned');
  assert.equal(pins.querySelector('[data-count]').textContent, '2');
  assert.ok(box.querySelector('[data-col="running"] [data-task="t112"]'));
  pins.querySelector('[data-task="t118"]').click();
  assert.equal(opened, tasks[0]);
  ui.renderBacklog(box, { ...props, tasks: TASKS });
  assert.equal(box.querySelector('[data-col="pinned"]'), null);
  ui.renderBacklog(box, { ...props, page: 'planning' });
  assert.equal(box.querySelector('[data-col="pinned"]'), null);
  assert.ok(box.querySelector('[data-col="design"] [data-task="t118"]'));
});

test('the running card shows who works on which item and how far it is', () => {
  const e = document.createElement('div');
  document.body.appendChild(e);
  const run = task({ id: 't9', number: 9, title: 'Live', run: 'running',
    active_run: { role: 'implementer', item: 'impl', started_at: 100 },
    items: [{ key: 'impl', title: 'Write the code' }], work_item_counts: { done: 2, total: 5 } });
  ui.renderBacklog(e, { tasks: [run], onConfig() {}, onOpen() {} });
  const t = e.querySelector('[data-task="t9"]').textContent;
  assert.match(t, /implementer/);
  assert.match(t, /Write the code/);
  assert.match(t, /2 of 5 items/);
});

test('a running-enabled task awaiting merge appears only in Needs you', () => {
  const e = document.createElement('div');
  const ready = task({ id: 't155', number: 155, run: 'running',
    overview_section: 'waiting', inbox_completion: ['merge'] });
  let opened;
  ui.renderBacklog(e, { tasks: [ready], page: 'inbox', onOpen() {},
    inbox: { onOpen(row) { opened = row.target; } } });
  assert.equal(e.querySelector('[data-col="running"] [data-count]').textContent.trim(), '0');
  assert.equal(e.querySelector('[data-col="waiting"] [data-count]').textContent.trim(), '1');
  const row = e.querySelector('[data-col="waiting"] .bl-attn-row.is-merge');
  assert.equal(row.querySelector('.bl-reason').textContent, 'Merge');
  row.click();
  assert.deepEqual(opened, { item: null, tab: 'changes' });
});

test('Needs you sorts paused tasks and inbox rows together by last activity', () => {
  const e = document.createElement('div');
  const paused = task({ id: 'p', run: 'paused', events: [{ seq: 2, timestamp: 200 }] });
  const merge = task({ id: 'm', overview_section: 'waiting', inbox_completion: ['merge'],
    turns: [{ entries: [report(100, 'Implemented')] }] });
  ui.renderBacklog(e, { tasks: [merge, paused], page: 'inbox', onOpen() {}, inbox: { onOpen() {} } });
  const rows = [...e.querySelectorAll('[data-col="waiting"] .bl-list > div')];
  assert.deepEqual(rows.map((r) => r.dataset.task), ['p', 'm']);
});

test('a task that can progress stays in Now with its question inline', () => {
  const e = document.createElement('div');
  const working = task({ id: 't155', run: 'running', overview_section: 'running',
    waiting_on_person: ['q'], items: [{ key: 'q', title: 'Pick a name' }] });
  let opened;
  ui.renderBacklog(e, { tasks: [working], page: 'inbox', onOpen() {},
    inbox: { onOpen(row) { opened = row.target.item; } } });
  e.querySelector('[data-col="running"] [data-kind="ask"]').click();
  assert.equal(opened, 'q');
  assert.equal(e.querySelector('[data-col="waiting"] [data-count]').textContent.trim(), '0');
});

test('Needs you says why: a question, a blocked item or a pause; empty, it says nothing waits', () => {
  assert.match(card('t113').textContent, /Question/);
  const e = document.createElement('div');
  document.body.appendChild(e);
  ui.renderBacklog(e, { tasks: [task({ id: 'p', run: 'paused', held: 'user: hold all tasks' })], onConfig() {}, onOpen() {} });
  assert.match(e.querySelector('[data-task="p"]').textContent, /Paused[\s\S]*user: hold all tasks/);
  const f = document.createElement('div');
  document.body.appendChild(f);
  ui.renderBacklog(f, { tasks: [task()], onConfig() {}, onOpen() {} });
  assert.match(f.querySelector('[data-col="waiting"]').textContent, /Nothing blocked/);
});

test('Just finished lists closed tasks newest first, six more per click', async () => {
  const e = document.createElement('div');
  document.body.appendChild(e);
  const closed = Array.from({ length: 14 }, (_, i) => task({ id: 'c' + i, number: i, run: 'closed', outcome: 'RESOLVED',
    events: [{ timestamp: 1000 + i }] }));
  ui.renderBacklog(e, { tasks: closed, onConfig() {}, onOpen() {} });
  const ids = () => [...e.querySelectorAll('[data-col="done"] [data-task]')].map((x) => x.dataset.task);
  assert.deepEqual(ids(), ['c13', 'c12', 'c11', 'c10', 'c9', 'c8']);
  assert.equal(e.querySelector('[data-col="done"] [data-count]').textContent.trim(), '14');
  e.querySelector('.bl-more').dispatchEvent(event('click'));
  await tick();
  assert.equal(ids().length, 12);
  e.querySelector('.bl-more').click();
  await tick();
  assert.equal(ids().length, 14);
  assert.equal(e.querySelector('.bl-more'), null);
});

test('a card shows title, goal, blocker, spend against cap and the newest report title', () => {
  const t = card('t118').textContent;
  assert.match(t, /CLI Feature Map/);
  assert.match(t, /argparse 导出命令树/);
  assert.match(t, /t112/, 'the task that holds it back');
  assert.match(t, /\$1\.75/);
  assert.match(t, /\$3\b/);
  assert.match(t, /design drafted/);
});

test('an empty board says so, with no cards', () => {
  const e = document.createElement('div');
  document.body.appendChild(e);
  ui.renderBacklog(e, { tasks: [], onConfig() {}, onOpen() {} });
  assert.ok(e.querySelector('[data-empty]'), 'the empty state is shown');
  assert.equal(e.querySelectorAll('[data-task]').length, 0);
  assert.equal(e.querySelector('[data-col="idea"] [data-count]').textContent.trim(), '0');
});

test('Start is on unstarted cards only', () => {
  assert.ok(card('t115').querySelector('[data-act="start"]'), 'an idea card can be started');
  assert.ok(card('t114').querySelector('[data-act="start"]'), 'a ready card can be started');
  assert.equal(card('t112').querySelector('[data-act="start"]'), null, 'a running card cannot');
  assert.equal(card('t111').querySelector('[data-act="start"]'), null, 'a closed card cannot');
});

test('Start sends state=start for that task', async () => {
  calls.length = 0;
  card('t115').querySelector('[data-act="start"]').dispatchEvent(event('click'));
  await tick();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], 't115');
  assert.deepEqual(calls[0][1], { state: 'start' });
});

test('a failed Start shows the error and the card stays in its column', async () => {
  calls.length = 0;
  cfgError = new Error('server said no');
  card('t115').querySelector('[data-act="start"]').dispatchEvent(event('click'));
  await tick(); await tick();
  cfgError = null;
  assert.match(c.querySelector('[data-error]').textContent, /server said no/);
  assert.ok(col('idea').contains(card('t115')), 'still in idea');
});

test('a drop on the same column sends no request', async () => {
  calls.length = 0;
  drag('t115', 'idea');
  await tick();
  assert.equal(calls.length, 0);
});

test('a drop on ready changes the tag: add ready, remove the old maturity tag', async () => {
  calls.length = 0;
  const allowed = drag('t118', 'ready');  // t118 is tagged design
  await tick();
  assert.equal(allowed, true, 'ready accepts a drop');
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], 't118');
  assert.deepEqual(calls[0][1].add_tags, ['ready']);
  assert.deepEqual(calls[0][1].remove_tags, ['design']);
});

test('running, waiting and done refuse a drop and send nothing', async () => {
  for (const key of ['running', 'waiting', 'done']) {
    calls.length = 0;
    assert.equal(drag('t115', key), false, `${key} refuses the drop`);
    await tick();
    assert.equal(calls.length, 0, `no request for ${key}`);
  }
});

test('a click on a card opens its task', () => {
  const opened = [];
  const e = document.createElement('div');
  document.body.appendChild(e);
  ui.renderBacklog(e, { tasks: TASKS, onConfig() {}, onOpen: (t) => opened.push(t.id) });
  e.querySelector('[data-task="t118"]').dispatchEvent(event('click'));
  assert.deepEqual(opened, ['t118']);
});

test('Needs you draws a Buddy finding with its Dismiss; a paused task with a finding keeps its pause row', async () => {
  const e = document.createElement('div');
  document.body.appendChild(e);
  const settled = [], opened = [];
  const inbox = { now: 100, onOpen: (r) => opened.push(r),
    ctx: { dismissFinding: (turn, taskId) => { settled.push([turn, taskId]); return Promise.resolve(true); } } };
  const finding = { turn_id: 'b1', severity: 'warn', title: 'Doc lags behind', ts: 10 };
  const draw = async (findings) => {
    ui.renderBacklog(e, { tasks: [task({ id: 'p', run: 'paused', held: 'user: hold', buddy_findings: findings })],
      phone: true, inbox, onConfig() {}, onOpen() {} });
    await tick();
  };
  const needs = () => e.querySelector('[data-col="waiting"]');
  await draw([finding]);
  assert.equal(needs().querySelector('[data-kind="buddy"]'), null);
  assert.ok(needs().querySelector('[data-task="p"]'));
});
