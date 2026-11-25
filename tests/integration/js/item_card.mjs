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
const T = (task) => c.querySelector('.msg.is-root').textContent;
const q = (sel) => c.querySelector(sel);

// done agent item, one run: starter root + 1 reply message in .th-convo; footer metadata on the reply
let th = await draw(base, 'a');
assert.equal(c.querySelectorAll('.msg.is-root').length, 1);
assert.match(q('.msg.is-root .msg-title').textContent, /Phase 0/);
assert.match(q('.msg.is-root .msg-decl').textContent, /after init.*template implementer@1/);
assert.ok(!/brief\s*—/i.test(c.textContent), 'no chat-style BRIEF — signature');
assert.equal(q('.th-card-in .th-card-eyebrow'), null, 'no boxed BRIEF eyebrow: goal renders plain under header');
assert.ok(q('.msg.is-root .msg-head').compareDocumentPosition(q('.th-card-in')) & 4, 'goal body follows header');
assert.equal(c.querySelectorAll('.msg').length, 2, 'starter root + 1 output reply');
assert.equal(th.messageCount, 1, 'done agent output counts as 1 reply');
assert.equal(q('.msg-divider').textContent.trim(), '1 reply');
assert.equal(q('.msg.is-root .msg-out'), null, 'top root holds Header + goal only');
assert.match(q('.th-card-in').textContent, /Do the first phase\./);
const out = q('.th-convo > .msg.is-output.is-done');
assert.ok(out, 'output renders as a reply message in .th-convo');
assert.match(out.textContent, /Phase 0 is done/);
assert.match(out.querySelector('[data-field="verdict"]').textContent, /pass/);
assert.ok(out.querySelector('.msg-head [data-field="verdict"]'), 'outcome chips sit in the Output message header');
const findingsSec = out.querySelector('.th-card-sec[data-field="findings"]');
assert.ok(findingsSec, 'long form field renders as a structured section');
assert.match(findingsSec.querySelector('.rich-h').textContent, /Key findings/);
assert.equal(findingsSec.querySelectorAll('ul > li > ul > li').length, 1, 'nested sub-bullets render inside top-level bullet');
assert.match(out.querySelector('.msg-details').textContent, /sonnet-5-5.*1 turn.*\$0\.500.*session sid12345.*next → review/);
assert.equal(out.querySelector('.th-next').getAttribute('href'), '#t1/review');
out.querySelector('.th-copy').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(copied, ['sid123456789']);

// prior attempts fold above the output reply and are not counted as replies
th = await draw(base, 'retry');
assert.equal(th.messageCount, 1);
assert.equal(c.querySelectorAll('.th-prior').length, 1);
assert.match(q('.th-prior').textContent, /turn 1 · error/);
assert.equal(q('.msg-divider').textContent.trim(), '1 reply');
assert.match(q('.th-convo > .msg.is-output.is-done').textContent, /Second try worked/);

// blocked (1 reply), waiting, dropped, running, start (0 replies: status stays in root)
await draw(base, 'blk');
assert.equal(q('.msg-divider').textContent.trim(), '1 reply');
assert.match(q('.th-convo > .msg.is-output.is-blocked').textContent, /Blocked · no benchmark/);
await draw(base, 'wait');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg-out').textContent, /Waiting for dependencies…/);
await draw(base, 'drop');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg-out').textContent, /Dropped/);
await draw(base, 'run');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg-out.is-running').textContent, /working… .*sonnet-5-5.*turn 1/);
await draw(base, 'start');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg-out').textContent, /Waiting to start…/);

