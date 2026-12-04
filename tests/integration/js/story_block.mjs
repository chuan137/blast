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
const ctx = { openFile() {}, copyText() {}, fileModel: f => f, openDiff: (k, p) => calls.push(['diff', k, p]), submitItemAction() {},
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
  return c.querySelector('.msg');
};
const click = (el) => el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));

// criterion 3: an open human item with a form is one inline card in the story block
let sb = await draw(task, 'q');
assert.match(sb.querySelector('.msg-chip.is-ask').textContent, /asks you/);
assert.match(sb.querySelector('.msg-title').textContent, /Which port\?/);
const card = sb.querySelector('.qc[data-card="q"]');
assert.ok(card, 'the form card is drawn on the main timeline');
assert.equal(card.querySelector('.qc-goal'), null, 'no duplicate goal line');
assert.ok(card.querySelector('.qc-foot .qc-submit') && card.querySelector('.qc-foot .qc-drop') && card.querySelector('.qc-foot .qc-discuss'), '[Submit], [Drop], and [Discuss]');
assert.match(sb.getAttribute('style') || '', /--hue:/, 'StoryBlock sets --hue from the asking role for the card highlight');
assert.match(sb.querySelector('.msg-replies .msg-reply-count').textContent, /2 messages/, 'the replies bar uses itemThread.messageCount');
assert.equal(model(task, 'q').thread.label, '2 messages');
assert.equal(L.itemThread(task, 'q').messageCount, 2);

// the title opens the item's thread
click(sb.querySelector('.msg-title'));
assert.deepEqual(calls.pop(), ['open', 'q', undefined]);
// the whole row opens it too, once: a click on the body, none on a control
click(sb.querySelector('.msg-main'));
assert.deepEqual(calls.splice(0), [['open', 'q', undefined]], 'the row opens the thread');
click(sb.querySelector('.msg-title'));
assert.equal(calls.splice(0).length, 1, 'the title click is not counted twice');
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
done.turns[0].entries.push({ id: 't1.9', seq: 9, timestamp: 1100, kind: 'msg', action: 'REPORT', author: 'human', item: 'q', summary: { title: 'Use 8080 over tcp.', points: [] } });
sb = await draw(done, 'q');
assert.equal(sb.querySelector('.qc'), null, 'no form once answered');
assert.match(sb.querySelector('.msg-chip.is-ask').textContent, /asked/);
assert.equal(sb.querySelector('.msg-badge'), null, 'a done item carries no status badge');
assert.match(sb.querySelector('.msg-text').textContent, /Use 8080 over tcp/);

// declined (REPORT with declined: true): collapses to `<asker> asked` + `✕ Declined` chip + optional custom note
const dec = JSON.parse(JSON.stringify(task));
const decIt = dec.items.find(i => i.key === 'q');
decIt.state = 'done'; decIt.stored = 'done'; decIt.waits_for = null; decIt.declined = true;
dec.turns[0].entries.push({ id: 't1.9', seq: 9, timestamp: 1100, kind: 'msg', action: 'REPORT', author: 'human', item: 'q', declined: true, summary: { title: 'Declined', points: [] } });
sb = await draw(dec, 'q');
assert.equal(sb.querySelector('.qc'), null, 'no form once declined');
assert.ok(sb.querySelector('[data-declined="1"]'), 'Declined chip renders on the main timeline');
assert.equal(sb.querySelectorAll('.msg-thread-preview > .msg-text').length, 1, 'generic Declined title is not duplicated under the chip');

