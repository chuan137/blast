// The 📎 of a file ref field (app/question-card.js): upload, fill the path, keep what was there on failure; a
// checklist saves the new path and never the old one for picking a file.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const tick = () => new Promise((r) => setTimeout(r, 5));

const ref = (name, over = {}) => ({ name, type: 'ref', label: name, fill: 'input', required: false, ...over });
const item = (key, fields, values = {}) => ({ key, title: key, role: 'human', state: 'waiting', stored: 'open',
  waits_for: 'answer', form: { fields, values } });

const sent = [], checks = [], uploads = [];
let finish;
const ctx = { copyText() {}, dropItem: () => true, openItem() {},
  submitForm: (key, body) => { sent.push([key, body]); return Promise.resolve(true); },
  checkItem: (key, patch) => { checks.push(patch); return Promise.resolve({ ok: true, settled: false, refreshed: new Promise(() => {}) }); },
  uploadRef: (taskId, file) => { uploads.push([taskId, file.name]); return new Promise((r) => { finish = r; }); } };
const task = { id: 't1', turns: [], items: [] };
const c = document.getElementById('c');
const draw = async (it) => { ui.renderStream(c, { taskId: task.id, blocks: [{ key: it.key, kind: 'story', model: { card: { task, item: it } } }], ctx }); await tick(); };
const $ = (s) => c.querySelector(s);
const box = (name) => $(`input[name="${name}"]`);
const button = (name) => $(`[data-field="${name}"] [data-act="attach"]`);
const fire = (el, type) => el.dispatchEvent(new dom.window.Event(type, { bubbles: true }));
const type = async (name, v) => { box(name).value = v; fire(box(name), 'input'); await tick(); };
const pick = async (name, file = 'a.png') => {
  const input = $(`[data-field="${name}"] input[type="file"]`);
  Object.defineProperty(input, 'files', { configurable: true, value: [new dom.window.File(['x'], file)] });
  fire(input, 'change'); await tick();
};
const done = async (r) => { finish(r); await tick(); await tick(); };

// only a file ref (no kind, or kind file) has the button
await draw(item('q', [ref('one'), ref('many', { kind: 'file', multi: true }), ref('task', { kind: 'task' }), ref('pr', { kind: 'pr' })],
  { one: 'old.md', many: ['x.md'] }));
assert.ok(button('one').getAttribute('aria-label'));
assert.ok(button('many'));
assert.equal(button('task'), null);
assert.equal(button('pr'), null);
let opened = 0;
$('[data-field="one"] input[type="file"]').click = () => opened++;
button('one').click();
assert.equal(opened, 1, 'the button opens the file picker');

// while it uploads: the button and Submit are off
await pick('one');
assert.deepEqual(uploads.pop(), ['t1', 'a.png']);
assert.equal(button('one').disabled, true);
assert.equal($('.qc-submit').disabled, true);
await done({ path: 'refs/t1/a.png' });
assert.equal(box('one').value, 'refs/t1/a.png', 'a single field takes the new path');
assert.equal($('.qc-submit').disabled, false);

// a failure shows the server's words and leaves the value; the same file can be picked again
await pick('one');
await done({ error: 'too big' });
assert.equal(box('one').value, 'refs/t1/a.png');
assert.match($('[data-field="one"] .qc-err').textContent, /too big/);
await pick('one');
assert.equal(uploads.length, 2);
assert.equal($('[data-field="one"] .qc-err'), null);
await done({ path: 'refs/t1/a-2.png' });

// multi appends to what is in the box when the upload ends
await pick('many', 'b.png');
await type('many', 'x.md, typed.md');
await done({ path: 'refs/t1/b.png' });
assert.equal(box('many').value, 'x.md, typed.md, refs/t1/b.png');
$('.qc-submit').click(); await tick();
assert.deepEqual(sent.pop()[1].form, { one: 'refs/t1/a-2.png', many: ['x.md', 'typed.md', 'refs/t1/b.png'] });

// checklist: picking a file sends nothing; the new path is saved once it is there
await draw(item('todos', [{ name: 'ok', type: 'boolean', label: 'ok', fill: 'input', required: true }, ref('shot'), ref('logs', { multi: true })],
  { logs: ['x.md'] }));
await type('shot', 'old.png');
await pick('shot');
assert.deepEqual(checks, [], 'the old value is not sent');
assert.equal($('input[name="ok"]').disabled, true, 'no tick can settle the card meanwhile');
fire(box('shot'), 'change'); await tick();
assert.deepEqual(checks, []);
await done({ path: 'refs/t1/c.png' });
assert.deepEqual(checks.splice(0), [{ shot: 'refs/t1/c.png' }]);
assert.equal($('input[name="ok"]').disabled, false);

await pick('logs');
await done({ path: 'refs/t1/d.png' });
assert.deepEqual(checks.splice(0), [{ logs: ['x.md', 'refs/t1/d.png'] }]);

// a failed upload still saves what the person had typed
await type('shot', 'typed.png');
await pick('shot');
await done({ error: 'no' });
assert.deepEqual(checks.splice(0), [{ shot: 'typed.png' }]);

console.log('ATTACHMENT CARD OK');
process.exit(0);