// human items without a form: Waiting for your answer…
await draw(base, 'hq');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg-out.is-waiting').textContent, /Waiting for your answer…/);
assert.match(q('.msg.is-root .msg-chip.is-ask').textContent, /asks you/);
assert.equal(q('.qc'), null);
// a step with a diff: one button opens it in the Changes tab (openDiff), no raw ref; no diff_ref, no button
{
  const withGit = (git) => ({ ...base, items: base.items.map(i => i.key === 'a' ? { ...i, git } : i) });
  await draw(withGit({ files: [{ path: 'a.py', added: 3, deleted: 1 }, { path: 'b.py', added: 1, deleted: 0 }], added: 4, deleted: 1,
    diff_ref: 'refs/t1/a.diff' }), 'a');
  const b = q('.msg.is-output .msg-diff');
  assert.ok(b, 'the card offers the diff');
  assert.match(b.textContent, /2 files.*\+4.*−1/);
  b.click();
  assert.deepEqual(diffs, [['a', undefined]]);
  assert.ok(![...c.querySelectorAll('button')].some(x => /^Open refs\//.test(x.title || '')), 'no raw-ref diff link');
  await draw(withGit({ files: [{ path: 'a.py', added: 3, deleted: 1 }], added: 3, deleted: 1 }), 'a');
  assert.equal(q('.msg-diff'), null, 'no diff ref, no Diff control');
}
// an unfinished agent item shows what it still owes; N=0 and done items show no strip
// Note: Field.to_dict() omits default fill="agent" and locked=None, so tests match the real /api/state payload.
{
  const fields = [{ name: 'files', fill: 'creator' }, { name: 'verdict', type: 'choice', options: ['pass', 'fail'], required: true },
    { name: 'pr' }, { name: 'note', fill: 'person' }];
  const withForm = (key, form) => ({ ...base, items: base.items.map(i => i.key === key ? { ...i, form } : i) });
  await draw(withForm('run', { fields, values: {} }), 'run');
  const strip = q('.th-form-schema');
  assert.ok(strip, 'a running item shows the schema strip');
  assert.deepEqual([...strip.querySelectorAll('.th-form-field')].map(e => e.dataset.field), ['verdict', 'pr']);
  assert.match(strip.querySelector('[data-field=verdict]').textContent, /verdict\*.*\(pass\|fail\)/);
  assert.doesNotMatch(strip.querySelector('[data-field=pr]').textContent, /\*/);
  await draw(withForm('run', { fields: fields.slice(0, 1), values: {} }), 'run');
  assert.equal(q('.th-form-schema'), null, 'N=0: no agent fields, no strip');
  await draw(withForm('a', { fields, values: { verdict: 'pass' } }), 'a');
  assert.equal(q('.th-form-schema'), null, 'a done item has no strip');
  assert.ok(q('.msg-chip[data-field=verdict].is-pass'), 'verdict=pass chip is semantic');
}
// yielded child items and resumed initiator output render as flat chronological `.msg` rows
{
  const opened = [];
  const subCtx = { ...ctx, openItem: (k, o) => opened.push([k, o]), submitItemAction() {}, submitForm: () => Promise.resolve(true) };
  const t = {
    id: 't44', run: 'running', files: [],
    events: [
      { id: 't44#1', seq: 2, timestamp: 1000, kind: 'event', action: 'AGENT_STARTED', item: 'review', role: 'reviewer', author: 'r', session_id: 'sid-r', work: { kind: 'item' } },
      { id: 't44#2', seq: 4, timestamp: 1020, kind: 'event', action: 'AGENT_FINISHED', started: 't44#1', outcome: 'abandoned', session_id: 'sid-r', cost_usd: 0.2, data: { subtype: 'orphaned_run' } },
      { id: 't44#3', seq: 7, timestamp: 1095, kind: 'event', action: 'AGENT_STARTED', item: 'review', role: 'reviewer', author: 'r', session_id: 'sid-r', resumed: true, work: { kind: 'item' } },
      { id: 't44#4', seq: 9, timestamp: 1110, kind: 'event', action: 'AGENT_FINISHED', started: 't44#3', outcome: 'ok', session_id: 'sid-r', cost_usd: 0.5, data: {} },
    ],
    runs: [
      { item: 'review', role: 'reviewer', author: 'r', started: 't44#1', started_at: 1000, finished_at: 1020, outcome: 'abandoned', active: false },
      { item: 'review/verify', role: 'explorer', author: 'e', started: 's2', started_at: 1030, finished_at: 1090, outcome: 'ok', active: false },
      { item: 'review', role: 'reviewer', author: 'r', started: 't44#3', started_at: 1095, finished_at: 1110, outcome: 'ok', active: false },
    ],
    turns: [{ entries: [
      { id: 't44.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'review', title: 'Review cost fix', role: 'reviewer' },
      { id: 't44.2', seq: 3, timestamp: 1018, kind: 'msg', action: 'YIELD', author: 'r', item: 'review', children: ['review/verify'], summary: { title: 'review yields review/verify', points: [] } },
      { id: 't44.3', seq: 5, timestamp: 1025, kind: 'msg', action: 'ITEM', author: 'r', key: 'review/verify', title: 'Rerun t44 tests', role: 'explorer', parent: 'review' },
      { id: 't44.4', seq: 6, timestamp: 1090, kind: 'msg', action: 'REPORT', author: 'e', item: 'review/verify', summary: { title: '1357 pytest passed.', points: [] } },
      { id: 't44.5', seq: 8, timestamp: 1108, kind: 'msg', action: 'REPORT', author: 'r', item: 'review', summary: { title: 'Pass: all checks green.', points: [] } },
      { id: 't44.6', seq: 10, timestamp: 1120, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'review', summary: { title: 'Looks thorough!', points: [] } },
    ] }],
    items: [
      { key: 'review', title: 'Review cost fix', role: 'reviewer', state: 'done', stored: 'done', after: [], parent: null, yields: 1, cost_usd: 0.71,
        form: { fields: [{ name: 'verdict', value: 'pass' }], values: { verdict: 'pass' } } },
      { key: 'review/verify', title: 'Rerun t44 tests', role: 'explorer', state: 'done', stored: 'done', after: [], parent: 'review', yields: 0, cost_usd: 0.21,
        form: { fields: [{ name: 'recommendation', value: 'proceed' }], values: { recommendation: 'proceed' } } },
    ],
  };
  const drawSub = async (key) => {
    const it = L.itemByKey(t, key), thread = L.itemThread(t, key);
    ui.renderItemView(c, { task: t, item: it, thread, composerReason: '', ctx: subCtx });
    await tick();
    return thread;
  };
  const pth = await drawSub('review');
  assert.equal(pth.messageCount, 3, '1 yielded child + 1 resumed output + 1 human reply = 3 replies');
  assert.equal(q('.th-nest'), null, 'parent card does not repeat child list in Nest');
  assert.equal(q('.th-prior'), null, 'a normal YIELD turn is not mislabeled as a failed priorAttempt');
  assert.equal(q('.msg-divider').textContent.trim(), '3 replies');
  const childEl = q('.msg.is-child[data-child="review/verify"]');
  assert.ok(childEl && childEl.querySelector('.msg-gutter'), 'yielded child renders as a flat .msg row');
  assert.match(childEl.querySelector('a.msg-title').textContent, /Rerun t44 tests/);
  assert.match(childEl.querySelector('.msg-text').textContent, /1357 pytest passed/);
  // chronological order: yielded child (seq 5) → resumed reviewer Output (seq 9) → human reply (seq 10)
  const outEl = q('.th-convo > .msg.is-output.is-done');
  assert.ok(outEl && outEl.querySelector('.msg-gutter'), 'Output sits chronologically in .th-convo as a flat .msg row');
  assert.equal(q('.msg.is-root .msg-out'), null, 'top root holds Header + goal only');
  assert.match(outEl.querySelector('.msg-head .msg-name').textContent, /reviewer/, 'Output message shows the role as its speaker');
  assert.match(outEl.querySelector('.msg-head .msg-chip').textContent, /resumed/, 'resumed output connects to yield');
  assert.ok(childEl.compareDocumentPosition(outEl) & 4, 'yielded child appears BEFORE parent Output');
  assert.ok(outEl.compareDocumentPosition(q('.msg.is-reply')) & 4, 'parent Output appears BEFORE post-output human reply');
  childEl.querySelector('a.msg-title').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  assert.deepEqual(opened.pop(), ['review/verify', undefined], 'clicking child title opens its own subthread');
  // child's own detail view keeps its Inside <parent> back-link
  await drawSub('review/verify');
  assert.ok(q('.th-nest'), 'child card keeps Inside <parent> link');
  assert.match(q('.th-nest').textContent, /Inside.*Review cost fix/);
}
console.log('ITEMCARD OK');
process.exit(0);
