// ItemFullCard (docs/design/work-item-ui-unification.md §4.1): one card per item, its `↳` output per state.
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const L = await import(S + '/app/lib/index.js');
const base = JSON.parse(process.env.TASK);
const tick = () => new Promise(r => setTimeout(r, 0));
const c = document.getElementById('c');
const copied = [];
const diffs = [];
const ctx = { openFile() {}, openDiff: (k, p) => diffs.push([k, p]), fileModel: f => f, copyText: t => copied.push(t), retryComment() {}, focusComposer() {} };
const draw = async (task, key) => {
  const it = L.itemByKey(task, key), thread = L.itemThread(task, key);
  ui.renderItemView(c, { task, item: it, thread, composerReason: '', ctx });
  await tick();
  return thread;
};
const T = (task) => c.querySelector('.th-card').textContent;
const q = (sel) => c.querySelector(sel);

// done agent item, one run, no replies: one card, no BRIEF, no gutter, no divider; footer metadata
let th = await draw(base, 'a');
assert.equal(c.querySelectorAll('.th-card').length, 1);
assert.match(q('.th-card .th-title').textContent, /Phase 0/);
assert.match(q('.th-card-decl').textContent, /after init.*template implementer@1/);
assert.ok(!/brief\s*—/i.test(c.textContent), 'no chat-style BRIEF — signature');
assert.match(q('.th-card-in .th-card-eyebrow').textContent, /Brief/);
assert.ok(q('.th-card-head').compareDocumentPosition(q('.th-card-in')) & 4, 'brief follows header');
assert.equal(c.querySelectorAll('.th-gutter').length, 0, 'no chat message for the first run');
assert.equal(q('.th-count'), null, 'no divider at 0 messages');
assert.match(q('.th-card-in').textContent, /Do the first phase\./);
const out = q('.th-card-out.is-done');
assert.match(out.textContent, /Phase 0 is done/);
assert.match(out.querySelector('[data-field="verdict"]').textContent, /pass/);
assert.ok(out.querySelector('.th-card-out-head [data-field="verdict"]'), 'outcome chips sit in the Output header row');
assert.match(out.querySelector('.th-card-out-head .th-card-eyebrow').textContent, /Output/);
const findingsSec = out.querySelector('.th-card-sec[data-field="findings"]');
assert.ok(findingsSec, 'long form field renders as a structured section');
assert.match(findingsSec.querySelector('.rich-h').textContent, /Key findings/);
assert.equal(findingsSec.querySelectorAll('ul > li > ul > li').length, 1, 'nested sub-bullets render inside top-level bullet');
assert.match(out.querySelector('.th-card-foot').textContent, /sonnet-5-5.*1 turn.*\$0\.500.*session sid12345.*next → review/);
assert.equal(out.querySelector('.th-next').getAttribute('href'), '#t1/review');
out.querySelector('.th-copy').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(copied, ['sid123456789']);

// prior attempts fold above the output and are not messages
th = await draw(base, 'retry');
assert.equal(th.messageCount, 0);
assert.equal(c.querySelectorAll('.th-prior').length, 1);
assert.match(q('.th-prior').textContent, /turn 1 · error/);
assert.equal(q('.th-count'), null);
assert.match(q('.th-card-out.is-done').textContent, /Second try worked/);

// blocked, waiting, dropped, running
await draw(base, 'blk');
assert.match(q('.th-card-out.is-blocked').textContent, /Blocked · no benchmark/);
await draw(base, 'wait');
assert.match(q('.th-card-out').textContent, /Waiting for dependencies…/);
await draw(base, 'drop');
assert.match(q('.th-card-out').textContent, /Dropped/);
await draw(base, 'run');
assert.match(q('.th-card-out.is-running').textContent, /working… .*sonnet-5-5.*turn 1/);
await draw(base, 'start');
assert.match(q('.th-card-out').textContent, /Waiting to start…/);

// human items without a form: Waiting for your answer…; old waits_for approval
await draw(base, 'hq');
assert.match(q('.th-card-out.is-waiting').textContent, /Waiting for your answer…/);
assert.match(q('.th-card .sb-who').textContent, /asks you/);
assert.equal(q('.qc'), null);
await draw(base, 'appr');
assert.match(q('.th-card-out.is-waiting').textContent, /Waiting for your approval…/);
// a step with a diff: one button opens it in the Changes tab (openDiff), no raw ref; no diff_ref, no button
{
  const withGit = (git) => ({ ...base, items: base.items.map(i => i.key === 'a' ? { ...i, git } : i) });
  await draw(withGit({ files: [{ path: 'a.py', added: 3, deleted: 1 }, { path: 'b.py', added: 1, deleted: 0 }], added: 4, deleted: 1,
    diff_ref: 'refs/t1/a.diff' }), 'a');
  const b = q('.th-card .th-diff');
  assert.ok(b, 'the card offers the diff');
  assert.match(b.textContent, /2 files.*\+4.*−1/);
  b.click();
  assert.deepEqual(diffs, [['a', undefined]]);
  assert.ok(![...c.querySelectorAll('button')].some(x => /^Open refs\//.test(x.title || '')), 'no raw-ref diff link');
  await draw(withGit({ files: [{ path: 'a.py', added: 3, deleted: 1 }], added: 3, deleted: 1 }), 'a');
  assert.equal(q('.th-diff'), null, 'no diff ref, no Diff control');
}
// an unfinished agent item shows what it still owes; N=0 and done items show no strip
// Note: Field.to_dict() omits default fill="agent" and locked=None, so tests match the real /api/state payload.
{
  const fields = [{ name: 'goal', fill: 'creator', required: true }, { name: 'summary', required: true }, { name: 'refs' },
    { name: 'files', fill: 'creator' }, { name: 'verdict', type: 'choice', options: ['pass', 'fail'], required: true },
    { name: 'pr' }, { name: 'note', fill: 'person' }];
  const withForm = (key, form) => ({ ...base, items: base.items.map(i => i.key === key ? { ...i, form } : i) });
  await draw(withForm('run', { fields, values: {} }), 'run');
  const strip = q('.th-form-schema');
  assert.ok(strip, 'a running item shows the schema strip');
  assert.deepEqual([...strip.querySelectorAll('.th-form-field')].map(e => e.dataset.field), ['verdict', 'pr']);
  assert.match(strip.querySelector('[data-field=verdict]').textContent, /verdict\*.*\(pass\|fail\)/);
  assert.doesNotMatch(strip.querySelector('[data-field=pr]').textContent, /\*/);
  await draw(withForm('run', { fields: fields.slice(0, 4), values: {} }), 'run');
  assert.equal(q('.th-form-schema'), null, 'N=0: no agent fields, no strip');
  await draw(withForm('a', { fields, values: { verdict: 'pass' } }), 'a');
  assert.equal(q('.th-form-schema'), null, 'a done item has no strip');
  assert.ok(q('.th-card-tag[data-field=verdict].is-pass'), 'verdict=pass chip is semantic');
}
console.log('ITEMCARD OK');
process.exit(0);