// criterion 4: no form, open: the text after the title and a Reply link; answered the old way (HUMAN_REPLY / RESOLVE): `↳ answer`
const plain = { id: 't1', run: 'running', files: [], events: [],
  turns: [{ entries: [{ id: 't1.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'ITEM', author: 'claude-planner', key: 'p', title: 'Drop the shim?', role: 'human' }] }],
  items: [{ key: 'p', title: 'Drop the shim?', role: 'human', state: 'waiting', stored: 'open', waits_for: 'answer', by: 'planner@init', after: [], ask: null, resolved: null,
    attempts: 0, turns: 0, cost_usd: 0, parent: null, next: null, yields: 0 },
    { key: 'planner@init', title: 'Plan', role: 'planner', state: 'done', after: [] }] };
sb = await draw(plain, 'p');
assert.equal(sb.querySelector('.qc'), null, 'no card without a form');
assert.match(sb.querySelector('.msg-head').textContent, /planner.*asks you/);
assert.equal(sb.querySelector('.msg-replies'), null, 'nothing in the thread yet: no count');
click(sb.querySelector('.msg-main'));
assert.deepEqual(calls.pop(), ['open', 'p', { focus: true }]);
const legacy = JSON.parse(JSON.stringify(plain));
delete legacy._threadCounts;
legacy.items[0].state = 'done'; legacy.items[0].stored = 'done'; legacy.items[0].waits_for = null;
legacy.turns[0].entries.push({ id: 't1.2', seq: 2, timestamp: 1010, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'p', summary: { title: 'Yes, drop it.', points: [] } });
sb = await draw(legacy, 'p');
// answered once: the answer is the card's output, inline (single-pass: no '1 message' micro-subthread)
assert.match(sb.querySelector('.msg-text').textContent, /Yes, drop it/);
assert.equal(sb.querySelector('.msg-replies'), null);
assert.match(sb.querySelector('.msg-head').textContent, /planner.*asked/);

// the asker falls back to the item's parent
const viaParent = JSON.parse(JSON.stringify(plain));
delete viaParent.items[0].by; viaParent.items[0].parent = 'planner@init';
assert.equal(L.askerOf(viaParent, viaParent.items[0]).role, 'planner');
assert.equal(L.askerOf(viaParent, { key: 'x' }).role, '');
// a step's diff on the main timeline is one button into the Changes tab; no diff ref, no button; no inline diff
const withDiff = JSON.parse(JSON.stringify(legacy));
withDiff.items[0].git = { files: [{ path: 'a.py', added: 2, deleted: 1 }], added: 2, deleted: 1, diff_ref: 'refs/t/p.diff' };
sb = await draw(withDiff, 'p');
assert.match(sb.querySelector('.msg-diff').textContent, /1 file.*\+2.*−1/);
assert.equal(sb.querySelector('details:not(.sb-spec)'), null, 'no inline diff block');
click(sb.querySelector('.msg-diff'));
assert.deepEqual(calls.pop(), ['diff', 'p', undefined]);
delete withDiff.items[0].git.diff_ref;
sb = await draw(withDiff, 'p');
assert.equal(sb.querySelector('.msg-diff'), null);
// a done worker's semantic outcome shows inline as a micro-icon before the `.msg-text` text; no separate form row, findings fold, or attempt tag
{
  const t2 = JSON.parse(JSON.stringify(withDiff));
  const it = t2.items.find(i => i.key === 'p');
  const setForm = (values, fields = []) => { it.form = { fields, values }; };
  setForm({ verdict: 'fail', recommendation: 'stop', changed_mind: 'no', locked_in: 'x', findings: '- **[PASS] 16 MB cap** — `calc.py:12`.', note: '' },
    [{ name: 'locked_in', fill: 'creator' }]);
  sb = await draw(t2, 'p');
  assert.equal(sb.querySelector('.sb-form'), null, 'no separate form chips or findings fold on main timeline');
  assert.equal(sb.querySelector('.msg-chip.is-tag'), null, 'no attempt tag on done item');
  const vFail = sb.querySelector('.msg-text .msg-verdict.is-fail');
  assert.ok(vFail && vFail.dataset.field === 'verdict' && vFail.textContent === '✕', 'fail verdict renders inline icon before output text');
  setForm({ verdict: 'pass' });
  sb = await draw(t2, 'p');
  const vPass = sb.querySelector('.msg-text .msg-verdict.is-pass');
  assert.ok(vPass && vPass.dataset.field === 'verdict' && vPass.textContent === '✓');
  setForm({ recommendation: 'rework' });
  sb = await draw(t2, 'p');
  const vWarn = sb.querySelector('.msg-text .msg-verdict.is-warn');
  assert.ok(vWarn && vWarn.dataset.field === 'recommendation' && vWarn.textContent === '!');
  setForm({});
  sb = await draw(t2, 'p');
  assert.equal(sb.querySelector('.msg-verdict'), null, 'N=0: no outcome icon when no semantic field');
}
// yielded child items live in their parent's subthread (not top-level); a question shows as an icon on the top ancestor, a blocked step embeds in it
{
  const ytask = {
    id: 't44', run: 'running', files: [], events: [],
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
        form: { fields: [{ name: 'port', fill: 'creator', value: '8080' }, { name: 'answer', type: 'choice', options: ['yes', 'no'], fill: 'person', required: true }], values: {} } },
    ],
  };
  const s = L.storyItems(ytask);
  assert.deepEqual(s.past.concat(s.future).filter(x => x.kind === 'block').map(x => x.it.key), ['review'], 'only top-level item appears on main stream');
  const rev = await draw(ytask, 'review');
  assert.match(rev.querySelector(':scope > .msg-main > .msg-replies .msg-reply-count').textContent, /1 message/);
  assert.equal(rev.querySelector(':scope > .msg-main > .msg-replies .msg-reply-note').textContent, 'explorer working…');
  const askIcon = (el) => el.querySelector('[data-ask="review/verify/ask"]');
  assert.equal(rev.querySelector('.msg-embedded'), null, 'a question card is not embedded in the top-level ancestor');
  assert.equal(rev.querySelector('.qc'), null);
  assert.ok(askIcon(rev).classList.contains('is-open'));
  assert.match(askIcon(rev).textContent, /asks you/);
  calls.length = 0;
  click(askIcon(rev));
  assert.deepEqual(calls, [['open', 'review/verify', { child: 'review/verify/ask' }]], 'the icon jumps to the direct parent thread');
  // answered: a quiet icon
  const yproc = JSON.parse(JSON.stringify(ytask));
  delete yproc._threadCounts;
  const procAsk = yproc.items.find(i => i.key === 'review/verify/ask');
  procAsk.state = 'done'; procAsk.stored = 'done'; procAsk.waits_for = null; procAsk.form.values = { port: '8080', answer: 'yes' };
  yproc.turns[0].entries.push({ id: 't44.5', seq: 5, timestamp: 1045, kind: 'msg', action: 'REPORT', author: 'human', item: 'review/verify/ask', summary: { title: 'answer: yes', points: [] } });
  const revProc = await draw(yproc, 'review');
  assert.ok(askIcon(revProc).classList.contains('is-answered'));
  assert.equal(revProc.querySelector('.msg-embedded'), null);
  assert.equal(revProc.querySelector(':scope > .msg-main > .msg-replies .msg-reply-note').textContent, 'explorer working…');
  // a card the person dropped ("not now") is a closed icon and stays in its subthread; a director's own DROP of a stale card leaves neither
  const ydrop = JSON.parse(JSON.stringify(ytask));
  delete ydrop._threadCounts;
  const dropAsk = ydrop.items.find(i => i.key === 'review/verify/ask');
  dropAsk.state = 'dropped'; dropAsk.stored = 'dropped'; dropAsk.waits_for = null;
  ydrop.turns[0].entries.push({ id: 't44.6', seq: 6, timestamp: 1045, kind: 'msg', action: 'DROP', author: 'human', keys: ['review/verify/ask'], summary: { title: 'not now', points: [] } });
  assert.ok(askIcon(await draw(ydrop, 'review')).classList.contains('is-closed'));
  const inThread = (t) => L.itemThread(t, 'review/verify').discussionBlocks.filter(b => b.kind === 'child').map(b => b.item.key);
  assert.deepEqual(inThread(ydrop), ['review/verify/ask']);
  const dc = document.createElement('div'); document.body.appendChild(dc);
  ui.renderItemView(dc, { task: ydrop, item: ydrop.items[1], thread: L.itemThread(ydrop, 'review/verify'), composerReason: '', ctx });
  await tick();
  const dropCard = dc.querySelector('[data-child="review/verify/ask"]');
  assert.ok(dropCard.querySelector('[data-dropped="1"]'));
  assert.match(dropCard.textContent, /not now/);
  ui.clear(dc); dc.remove();
  ydrop.turns[0].entries.find(e => e.action === 'DROP').author = 'claude-planner';
  delete ydrop._threadCounts;
  assert.equal(askIcon(await draw(ydrop, 'review')), null, 'a stale card the director dropped just goes');
  assert.deepEqual(inThread(ydrop), []);
  // a blocked agent step in the thread still embeds in the top-level ancestor
  const yblk = JSON.parse(JSON.stringify(ytask));
  delete yblk._threadCounts;
  yblk.items = yblk.items.slice(0, 2);
  yblk.turns[0].entries.pop();
  yblk.items[1].state = 'blocked'; yblk.items[1].stored = 'blocked';
  Object.assign(yblk.runs[1], { active: false, finished_at: 1050, outcome: 'blocked' });
  const revBlk = await draw(yblk, 'review');
  assert.match(revBlk.querySelector('.msg-embedded').textContent, /Rerun tests/);
  assert.equal(revBlk.querySelector('[data-ask]'), null);
  // top-level questions (no parent, or asked under the planner) keep their whole card and get no icon
  for (const parent of [null, 'planner']) {
    const ask = { ...JSON.parse(JSON.stringify(ytask.items[2])), parent, by: 'planner' };
    const top = { id: 't45', run: 'running', files: [], events: [], runs: [],
      turns: [{ entries: [JSON.parse(JSON.stringify(ytask.turns[0].entries[3]))] }],
      items: [{ key: 'planner', title: 'Plan', role: 'planner', state: 'waiting', after: [] }, ask] };
    assert.deepEqual(model(top, ask.key).asks, []);
    assert.ok((await draw(top, ask.key)).querySelector('.qc[data-card="review/verify/ask"]'), 'top-level question keeps its card');
  }
  // inside the parent worker's subthread, a settled/declined human child also shows no duplicate processing line above RunningOut
  const vTask = {
    id: 't44v', run: 'running', files: [],
    events: [{ id: 't44v#1', seq: 1, timestamp: 1000, kind: 'event', action: 'AGENT_STARTED', item: 'explore', role: 'explorer', author: 'e' }],
    runs: [{ item: 'explore', role: 'explorer', author: 'e', started: 't44v#1', started_at: 1000, finished_at: 0, outcome: '', active: true }],
    turns: [{ entries: [
      { id: 't44v.1', seq: 2, timestamp: 1000, kind: 'msg', action: 'ITEM', author: 'blast', key: 'explore', title: 'Live cluster check', role: 'explorer' },
      { id: 't44v.2', seq: 3, timestamp: 1010, kind: 'msg', action: 'YIELD', author: 'e', item: 'explore', children: ['explore/ask'] },
      { id: 't44v.3', seq: 4, timestamp: 1011, kind: 'msg', action: 'ITEM', author: 'e', key: 'explore/ask', title: 'Run kubectl?', role: 'human', parent: 'explore', by: 'explore' },
      { id: 't44v.4', seq: 5, timestamp: 1020, kind: 'msg', action: 'REPORT', author: 'human', item: 'explore/ask', declined: true, summary: { title: 'Run in qa-de-1 instead', points: [] } },
    ] }],
    items: [
      { key: 'explore', title: 'Live cluster check', role: 'explorer', state: 'running', stored: 'running', after: [], parent: null, yields: 1 },
      { key: 'explore/ask', title: 'Run kubectl?', role: 'human', state: 'done', stored: 'done', declined: true, waits_for: null, by: 'explore', parent: 'explore', after: [],
        form: { fields: [{ name: 'out', type: 'text', fill: 'person', required: true }], values: {} } },
    ],
  };
  const ic = document.createElement('div'); document.body.appendChild(ic);
  ui.renderItemView(ic, { task: vTask, item: vTask.items[0], thread: L.itemThread(vTask, 'explore'), composerReason: '', ctx });
  await tick();
  assert.ok(ic.querySelector('[data-child="explore/ask"] [data-declined="1"]'), 'declined child card renders in subthread');
  assert.equal(ic.querySelector('[data-processing]'), null, 'no duplicate processing indicator on settled child card in subthread');
  assert.equal(ic.querySelectorAll('.msg-wait').length, 1, 'only the parent item RunningOut renders working…');
  assert.match(ic.querySelector('.is-output.is-running .msg-wait').textContent, /working…/);
  ui.clear(ic);
  // once the ancestors finish, the answered icon stays and the card is read in the subthread
  const ydone = JSON.parse(JSON.stringify(ytask));
  delete ydone._threadCounts;
  const askIt = ydone.items.find(i => i.key === 'review/verify/ask');
  askIt.state = 'done'; askIt.stored = 'done'; askIt.waits_for = null;
  ydone.items.find(i => i.key === 'review/verify').state = 'done';
  ydone.items.find(i => i.key === 'review').state = 'done';
  const revDone = await draw(ydone, 'review');
  assert.ok(askIcon(revDone).classList.contains('is-answered'), 'the answered icon outlives its ancestors');
  assert.equal(revDone.querySelector(':scope > .msg-main > .msg-replies .msg-reply-note'), null, 'no working note once child is done');
  // the count is the branch's cards: the answered question (neither step wrote a report in this fixture)
  assert.match(revDone.querySelector(':scope > .msg-main > .msg-replies .msg-reply-count').textContent, /1 message/);
}
// ChangesCard lifecycle: Attention Needed -> inline commit message -> Processing -> Result
{
  let resolveCommit;
  const commitCalls = [];
  const baseModel = L.changesCardModel({
    id: 't64', label: 't64', title: 'Draft tasks', run: 'running', worktree: true,
    turns: [{ entries: [] }], events: [], runs: [],
    items: [{ key: 'impl', role: 'implementer', state: 'done', git: { diff_ref: 'r', files: [{ path: 'src/a.py', added: 5, deleted: 1 }], added: 5, deleted: 1 } }],
  }, { source: 'worktree', state: 'active', branch: 'blast/t64', base: 'main', dirty: true, uncommitted: 1, ahead: 0,
    files: [{ path: 'src/a.py', status: 'modified', added: 5, deleted: 1 }], added: 5, deleted: 1 });
  const renderDlv = async (extra = {}) => {
    ui.renderStream(c, { taskId: 't64', blocks: [{ key: 'changes-card', kind: 'changes', model: {
      ...baseModel, ...extra,
      onCommit: (msg) => { commitCalls.push(msg); return new Promise(r => { resolveCommit = r; }); },
      onMerge: () => Promise.resolve({ ok: true, commit: 'deadbeef1234', branch: 'blast/t64', base: 'main' }),
      onClose: () => Promise.resolve({ ok: true }),
    } }], emptyHtml: '', ctx });
    await tick();
    return c.querySelector('.dlv-card');
  };
  let dlv = await renderDlv();
  assert.match(dlv.querySelector('.dlv-title').textContent, /Uncommitted changes/);
  assert.ok(dlv.querySelector('[data-act="commit"]') && dlv.querySelector('[data-act="merge"]'));
  click(dlv.querySelector('[data-act="commit"]')); await tick();
  const msgIn = dlv.querySelector('textarea[name="commit_message"]');
  assert.ok(msgIn && msgIn.value === 't64: Draft tasks', 'prefills task commit message');
  click(dlv.querySelector('.dlv-drawer [data-act="confirm"]')); await tick();
  assert.equal(commitCalls[0], 't64: Draft tasks');
  assert.match(dlv.querySelector('[data-dlv-processing="commit"]').textContent, /Committing changes on blast\/t64/);
  resolveCommit({ ok: true, commit: 'abc123456789', branch: 'blast/t64', message: 't64: Draft tasks' });
  await tick(); await tick();
  assert.equal(dlv.querySelector('[data-dlv-processing]'), null);
  assert.match(dlv.querySelector('[data-dlv-result="commit"]').textContent, /Committed abc1234 on blast\/t64/);
}
// ChangesCard draft: loading, fill, keep what the person typed, Redraft, fallback, keys, no draft for a clean merge
{
  const drafts = [];
  const commits = [];
  const draw = async (taskId, extra = {}) => {
    ui.renderStream(c, { taskId, blocks: [{ key: 'changes-card', kind: 'changes', model: {
      taskId, dirty: true, canCommit: true, canMerge: true, files: [], defaultMessage: 'fallback title',
      onDraft: () => new Promise(r => { drafts.push(r); }),
      onCommit: (msg) => { commits.push(msg); return Promise.resolve({ ok: true, commit: 'abc1234', message: msg }); }, ...extra,
    } }], emptyHtml: '', ctx });
    await tick();
    return c.querySelector('.dlv-card');
  };
  const field = (d) => d.querySelector('textarea[name="commit_message"]');
  const type = (el, v) => { el.value = v; el.dispatchEvent(new el.ownerDocument.defaultView.Event('input', { bubbles: true })); };
  const key = (el, k, extra = {}) => el.dispatchEvent(new el.ownerDocument.defaultView.KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true, ...extra }));
  let d = await draw('t70');
  click(d.querySelector('[data-act="commit"]')); await tick();
  assert.ok(d.querySelector('[data-dlv-draft="loading"]'));
  drafts[0]({ ok: true, message: 't70: subject\n\nbody line' }); await tick(); await tick();
  assert.equal(field(d).value, 't70: subject\n\nbody line');
  click(d.querySelector('[data-act="redraft"]')); await tick();
  type(field(d), 'typed by hand'); await tick();
  drafts[1]({ ok: true, message: 'late draft' }); await tick(); await tick();
  assert.equal(field(d).value, 'typed by hand', 'a late draft does not overwrite an edit');
  click(d.querySelector('[data-act="redraft"]')); await tick();
  drafts[2]({ ok: false, error: 'boom' }); await tick(); await tick();
  assert.equal(field(d).value, 'fallback title');
  assert.match(d.querySelector('[data-dlv-draft="error"]').textContent, /boom/);
  type(field(d), 'subject only\n\nmore'); await tick();
  key(field(d), 'Enter'); await tick();
  assert.equal(commits.length, 0, 'plain Enter is a newline');
  key(field(d), 'Enter', { metaKey: true }); await tick(); await tick();
  assert.equal(commits[0], 'subject only\n\nmore');
  assert.doesNotMatch(d.querySelector('[data-dlv-result="commit"]').textContent, /more/);
  const n = drafts.length;
  d = await draw('t71', { dirty: false });
  click(d.querySelector('[data-act="merge"]')); await tick();
  assert.equal(field(d), null);
  assert.equal(drafts.length, n, 'a clean merge asks for no draft');
}
// ChangesCard while the planner writes the closing summary: status, no Close, Close without summary
{
  let direct = 0, asked = 0;
  const draw = async (closePending) => {
    ui.renderStream(c, { taskId: 't72', blocks: [{ key: 'changes-card', kind: 'changes', model: {
      taskId: 't72', files: [], closeMode: 'planner', closePending,
      onClose: () => { asked++; return Promise.resolve({ ok: true }); },
      onCloseDirect: () => { direct++; return Promise.resolve({ ok: true }); },
    } }], emptyHtml: '', ctx });
    await tick();
    return c.querySelector('.dlv-card');
  };
  let d = await draw(false);
  assert.equal(d.querySelector('[data-act="close-direct"]'), null);
  click(d.querySelector('[data-act="close"]')); await tick(); await tick();
  assert.equal(asked, 1, 'Close asks right away, with no confirmation');
  d = await draw(true);
  assert.match(d.querySelector('[data-dlv-closing]').textContent, /Planner is writing the closing summary…/);
  assert.equal(d.querySelector('[data-act="close"]'), null);
  click(d.querySelector('[data-act="close-direct"]')); await tick(); await tick();
  assert.deepEqual([asked, direct], [1, 1]);
}
// a done item with a REPORT keeps its headline and files when a reply reopens it (ready, then running)
{
  const rep = { id: 'r1', action: 'REPORT', summary: { title: 'Prior report headline', points: [] }, refs: ['docs/out.md'] };
  const mk = (state, entries) => L.renderStoryBlock(task, { it: { key: 'rx', role: 'implementer', title: 'Rx', state, after: [] },
    entries, runs: [{ started_at: 1, finished_at: state === 'running' ? null : 2, outcome: 'ok' }] }).model;
  const done = mk('done', [rep]);
  assert.equal(done.title, 'Prior report headline', 'a done step leads with its conclusion');
  assert.equal(done.label.text, 'Rx');
  assert.equal(done.bodyHtml, '', 'the conclusion is not repeated in the body');
  // a verdict word alone gives way to the first point; with none it stays
  const generic = (points) => mk('done', [{ ...rep, summary: { title: 'Pass.', points } }]);
  assert.equal(generic(['All 12 checks green.', 'No diff.']).title, 'All 12 checks green.');
  assert.doesNotMatch(generic(['All 12 checks green.', 'No diff.']).bodyHtml, /12 checks/);
  assert.equal(generic([]).title, 'Pass.');
  for (const st of ['ready', 'waiting']) {
    const m = mk(st, [rep]);
    assert.equal(m.st, 'planned');
    assert.match(m.bodyHtml, /Prior report headline/, st + ' keeps the report headline');
    assert.equal(m.title, 'Rx', st + ': the task title is the main line');
    assert.equal(m.label, null);
    assert.deepEqual(m.files.length, done.files.length, st + ' keeps the files');
  }
  const run = mk('running', [rep]);
  assert.match(run.bodyHtml, /Prior report headline/, 'running keeps the report headline');
  assert.equal(run.files.length, done.files.length);
  ui.renderStream(c, { taskId: 't', blocks: [{ key: 'rx', kind: 'story', model: run }], emptyHtml: '', ctx }); await tick();
  assert.match(c.querySelector('.msg').textContent, /Prior report headline/);
  assert.ok(/working/i.test(c.querySelector('.msg').textContent), 'live working indicator remains');
  const note = mk('running', [rep, { id: 'n1', action: 'NOTE', summary: { title: 'newer progress', points: [] } }]);
  assert.match(note.bodyHtml, /newer progress/i); assert.doesNotMatch(note.bodyHtml, /Prior report/);
}
// a running planner renders a live "thinking…" card on the main timeline, just like other running roles
{
  const pt = { id: 'tp', run: 'running', items: [{ key: 'planner', role: 'planner', title: 'Planner', state: 'running', after: [] }],
    runs: [{ item: 'planner', role: 'planner', model: 'claude-opus-4-6', started_at: 1000, active: true }],
    turns: [{ entries: [{ id: 'tp.1', seq: 1, timestamp: 999, kind: 'msg', action: 'HUMAN_REPLY', author: 'human', item: 'planner', summary: { title: 'Plan this', points: [] } }] }] };
  const s = L.storyItems(pt);
  const runBlk = s.past.find((x) => x.kind === 'planner-running');
  assert.ok(runBlk, 'running planner emits a planner-running block in story.past');
  const out = L.renderPlannerRunning(pt, runBlk);
  ui.renderStream(c, { taskId: 'tp', blocks: [{ key: 'p:planner:running', kind: out.kind, model: out.model }], emptyHtml: '', ctx }); await tick();
  const el = c.querySelector('.msg.is-item.st-running');
  assert.ok(el, 'planner thinking card uses the same running StoryBlock row');
  assert.match(el.querySelector('.msg-name').textContent, /planner/);
  assert.equal(el.querySelector('.msg-title'), null, 'no redundant Planner title under planner speaker');
  assert.match(el.querySelector('.msg-wait').textContent, /thinking…/);
  assert.match(el.querySelector('.msg-stats').textContent, /opus-4-6/);
}
// a role-less container on the main timeline: branch icon + title + its step, never the planner; the planner's
// own report keeps the planner's mark
{
  const ct = { id: 'tc', run: 'running', events: [], runs: [], items: [
      { key: 'planner', role: 'planner', title: 'Planner', state: 'done', after: [] },
      { key: 'th', role: null, title: 'Fix the pipeline', state: 'ready', after: [], parent: null, by: 'planner' },
      { key: 's1', role: 'explorer', title: 'One', state: 'running', after: [], parent: 'th' },
      { key: 's2', role: 'implementer', title: 'Two', state: 'waiting', after: ['s1'], parent: 'th' },
    ], turns: [{ entries: [
      { id: 'tc.1', seq: 1, timestamp: 1, kind: 'msg', action: 'REPORT', author: 'claude-planner', item: 'planner', summary: { title: 'Planned two steps.', points: [] } },
    ] }] };
  const drawRoot = async () => {
    const m = L.renderStoryBlock(ct, { it: ct.items[1], entries: [], runs: [] }).model;
    ui.renderStream(c, { taskId: 'tc', blocks: [{ key: 'th', kind: 'story', model: m }], emptyHtml: '', ctx }); await tick();
    const el = c.querySelector('.msg.is-item');
    assert.equal(el.querySelector('.msg-name').textContent, 'th');
    assert.equal(el.querySelector('.msg-main > .msg-title').textContent, 'Fix the pipeline', 'no takeaway: the title is the main line');
    assert.ok(el.querySelector('.msg-avatar svg'), 'branch icon');
    assert.doesNotMatch(el.querySelector('.msg-head').textContent + el.querySelector('.msg-avatar').title, /planner/);
    assert.equal(el.querySelectorAll('.msg-title').length, 1);
    return el.querySelector('.msg-step');
  };
  assert.equal((await drawRoot()).textContent, 'explorer · s1');
  ct.items[2].state = 'done'; ct.items[3].state = 'running';
  assert.equal((await drawRoot()).textContent, 'implementer · s2', 'the label follows the active step');
  ct.items[3].state = 'done'; ct.items[1].state = 'done';
  const done = await drawRoot();
  assert.equal(done.textContent, 'done', 'all done, no step record');
  const reply = L.storyItems(ct).past.find((x) => x.kind === 'planner-reply');
  const out = L.renderMessage(reply.e, false);
  assert.equal(out.model ? out.model.speaker.name : out.speaker.name, 'planner', "the planner's own report keeps its mark");
}
console.log('STORY OK');
