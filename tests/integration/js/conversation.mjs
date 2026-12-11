// A conversation container on the main thread (docs/design/conversation-containers.md): what it shows
// closed, opened, and when it wants the person. TASK comes from test_conversations_js.py's board.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const L = await import(S + '/app/lib/index.js');
const task = JSON.parse(process.env.TASK);
const tick = () => new Promise((r) => setTimeout(r, 20));
const c = document.getElementById('c');
const calls = [];
const ctx = { openFile() {}, copyText() {}, openDiff() {}, openItem: (k) => calls.push(['open', k]),
  replyConv: (t, id, text) => { calls.push(['reply', t, id, text]); return Promise.resolve(true); } };
const click = (el) => el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
const draw = async (t) => {
  const conv = L.groupConversations(t, L.storyItems(t)).convs[0];
  const members = [{ key: 'm', kind: 'msg', model: { eid: 'inner', speaker: { name: 'planner' }, leadHtml: 'inside' } }];
  ui.renderStream(c, { taskId: 't', blocks: [{ key: 'conv', kind: 'conv', model: L.renderConv(t, conv, members).model }], emptyHtml: '', ctx });
  await tick();
  return c.querySelector('.msg.conv');
};

// running: my words (the message and the answer) and one line of current activity; the thread is closed
let el = await draw(task);
assert.equal(el.dataset.convState, 'running');
assert.equal(el.dataset.convItems, 'ask impl');
assert.equal(el.querySelectorAll('.conv-word').length, 0);
assert.match(el.querySelector('.msg-head').textContent, /planner/i);
assert.equal(el.querySelector('.msg-context').textContent.trim(), 'do it');
assert.ok(el.querySelector('.msg-context + .msg-replies'));
assert.equal(el.querySelectorAll('.msg-replies').length, 1);
assert.match(el.querySelector('.msg-replies').textContent, /implementer working/);
assert.equal(el.querySelector('.msg-embedded'), null);

click(el.querySelector('.msg-replies')); await tick();
el = c.querySelector('.msg.conv');
assert.equal(el.querySelectorAll('.msg-embedded .conv-word').length, 2);
assert.match(el.querySelector('.msg-embedded .msg').textContent, /inside/);
const input = el.querySelector('.conv-reply input');
input.value = 'and also'; input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
el.querySelector('.conv-reply').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true })); await tick();
assert.deepEqual(calls.pop(), ['reply', 't1', el.dataset.eid.slice('conv:'.length), 'and also']);

// a question waiting for the person highlights the container and links to it
const asking = JSON.parse(JSON.stringify(task));
Object.assign(asking.items.find((i) => i.key === 'ask'), { state: 'waiting', waits_for: 'answer' });
el = await draw(asking);
assert.ok(el.classList.contains('st-you'));
click(el.querySelector('.conv-need'));
assert.deepEqual(calls.pop(), ['open', 'ask']);

// done: the result, no activity line
const done = JSON.parse(JSON.stringify(task));
done.runs.forEach((r) => { r.active = false; r.finished_at = r.started_at + 1; });
done.items.find((i) => i.key === 'impl').state = 'done';
el = await draw(done);
assert.equal(el.dataset.convState, 'done');
assert.equal(el.querySelector('.conv-now'), null);
assert.match(el.querySelector('.conv-result').textContent, /planner done/);
// a card with no members of its own still opens, and its reply goes back to it
const pair = JSON.parse(process.env.PAIR);
const first = L.groupConversations(pair, L.storyItems(pair)).convs[0];
assert.equal(first.id, process.env.FIRST);
const drawFirst = async () => {
  ui.renderStream(c, { taskId: 'p', blocks: [{ key: 'first', kind: 'conv', ...L.renderConv(pair, first, []) }], emptyHtml: '', ctx });
  await tick();
  return c.querySelector('.msg.conv');
};
el = await drawFirst();
assert.ok(el.classList.contains('is-item'));
assert.equal(el.querySelector('.msg-replies'), null);
click(el); await tick();
assert.deepEqual(calls.pop(), ['open', 'planner']);
assert.equal(el.querySelector('.msg-embedded'), null);
console.log('CONVERSATION OK');
process.exit(0);
