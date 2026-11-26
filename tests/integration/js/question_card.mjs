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
  ui.renderItemView(c, { task, item: it, thread, ctx });
  await tick();
};
const type = async (el, value) => { el.value = value; el.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick(); };

await draw();
const card = c.querySelector('.qc[data-card="q"]');
assert.ok(card, 'an open human item with a form is one card');
assert.equal(card.querySelector('.qc-goal'), null, 'the enclosing card shows the title: no second goal line');
assert.match(c.querySelector('.msg.is-root .msg-title').textContent, /Which port\?/);
assert.ok(card.closest('.is-output.is-open, .msg-out.is-open'), 'the form card is the open item card\'s output');
assert.equal(card.querySelector('.qc-discuss'), null, 'in its own thread there is no Discuss');
assert.match(c.querySelector('.msg-divider').textContent, /^2 replies$/, 'a human item counts items in thread');
assert.deepEqual([...card.querySelectorAll('.qc-f')].map(f => f.dataset.type), ['choice', 'number', 'ref', 'text']);   // the note box is last
const submit = card.querySelector('.qc-submit');

// the agent's proposed conclusion is in the free-text box, marked, and nothing was sent
const summary = card.querySelector('.qc-summary textarea[name="summary"]');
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
assert.deepEqual(sent, [['q', { form: { proto: 'tcp', port: 8080, doc: 'docs/ports.md' }, summary: 'Use 8080.' }]]);

// a pure question has no fields: the note box is the answer, required; the agent's proposal prefills it
const q0 = task.items.find(i => i.key === 'q');
const saved = q0.form.fields;
q0.form.fields = [];
await draw();
sent.length = 0;
const bare = c.querySelector('.qc[data-card="q"]');
assert.ok(bare, 'a zero-field question is a card');
assert.equal(bare.querySelectorAll('.qc-f').length, 1, 'only the note box');
assert.equal(bare.querySelector('textarea[name="summary"]').value, 'Use 8080.', '<resolution> prefills the box');
await type(bare.querySelector('textarea[name="summary"]'), '   ');
assert.ok(bare.querySelector('.qc-submit').disabled, 'an empty answer cannot be submitted');
await type(bare.querySelector('textarea[name="summary"]'), 'Port 9443.');
bare.querySelector('.qc-submit').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
await tick();
assert.deepEqual(sent, [['q', { form: {}, summary: 'Port 9443.' }]]);
// an approval: the note may stay empty, the summary comes from the answer
q0.form.fields = [{ name: 'approved', type: 'choice', label: 'Run it?', options: ['yes', 'no'], required: true, fill: 'person' }];
await draw();
sent.length = 0;
const appr = c.querySelector('.qc[data-card="q"]');
appr.querySelector('input[type=radio][value="yes"]').dispatchEvent(new dom.window.Event('click', { bubbles: true }));
appr.querySelector('input[type=radio][value="yes"]').dispatchEvent(new dom.window.Event('change', { bubbles: true }));
await tick();
await type(c.querySelector('.qc textarea[name="summary"]'), '');
assert.ok(!c.querySelector('.qc-submit').disabled, 'an empty note does not block an approval');
c.querySelector('.qc-submit').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
await tick();
assert.deepEqual(sent, [['q', { form: { approved: 'yes' }, summary: 'approved: yes' }]]);
q0.form.fields = saved;

// once the item is done the interactive form card is gone: its Deliverable renders the full Q&A (questions,
// backgrounds, options + selected state, non-choice answers) and any custom note instead of brief pills
const q = task.items.find(i => i.key === 'q');
q.state = 'done'; q.stored = 'done'; q.result = 'Use 8080.'; q.form.values = { proto: 'udp', port: 8080, doc: 'docs/ports.md' };
await draw();
assert.equal(c.querySelector('.qc'), null, 'no interactive form card on a done item');
const outDone = c.querySelector('.is-output.is-done, .msg-out.is-done');
assert.ok(outDone, 'the output section');
assert.ok(outDone.querySelector('.th-qa'), 'settled form item renders full Q&A block');
assert.equal(outDone.querySelector('.msg-tags'), null, 'no brief FormTags pill fallback');
assert.equal(outDone.querySelectorAll('.th-qa-item').length, 3, 'all 3 person fields render as Q&A items');
assert.equal(outDone.querySelectorAll('.th-qa-item .qc-step').length, 3, 'multi-question items show step numbers');
const protoQa = outDone.querySelector('[data-field="proto"]');
assert.match(protoQa.querySelector('.th-qa-l').textContent, /Protocol|proto/i, 'choice question label renders');
assert.equal(protoQa.querySelectorAll('.th-qa-opt').length, 2, 'all choice options render');
assert.match(protoQa.querySelector('.th-qa-opt.is-picked').textContent, /udp/, 'selected option is highlighted');
assert.match(protoQa.querySelector('.th-qa-opt.is-unpicked').textContent, /tcp/, 'unselected option stays visible');
assert.match(protoQa.querySelector('.qc-rec').textContent, /recommended/, 'recommended badge is preserved');
assert.match(outDone.querySelector('[data-field="port"] .th-qa-ans-v').textContent, /8080/);
assert.match(outDone.querySelector('[data-field="doc"] .th-qa-ans-v').textContent, /docs\/ports\.md/);
assert.match(outDone.querySelector('.th-qa-note').textContent, /Use 8080\./, 'explicit user note renders');
assert.equal(outDone.querySelector('[data-field="summary"]'), null, 'summary is the body, not a field');

// planner bb ask style: choice questions with background, option_notes, custom "Other" answer, and auto-generated
// summary (suppressed so it does not repeat `scope: ...`)
q.form.fields = [
  { name: 'scope', type: 'choice', label: 'Which migration scope?', background: 'Affects `blackboard.jsonl` readers.',
    options: ['Minimal', 'Full'], option_notes: { Minimal: 'Keep legacy shim', Full: 'Rewrite all readers' },
    recommended: 'Minimal', allow_other: true, required: true, fill: 'person' },
  { name: 'target', type: 'choice', label: 'Target branch?', background: 'Where to land the patch.',
    options: ['main', 'release'], recommended: 'main', allow_other: true, required: true, fill: 'person' },
];
q.form.values = { scope: 'Minimal', target: 'feature/v2' };
q.result = 'scope: Minimal';
await draw();
const qa2 = c.querySelector('.is-output.is-done .th-qa');
assert.ok(qa2, 'planner ask Q&A renders');
const scopeQa = qa2.querySelector('[data-field="scope"]');
assert.match(scopeQa.querySelector('.th-qa-l').textContent, /Which migration scope\?/);
assert.match(scopeQa.querySelector('[data-bg="scope"]').textContent, /blackboard\.jsonl/);
assert.match(scopeQa.querySelector('.th-qa-opt.is-picked .qc-note').textContent, /Keep legacy shim/);
assert.match(scopeQa.querySelector('.th-qa-opt.is-unpicked .qc-note').textContent, /Rewrite all readers/);
const targetQa = qa2.querySelector('[data-field="target"]');
assert.match(targetQa.querySelector('.th-qa-opt.is-picked.is-other').textContent, /feature\/v2/);
assert.equal(qa2.querySelector('.th-qa-note'), null, 'auto-generated summary is not duplicated as a Note');
console.log('CARD OK');
process.exit(0);
