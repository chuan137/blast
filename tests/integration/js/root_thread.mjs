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

// Reply & resolve sends at once (dc1a90f): no confirm line, the box text is the note. Reject still
// confirms and waits for Confirm; Cancel takes it back; Reply sends at once.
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
  assert.deepEqual(sent.splice(0), ['resolve'], 'Reply & resolve sends at once, no confirm');
  assert.equal(d.querySelector('.cmp-confirm'), null, 'and shows no confirm line');
  await click('[data-act=reject]');
  assert.deepEqual(sent, [], 'Reject does not write on the first press');
  assert.match(d.querySelector('.cmp-confirm').textContent, /Blocks this item/);
  await click('[data-act=cancel]');
  assert.equal(d.querySelector('.cmp-confirm'), null); assert.deepEqual(sent, []);
  await click('[data-act=reject]'); await click('[data-act=confirm]');
  assert.deepEqual(sent.splice(0), ['reject']); assert.equal(d.querySelector('.cmp-confirm'), null);
  await click('[data-act=reply]');
  assert.deepEqual(sent.splice(0), ['reply'], 'Reply asks nothing');
}
await draw(JSON.parse(process.env.DONE));
// the item carries resolved {how: 'approved', by: 'Chuan'}; the close has a note, so it draws as a message
// with the "approved" tag and the note text
const r = c.querySelector('.is-resolved');
assert.ok(r, 'the resolved close is drawn');
assert.match(r.textContent, /approved/);
assert.match(r.textContent, /Chuan/);
assert.match(r.textContent, /Go with the plain deck\./);
console.log('ROOT OK');
process.exit(0);
