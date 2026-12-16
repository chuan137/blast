import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const L = await import(S + '/app/lib/index.js');
const task = { id: 't1', run: 'running', items: [
  { key: 'planner@1', role: 'planner', state: 'done', headline: 'Check the plan', added_id: 'r1', added_at: 11,
    added_by: 'human', why: { kind: 'message' } },
  { key: 'planner@2', role: 'planner', state: 'waiting', queued: true, headline: 'Check the tests', added_id: 'r3', added_at: 13,
    added_by: 'Alex', why: { kind: 'message', via: 'Buddy', reply_to: 'r2' } },
], turns: [{ entries: [
  { id: 'r1', action: 'ITEM', key: 'planner@1', timestamp: 11 },
  { id: 'r2', action: 'REPORT', item: 'planner@1', timestamp: 12, summary: { title: 'Plan ready' } },
  { id: 'r3', action: 'ITEM', key: 'planner@2', timestamp: 13 },
] }] };
const c = document.getElementById('c');
const calls = [];
const ctx = { openItem: (key, opts) => calls.push([key, opts]) };
const draw = async () => {
  const blocks = L.storyItems(task).past.map(x => ({ key: x.it.key, ...L.renderStoryBlock(task, x) }));
  ui.renderStream(c, { taskId: task.id, blocks, emptyHtml: '', ctx });
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(c.querySelectorAll('.stream > .msg').length, 2);
};
await draw();
const card = key => c.querySelector('[data-eid="item:' + key + '"]');
assert.match(card('planner@1').textContent, /Plan ready/);
assert.match(card('planner@1').textContent, /Check the plan/);
assert.match(card('planner@1').textContent, /You/);
assert.match(card('planner@2').textContent, /queued/);
assert.match(card('planner@2').textContent, /Alex via Buddy/);
card('planner@2').querySelector('.msg-source button').click();
assert.deepEqual(calls, [['planner@1', { replyTo: 'r2' }]]);
task.items[1].state = 'blocked';
task.items[1].queued = false;
task.turns[0].entries.push({ id: 'r4', action: 'BLOCKED', item: 'planner@2', timestamp: 14, summary: { title: 'Test failure' } });
await draw();
assert.match(card('planner@2').textContent, /Test failure/);
assert.doesNotMatch(card('planner@1').textContent, /Test failure/);

// Task-aware rendering folds replies without losing entry navigation or run details.
const sent = [];
const renderTopics = () => {
  const blocks = L.storyItems(task).past.filter(x => x.it).map(x => ({ key: x.it.key, ...L.renderStoryBlock(task, x) }));
  blocks.push({ kind: 'buddy', key: 'b1', model: { key: 'b1', turn: { id: 'b1', ts: 12.5, conversation_id: 'r1',
    question: 'What failed?', answer: 'The tests' } } });
  ui.renderStream(c, { taskId: task.id, task, blocks, emptyHtml: '', ctx: { ...ctx,
    dispatch: async (text, refs, topic) => { sent.push({ text, topic }); return true; },
    topicContext: () => ({ task, project: 'demo', canDispatch: true }) } });
};
renderTopics();
assert.equal(c.querySelectorAll('.discussion-topic').length, 1);
assert.deepEqual([...c.querySelectorAll('.topic-turns .msg')].map(e => e.dataset.eid),
  ['item:planner@1', 'buddy:b1', 'item:planner@2']);
assert.ok(c.querySelector('#entry-r2'));
assert.equal(c.querySelector('[data-recipient=planner]').getAttribute('aria-pressed'), 'true');

const entries = task.turns[0].entries;
function wake(n, why) {
  const key = 'planner@' + n;
  task.items.push({ key, role: 'planner', state: 'done', headline: 'Plan', added_id: 'p' + n, added_at: 20 + n, why });
  entries.push({ id: 'p' + n, action: 'ITEM', key, timestamp: 20 + n });
}
wake(3, { kind: 'drained' });
wake(4, { kind: 'guidance', guides: [{ key: 'wire-guide', parent: 'wire' }] });
wake(5, { kind: 'stuck', blocked: [{ key: 'wire' }] });
wake(6, { kind: 'message', reply_to: 'p5' });
entries.push({ id: 'r7', action: 'REPORT', item: 'wire', timestamp: 27 });
wake(7, { kind: 'stuck', blocked: [{ key: 'wire' }] });
wake(8, { kind: 'message', conversation_id: 'new' });
task.items.push({ key: 'wire', role: 'worker', state: 'done', headline: 'Wire it', added_id: 'worker' });
renderTopics();
assert.equal(c.querySelector('[data-topic=p3]').open, false);
assert.equal(c.querySelectorAll('[data-about=wire] [data-topic=p4] .msg').length, 3);
assert.equal(c.querySelectorAll('[data-topic=p4]').length, 1);
assert.ok(c.querySelector('[data-about=wire] [data-topic=p7]'));
assert.ok(c.querySelector('.stream > [data-topic=new]'));

const issue = c.querySelector('[data-topic=p4]');
const box = issue.querySelector('textarea');
box.value = 'Already changed';
box.dispatchEvent(new Event('input', { bubbles: true }));
await new Promise(resolve => setTimeout(resolve, 20));
issue.querySelector('[data-act=send]').click();
await new Promise(resolve => setTimeout(resolve, 20));
assert.deepEqual(sent, [{ text: 'Already changed', topic: {
  conversation_id: 'p4', anchor_item: 'wire', reply_to: 'p6', fresh: false,
} }]);
assert.equal(calls.length, 1, 'inline reply leaves the current view intact');
console.log('CONVERSATION OK');
