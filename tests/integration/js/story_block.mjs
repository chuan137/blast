// The main timeline's StoryBlock for every item (docs/design/work-item-ui-unification.md §3, §6 criteria 1, 3, 4, 5):
// a clickable title, the inline HumanCard of an open form item ([Submit] / [Discuss]), the `↳` answer of a done one.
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
const calls = [];
const ctx = { openFile() {}, copyText() {}, openDiff: (k, p) => calls.push(['diff', k, p]), submitItemAction() {},
  openItem: (k, o) => calls.push(['open', k, o]), submitForm: (k, b) => { calls.push(['submit', k, b]); return Promise.resolve(true); } };
const model = (t, key) => {
  const it = L.itemByKey(t, key);
  const b = L.storyItems(t);
  const blk = b.past.concat(b.future).filter(x => x.kind === 'block' && x.it.key === key)[0]
    || Object.values(b.nested).flat().filter(x => x.it.key === key)[0];
  return L.renderStoryBlock(t, blk).model;
};
const draw = async (t, key) => {
  ui.renderStream(c, { taskId: 't', blocks: [{ key, kind: 'story', model: model(t, key) }], emptyHtml: '', ctx });
  await tick();
  return c.querySelector('.sb');
};
const click = (el) => el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));

// criterion 3: an open human item with a form is one inline card in the story block
let sb = await draw(task, 'q');
assert.match(sb.querySelector('.sb-asker').textContent, /asks you/);
assert.match(sb.querySelector('.sb-title').textContent, /Which port\?/);
const card = sb.querySelector('.qc[data-card="q"]');
assert.ok(card, 'the form card is drawn on the main timeline');
assert.equal(card.querySelector('.qc-goal'), null, 'no duplicate goal line');
assert.ok(card.querySelector('.qc-foot .qc-submit') && card.querySelector('.qc-foot .qc-discuss'), '[Submit] and [Discuss]');
assert.match(sb.querySelector('.sb-thread-link').textContent, /2 in thread/, 'the thread link uses itemThread.messageCount');
assert.equal(model(task, 'q').thread.label, '2 in thread');
assert.equal(L.itemThread(task, 'q').messageCount, 2);

// the title opens the item's thread
click(sb.querySelector('.sb-title'));
assert.deepEqual(calls.pop(), ['open', 'q', undefined]);
// [Discuss] opens the thread and focuses its composer
click(card.querySelector('.qc-discuss'));
assert.deepEqual(calls.pop(), ['open', 'q', { focus: true }]);
// [Submit] goes through the shared ctx.submitForm
const num = card.querySelector('input[name="port"]');
num.value = '8080'; num.dispatchEvent(new dom.window.Event('input', { bubbles: true })); await tick();
click(c.querySelector('.qc-submit')); await tick();
assert.equal(calls.length, 1);
assert.equal(calls[0][0], 'submit'); assert.equal(calls[0][1], 'q');
assert.equal(calls[0][2].form.port, 8080); assert.equal(calls[0][2].summary, 'Use 8080.');
calls.length = 0;

// answered (REPORT): the card collapses to `✓ <asker> asked` + `↳ answer`
const done = JSON.parse(JSON.stringify(task));
const di = done.items.find(i => i.key === 'q');
di.state = 'done'; di.stored = 'done'; di.waits_for = null;
done.turns[0].entries.push({ id: 't1.9', seq: 9, timestamp: 1100, kind: 'msg', action: 'REPORT', author: 'human', item: 'q', summary: 'Use 8080 over tcp.' });
sb = await draw(done, 'q');
assert.equal(sb.querySelector('.qc'), null, 'no form once answered');
assert.match(sb.querySelector('.sb-asker').textContent, /asked/);
assert.equal(sb.querySelector('.sb-mark').textContent, '✓');
assert.match(sb.querySelector('.sb-out').textContent, /Use 8080 over tcp/);

