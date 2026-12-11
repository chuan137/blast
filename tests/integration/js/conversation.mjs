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
console.log('CONVERSATION OK');
