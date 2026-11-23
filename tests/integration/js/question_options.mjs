// A structured question on the card: background, clickable options with notes, the recommended mark, an Other
// free-text input, and the submit body carrying the option or the Other text.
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
const draw = async () => { ui.renderItemView(c, { task, item: L.itemByKey(task, 'q'), thread: L.itemThread(task, 'q'), ctx }); await tick(); };
const click = async (el) => { el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick(); };
const type = async (el, v) => { el.value = v; el.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick(); };

await draw();
const card = c.querySelector('.qc[data-card="q"]');
assert.match(card.querySelector('[data-bg="env"]').textContent, /runner inherits os.environ/);
assert.match(card.querySelector('.qc-note').textContent, /keep the shell/);
assert.match(card.querySelector('.qc-rec').textContent, /recommended/);
const radios = [...card.querySelectorAll('input[type=radio]')];
assert.deepEqual(radios.map(r => r.value), ['fill_gaps', 'override', '__other__']);
assert.equal(radios.find(r => r.checked).value, 'fill_gaps', 'the recommended option is preselected');
const other = card.querySelector('input[name="env_other"]');
assert.ok(other, 'an Other free-text input');

// click an option: the body carries it
await click(card.querySelector('input[value="override"]'));
await click(card.querySelector('.qc-submit'));
assert.deepEqual(sent.pop(), ['q', { form: { env: 'override' }, summary: 'env: override' }]);

// Other chosen with no text blocks Submit; the text is then the answer
await click(card.querySelector('input[value="__other__"]'));
assert.ok(card.querySelector('.qc-submit').disabled);
await type(card.querySelector('input[name="env_other"]'), 'per role');
assert.ok(!card.querySelector('.qc-submit').disabled);
await click(card.querySelector('.qc-submit'));
assert.deepEqual(sent.pop(), ['q', { form: { env: 'per role' }, summary: 'env: per role' }]);

// an old card (no background, no allow_other) draws as before: no Other row, no background
task.items[0].form.fields = [{ name: 'env', type: 'choice', label: 'Env?', options: ['x', 'y'], fill: 'person' }];
await draw();
const old = c.querySelector('.qc[data-card="q"]');
assert.equal(old.querySelector('.qc-bg'), null);
assert.equal(old.querySelector('.qc-other'), null);
console.log('OPTIONS OK');
