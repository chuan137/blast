// A thread root that is not a `human` item: the result, the agent's ask as a comment to @you, comments, the Resolved line.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const L = await import(S + '/app/lib/index.js');
const c = document.getElementById('c');
const draw = async (task) => {
  const it = L.itemByKey(task, 'p'), thread = L.itemThread(task, 'p');
  ui.renderItemView(c, { task, item: it, thread, header: L.itemHeader(task, it, thread), composerReason: '', dockStatus: true,
    ctx: { openFile() {}, fileModel: f => f, copyText() {}, retryComment() {}, focusComposer() {} } });
  await new Promise(r => setTimeout(r, 0));
};
await draw(JSON.parse(process.env.OPEN));
const ask = c.querySelector('.th-msg.is-ask');
assert.ok(ask && /@you/.test(ask.textContent) && /Decide the deck's role/.test(ask.textContent), 'the ask is a comment to @you');
assert.ok(c.querySelector('.th-msg.is-comment .th-concl'), 'the agent comment carries its proposed conclusion');
assert.equal(c.querySelector('.th-resolved'), null);
// the crumb names the item: a root's thread has no header and no brief repeating it, only the conversation
assert.equal([...c.querySelectorAll('.th-msg')].filter(e => /Decide the deck's role/.test(e.textContent)).length, 1, 'the ask is drawn once');
assert.equal(c.querySelector('.th-head'), null); assert.equal(c.querySelector('.th-brief'), null);

// Resolve and Reject say what they do and wait for Confirm; Cancel takes it back; Reply sends at once
{
  const open = JSON.parse(process.env.OPEN), it = L.itemByKey(open, 'p');
  const comp = L.composerModel(open, it, L.itemThread(open, 'p'));
  const sent = [];
  const d = document.createElement('div'); document.body.appendChild(d);
  ui.renderComposer(d, { draftKey: 'T:p', buttons: comp.buttons, placeholder: '', onAction: (act) => { sent.push(act); return act === 'reject'; } });
  const tick = () => new Promise(r => setTimeout(r, 0));
  const click = async (sel) => { d.querySelector(sel).dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })); await tick(); };
  await tick();
  assert.equal(d.querySelector('.cmp-confirm'), null);
  await click('[data-act=resolve]');
  assert.deepEqual(sent, [], 'the first press writes nothing');
  assert.match(d.querySelector('.cmp-confirm').textContent, /Approves this result and marks the item done/);
  await click('[data-act=cancel]');
  assert.equal(d.querySelector('.cmp-confirm'), null); assert.deepEqual(sent, []);
  await click('[data-act=resolve]'); await click('[data-act=confirm]');
  assert.deepEqual(sent.splice(0), ['resolve']);
  assert.ok(d.querySelector('.cmp-confirm'), 'a refusal keeps the line up');
  await click('[data-act=reject]');
  assert.match(d.querySelector('.cmp-confirm').textContent, /Blocks this item/);
  await click('[data-act=confirm]');
  assert.deepEqual(sent.splice(0), ['reject']); assert.equal(d.querySelector('.cmp-confirm'), null);
  await click('[data-act=reply]');
  assert.deepEqual(sent.splice(0), ['reply'], 'Reply asks nothing');
}
await draw(JSON.parse(process.env.DONE));
const r = c.querySelector('.th-resolved');
assert.ok(r && /Resolved · approved by Chuan/.test(r.textContent) && /Go with the plain deck\./.test(r.textContent));
console.log('ROOT OK');
process.exit(0);
