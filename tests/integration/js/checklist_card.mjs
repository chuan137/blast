// Checklist and one-click cards (app/question-card.js, lib/cards.js): modeling boolean / mixed / single-choice
// forms, ticks sent one at a time (optimistic, rolled back on refusal), Copy, and the quick-add line.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const C = await import(S + '/app/lib/cards.js');
const tick = () => new Promise((r) => setTimeout(r, 5));

const box = (name, over = {}) => ({ name, type: 'boolean', label: 'Do ' + name, fill: 'input', required: true, ...over });
const item = (fields, values = {}, key = 'todos') => ({ key, title: 'Release', role: 'human', state: 'waiting', stored: 'open',
  waits_for: 'answer', form: { fields, values } });
const mixed = item([box('push', { background: 'After CI.\n`git push`' }), box('fly', { background: '```sh\nfly deploy\nfly status\n```' }),
  box('note', { required: false }), { name: 'image_tag', type: 'text', label: 'Image tag', fill: 'input', required: true }], { push: true });

// modeling
assert.ok(C.FIELD_TYPES.includes('boolean'));
assert.deepEqual(C.splitCommands('After CI.\n`git push`'), { notes: 'After CI.', cmds: ['git push'] });
assert.deepEqual(C.splitCommands('Run `x` first'), { notes: 'Run `x` first', cmds: [] }, 'inline code in a sentence stays');
let m = C.checklistModel(mixed);
assert.deepEqual(m.rows.map((r) => [r.name, r.checked, r.cmds]), [['push', true, ['git push']], ['fly', false, ['fly deploy\nfly status']], ['note', false, []]]);
assert.deepEqual([m.done, m.total, m.manual, m.extras.map((f) => f.name)], [1, 3, false, ['image_tag']]);
assert.equal(C.checklistModel(mixed, {}, { fly: true }).done, 2, 'a tick in flight counts');
const optional = C.checklistModel(item([box('a', { required: false })], { a: true }));
assert.equal(optional.manual, true);
assert.deepEqual(C.checklistSubmitBody(optional), { form: { a: true }, summary: '1/1 to-dos done: Do a' });
const choice = item([{ name: 'env', type: 'choice', options: ['a', 'b'], recommended: 'a', fill: 'input', required: true }], {}, 'q');
assert.equal(C.isChecklist(choice), false);
assert.equal(C.quickChoice(C.cardModel(choice, '', {})).name, 'env');
assert.equal(C.quickChoice(C.cardModel(item([...choice.form.fields, { name: 'n', type: 'text', fill: 'input' }]), '', {})), null);

// the card
const task = { id: 't1', turns: [], items: [] };
const checks = [], sent = [], copied = [];
let answer = { ok: true, settled: false };
const ctx = { copyText: (t) => copied.push(t), dropItem: () => true, openItem() {},
  submitForm: (key, body) => { sent.push([key, body]); return Promise.resolve(true); },
  checkItem: (key, patch, taskId) => { checks.push([key, patch, taskId]); return Promise.resolve({ ...answer, refreshed: new Promise(() => {}) }); },
  addTodos: (title, todos) => { sent.push(['todos', title, todos]); return Promise.resolve(true); } };
const c = document.getElementById('c');
const draw = async (it) => { ui.renderBuddyPinned(c, { task: { ...task, items: [it] }, threadOf: () => null, filter: 'all', ctx }); await tick(); };
const $ = (s) => c.querySelector(s);

answer = { ok: false, error: 'item is done' };
await draw(mixed);
assert.equal($('[data-progress]').textContent, '1/3');
$('[data-act="copy"]').click();
assert.deepEqual(copied, ['git push']);
$('input[name="fly"]').click(); await tick();
assert.deepEqual(checks.pop(), ['todos', { fly: true }, 't1']);
assert.equal($('input[name="fly"]').checked, false, 'a refused tick is taken back');
assert.match($('.qc-foot').textContent, /item is done/);

// a typed value goes when the box is left
answer = { ok: true, settled: false };
const tag = $('input, textarea[name="image_tag"]') && $('textarea[name="image_tag"]');
tag.value = 'v2';
tag.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
assert.equal(checks.length, 0, 'typing sends nothing');
tag.dispatchEvent(new dom.window.Event('change', { bubbles: true })); await tick();
assert.deepEqual(checks.pop(), ['todos', { image_tag: 'v2' }, 't1']);

// an accepted tick shows at once; settling folds the card
answer = { ok: true, settled: true };
$('input[name="fly"]').click(); await tick();
assert.equal($('input[name="fly"]').checked, true);
assert.equal($('[data-progress]').textContent, '2/3');
assert.ok($('.qc-list.is-settled'));

// one click confirms a single-choice card, the preselected option included
await draw(choice);
assert.equal($('textarea[name="summary"]'), null, 'the note box is folded');
$('input[value="a"]').click(); await tick();
assert.deepEqual(sent.pop(), ['q', { form: { env: 'a' }, summary: 'env: a' }]);

// the quick-add line
const input = $('input[name="todo"]');
input.value = 'write the seed';
input.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
$('.bd-add button').click(); await tick();
assert.deepEqual(sent.pop(), ['todos', '', [{ text: 'write the seed' }]]);

// nothing open, nothing running, nothing said: no box at all
ui.renderBuddyPinned(c, { task, threadOf: () => null, filter: 'all', ctx }); await tick();
assert.equal(c.innerHTML, '');
console.log('CHECKLIST OK');
process.exit(0);
