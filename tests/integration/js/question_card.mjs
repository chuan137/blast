// The form card of an open `role: human` item in a real DOM: the four field types, the recommended badge, the
// agent's proposed conclusion prefilled (never submitted), validation that disables Submit, the submit body,
// and the submitted read-only state.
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
const tick = () => new Promise(r => setTimeout(r, 0));
const c = document.getElementById('c');
const sent = [];
const ctx = { openFile() {}, fileModel: f => f, copyText() {}, retryComment() {}, focusComposer() {},
  submitForm: (key, body) => { sent.push([key, body]); return Promise.resolve(true); } };
const draw = async () => {
  const it = L.itemByKey(task, 'q'), thread = L.itemThread(task, 'q');
  ui.renderItemView(c, { task, item: it, thread, header: L.itemHeader(task, it, thread), composerReason: '', dockStatus: true, ctx });
  await tick();
};
const type = async (el, value) => { el.value = value; el.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick(); };

await draw();
const card = c.querySelector('.qc[data-card="q"]');
assert.ok(card, 'an open human item with a form is one card');
assert.match(card.querySelector('.qc-goal').textContent, /Which port\?/);
assert.deepEqual([...card.querySelectorAll('.qc-f')].map(f => f.dataset.type), ['text', 'choice', 'number', 'ref']);
const submit = card.querySelector('.qc-submit');

// the agent's proposed conclusion is in the free-text box, marked, and nothing was sent
const summary = card.querySelector('textarea[name="summary"]');
assert.equal(summary.value, 'Use 8080.');
assert.match(card.querySelector('.qc-pre').textContent, /proposed by the agent/);
assert.equal(sent.length, 0);

// a choice: the recommended option is marked and preselected; a required one with no value disables Submit
const radios = [...card.querySelectorAll('input[type=radio]')];
assert.equal(radios.length, 2);
assert.equal(radios.find(r => r.checked).value, 'tcp');
assert.match(card.querySelector('.qc-rec').textContent, /recommended/);
await type(card.querySelector('input[name="port"]'), '');
assert.ok(card.querySelector('.qc-submit').disabled, 'a required number with no value blocks Submit');
assert.match(card.querySelector('[data-field="port"] .qc-err').textContent, /Required/);
await type(card.querySelector('input[name="port"]'), '8080');
assert.ok(!card.querySelector('.qc-submit').disabled);
await type(card.querySelector('input[name="doc"]'), 'docs/ports.md');

card.querySelector('.qc-submit').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
await tick();
assert.deepEqual(sent, [['q', { form: { summary: 'Use 8080.', proto: 'tcp', port: 8080, doc: 'docs/ports.md' }, summary: 'Use 8080.' }]]);

// once the item is done the card is read-only and shows what was filed
const q = task.items.find(i => i.key === 'q');
q.state = 'done'; q.stored = 'done'; q.form.values = { summary: 'Use 8080.', proto: 'udp', port: 8080, doc: 'docs/ports.md' };
await draw();
const done = c.querySelector('.qc.is-submitted');
assert.ok(done && done.querySelector('.qc-done'));
assert.equal(done.querySelector('.qc-submit'), null);
assert.ok([...done.querySelectorAll('input, textarea')].every(e => e.disabled));
assert.equal(done.querySelector('input[type=radio]:checked').value, 'udp');
console.log('CARD OK');
process.exit(0);