// criterion 4: no form, open: the text after the title and a Reply link; answered the old way (HUMAN_REPLY / RESOLVE): `↳ answer`
const plain = { id: 't1', status: 'EXPLORING', files: [], events: [],
  turns: [{ entries: [{ id: 't1.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'ITEM', author: 'claude-planner', key: 'p', title: 'Drop the shim?', role: 'human' }] }],
  items: [{ key: 'p', title: 'Drop the shim?', role: 'human', state: 'waiting', stored: 'open', waits_for: 'answer', by: 'planner@init', after: [], ask: null, resolved: null,
    attempts: 0, turns: 0, cost_usd: 0, parent: null, next: null, yields: 0,
    form: { fields: [], values: {} } },
    { key: 'planner@init', title: 'Plan', role: 'planner', state: 'done', after: [] }] };
sb = await draw(plain, 'p');
assert.equal(sb.querySelector('.qc'), null, 'no card without a form');
assert.match(sb.querySelector('.sb-asker').textContent, /planner asks you/);
assert.match(sb.querySelector('.sb-thread-link').textContent, /Reply/);
click(sb.querySelector('.sb-thread-link'));
assert.deepEqual(calls.pop(), ['open', 'p', { focus: true }]);
const legacy = JSON.parse(JSON.stringify(plain));
legacy.items[0].state = 'done'; legacy.items[0].stored = 'done'; legacy.items[0].waits_for = null;
legacy.turns[0].entries.push({ id: 't1.2', seq: 2, timestamp: 1010, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'p', text: 'Yes, drop it.' });
sb = await draw(legacy, 'p');
assert.match(sb.querySelector('.sb-out').textContent, /Yes, drop it/);
assert.match(sb.querySelector('.sb-asker').textContent, /planner asked/);

// the asker falls back to the item's parent
const viaParent = JSON.parse(JSON.stringify(plain));
delete viaParent.items[0].by; viaParent.items[0].parent = 'planner@init';
assert.equal(L.askerOf(viaParent, viaParent.items[0]).role, 'planner');
assert.equal(L.askerOf(viaParent, { key: 'x' }).role, '');
// a step's diff on the main timeline is one button into the Changes tab; no diff ref, no button; no inline diff
const withDiff = JSON.parse(JSON.stringify(legacy));
withDiff.items[0].git = { files: [{ path: 'a.py', added: 2, deleted: 1 }], added: 2, deleted: 1, diff_ref: 'refs/t/p.diff' };
sb = await draw(withDiff, 'p');
assert.match(sb.querySelector('.sb-diff').textContent, /1 file.*\+2.*−1/);
assert.equal(sb.querySelector('details:not(.sb-spec)'), null, 'no inline diff block');
click(sb.querySelector('.sb-diff'));
assert.deepEqual(calls.pop(), ['diff', 'p', undefined]);
delete withDiff.items[0].git.diff_ref;
sb = await draw(withDiff, 'p');
assert.equal(sb.querySelector('.sb-diff'), null);
// a done worker's filled form: chips for short values, one fold for long text; nothing when there is none
{
  const t2 = JSON.parse(JSON.stringify(withDiff));
  const it = t2.items.find(i => i.key === 'p');
  const setForm = (values, fields = []) => { it.form = { fields, values }; };
  setForm({ goal: 'g', summary: 's', verdict: 'fail', recommendation: 'stop', changed_mind: 'no', locked_in: 'x', findings: '- **[PASS] 16 MB cap** — `calc.py:12`.\n\n| a | b |\n|---|---|\n| 1 | 2 |', note: '' },
    [{ name: 'locked_in', fill: 'creator' }]);
  sb = await draw(t2, 'p');
  const chips = [...sb.querySelectorAll('.sb-form-chips .sb-chip')];
  assert.deepEqual(chips.map(e => e.dataset.field), ['verdict', 'recommendation', 'changed_mind']);
  assert.ok(chips[0].classList.contains('is-fail') && chips[1].classList.contains('is-warn') && !chips[2].className.match(/is-(pass|fail|warn)/));
  const fold = sb.querySelector('details.sb-form-fold');
  assert.ok(fold && !fold.open, 'long text is folded');
  assert.match(fold.querySelector('summary').textContent, /findings — \[PASS\] 16 MB cap — calc\.py:12\./);
  assert.doesNotMatch(fold.querySelector('summary').textContent, /\*\*|`/);
  assert.equal(fold.querySelector('.sb-form-k'), null, 'single-field fold omits redundant inner label');
  assert.ok(fold.querySelector('[data-field=findings] table'), 'rich text renders tables');
  setForm({ verdict: 'pass' });
  sb = await draw(t2, 'p');
  assert.ok(sb.querySelector('.sb-chip.is-pass') && !sb.querySelector('.sb-form-fold'));
  setForm({ goal: 'g', summary: 's' });
  sb = await draw(t2, 'p');
  assert.equal(sb.querySelector('.sb-form'), null, 'N=0: nothing extra');
}
// yielded child items live in their parent's subthread (not top-level); open human / blocked descendants embed inside the parent
{
  const ytask = {
    id: 't44', status: 'EXPLORING', files: [], events: [],
    runs: [
      { item: 'review', role: 'reviewer', author: 'r', started: 's1', started_at: 1000, finished_at: 1020, outcome: 'ok', active: false },
      { item: 'review/verify', role: 'explorer', author: 'e', started: 's2', started_at: 1030, finished_at: 0, outcome: '', active: true },
    ],
    turns: [{ entries: [
      { id: 't44.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'review', title: 'Review fix', role: 'reviewer' },
      { id: 't44.2', seq: 2, timestamp: 1025, kind: 'msg', action: 'YIELD', author: 'r', item: 'review', children: ['review/verify'] },
      { id: 't44.3', seq: 3, timestamp: 1026, kind: 'msg', action: 'ITEM', author: 'r', key: 'review/verify', title: 'Rerun tests', role: 'explorer', parent: 'review' },
      { id: 't44.4', seq: 4, timestamp: 1040, kind: 'msg', action: 'ITEM', author: 'e', key: 'review/verify/ask', title: 'Use port 8080?', role: 'human', parent: 'review/verify' },
    ] }],
    items: [
      { key: 'review', title: 'Review fix', role: 'reviewer', state: 'waiting', stored: 'open', after: [], parent: null, yields: 1, cost_usd: 0.2 },
      { key: 'review/verify', title: 'Rerun tests', role: 'explorer', state: 'running', stored: 'running', after: [], parent: 'review', yields: 1, cost_usd: 0.1 },
      { key: 'review/verify/ask', title: 'Use port 8080?', role: 'human', state: 'waiting', stored: 'open', waits_for: 'answer', by: 'review/verify', parent: 'review/verify', after: [],
        form: { fields: [{ name: 'goal', fill: 'creator', value: 'Use port 8080?' }, { name: 'answer', type: 'choice', options: ['yes', 'no'], fill: 'person', required: true }], values: {} } },
    ],
  };
  const s = L.storyItems(ytask);
  assert.deepEqual(s.past.concat(s.future).filter(x => x.kind === 'block').map(x => x.it.key), ['review'], 'only top-level item appears on main stream');
  const rev = await draw(ytask, 'review');
  assert.match(rev.querySelector(':scope > .sb-thread .sb-thread-link').textContent, /1 in thread/);
  assert.equal(rev.querySelector(':scope > .sb-thread .sb-thread-note').textContent, 'explorer working…');
  const emb = rev.querySelector('.sb-embedded');
  assert.ok(emb && emb.querySelector('.qc[data-card="review/verify/ask"]'), 'open human descendant embeds inside top-level ancestor');
  assert.match(emb.querySelector('.sb-asker').textContent, /explorer asks you/);
  // once answered, embedded card disappears cleanly
  const ydone = JSON.parse(JSON.stringify(ytask));
  delete ydone._threadCounts;
  const askIt = ydone.items.find(i => i.key === 'review/verify/ask');
  askIt.state = 'done'; askIt.stored = 'done'; askIt.waits_for = null;
  ydone.items.find(i => i.key === 'review/verify').state = 'done';
  ydone.items.find(i => i.key === 'review').state = 'done';
  const revDone = await draw(ydone, 'review');
  assert.equal(revDone.querySelector('.sb-embedded'), null, 'answered descendant is no longer embedded');
  assert.equal(revDone.querySelector(':scope > .sb-thread .sb-thread-note'), null, 'no working note once child is done');
}
console.log('STORY OK');
