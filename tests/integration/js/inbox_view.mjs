// "Waiting for you" view in a DOM (jsdom): rows with kind label, title, note, wait; click opens; empty state.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window;
globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
await import(process.env.STATIC + '/app/index.js');
const ui = globalThis.window.blastUI;
const tick = () => new Promise((r) => setTimeout(r, 0));
const task = (over = {}) => ({ id: 't1', number: 1, title: 'T', tags: [], run: 'draft', blocked: [], waiting_on_person: [], items: [], turns: [], ...over });

test('rows show kind, title, note and wait, oldest first; a click hands the row to onOpen', async () => {
  const c = document.getElementById('c');
  const opened = [];
  const tasks = [
    task({ id: 't2', number: 2, blocked: ['b'], items: [{ key: 'b', title: 'Build', state: 'blocked', added_at: 900 }] }),
    task({ id: 't1', waiting_on_person: ['q'], items: [{ key: 'q', title: 'Pick', goal: 'Which?', state: 'open', added_at: 100 }] }),
  ];
  ui.renderInbox(c, { tasks, now: 1000 + 7200, onOpen: (r) => opened.push(r) });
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

test('with nothing to do the empty state shows', async () => {
  const c = document.getElementById('c');
  ui.renderInbox(c, { tasks: [task()], now: 1, onOpen() {} });
  await tick();
  assert.ok(c.querySelector('[data-empty]'));
  assert.equal(c.querySelectorAll('[data-row]').length, 0);
});
