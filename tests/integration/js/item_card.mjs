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

// done agent item, one run (stage A, docs/design/branch-routing-and-waterfall.md §2): the Brief card, then its
// Deliverable right below it — no fake '1 message' micro-subthread; the run's numbers sit on the output head
let th = await draw(base, 'a');
assert.equal(c.querySelectorAll('.msg.is-root').length, 1);
assert.match(q('.msg.is-root .msg-title').textContent, /Phase 0/);
assert.match(q('.msg.is-root .msg-decl').textContent, /after init.*template implementer@1/);
assert.ok(!/brief\s*—/i.test(c.textContent), 'no chat-style BRIEF — signature');
assert.equal(q('.th-card-in .th-card-eyebrow'), null, 'no boxed BRIEF eyebrow: goal renders plain under header');
assert.ok(q('.msg.is-root .msg-head').compareDocumentPosition(q('.th-card-in')) & 4, 'goal body follows header');
assert.equal(c.querySelectorAll('.msg').length, 2, 'the Brief card and its Deliverable, no other message');
assert.equal(q('.msg.is-root .msg-out'), null, 'the Brief card holds no output');
assert.equal(th.messageCount, 0, 'single-pass: 0 messages');
assert.equal(L.threadLink({ ...base }, L.itemByKey(base, 'a')), null, 'single-pass: no timeline label either');
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-card-in').textContent, /Do the first phase\./);
const out = q('.th-view > .th-deliverable > .msg.is-output.is-done');
assert.ok(out, 'the output renders as the Deliverable right below the Brief card');
assert.ok(q('.msg.is-root').compareDocumentPosition(out) & 4, 'Deliverable follows the Brief');
assert.ok(out.compareDocumentPosition(q('.th-convo')) & 4, 'the conversation follows the Deliverable');
assert.match(out.textContent, /Phase 0 is done/);
assert.match(out.querySelector('[data-field="verdict"]').textContent, /pass/);
assert.ok(out.querySelector('.msg-tags [data-field="verdict"]'), 'outcome chips sit in .msg-tags below the body');
const findings = out.querySelector('.msg-body-field[data-field="findings"]');
assert.match(findings.querySelector('.rich-h').textContent, /Key findings/);
assert.equal(findings.querySelectorAll('ul > li > ul > li').length, 1, 'findings preserve nested rich text in the message');
const panel = document.createElement('div'); document.body.appendChild(panel);
ui.renderRightTimeline(panel, { taskId: base.id, openKey: 'a', rows: [],
  context: L.inputContext(base, 'a'), outputs: L.outputContext(base, 'a', []), onOpenFile() {} });
await tick();
const findingsRow = panel.querySelector('.rt-field[data-field="findings"]');
assert.equal(findingsRow, null, 'findings are not duplicated in Output');
assert.equal(out.querySelector('.th-next'), null);

// prior attempts fold above the Deliverable and are not counted as messages
th = await draw(base, 'retry');
assert.equal(th.messageCount, 0);
assert.equal(c.querySelectorAll('.th-deliverable > .msg-priors .th-prior').length, 1);
assert.match(q('.th-prior').textContent, /turn 1 · error/);
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-deliverable > .msg.is-output.is-done').textContent, /Second try worked/);

// blocked, waiting, dropped, running, start (0 messages): a blocked or running output is the Deliverable below the
// Brief; a status with no output yet (waiting, dropped, not started) stays on the card
await draw(base, 'blk');
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-deliverable > .msg.is-output.is-blocked').textContent, /Blocked · no benchmark/);
await draw(base, 'wait');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg.is-root .msg-out').textContent, /Waiting for dependencies…/);
assert.equal(q('.th-deliverable'), null, 'no Deliverable before any output');
await draw(base, 'drop');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg.is-root .msg-out').textContent, /Dropped/);
assert.equal(q('.th-deliverable'), null);
await draw(base, 'run');
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-deliverable > .msg.is-output.is-running .msg-head .msg-stats').textContent, /sonnet-5-5 · turn 1/);
assert.match(q('.th-deliverable > .msg.is-output.is-running .msg-wait').textContent, /working…/);
await draw(base, 'start');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg.is-root .msg-out').textContent, /Waiting to start…/);
assert.equal(q('.th-deliverable'), null);

// a reply reopens a done item (Gmail-style, docs/design/branch-routing-and-waterfall.md §2): once anything besides
// the output is in the thread, the output moves into .th-convo as one of its N messages; the latest turn is always
// the Deliverable, so turn 1's headline never sits over turn 2's form values
{
  const reopen = (state, turn2) => {
    const t = JSON.parse(JSON.stringify(base));
    L.itemByKey(t, 'a').state = state;
    const ents = t.turns[0].entries;
    ents.find(e => e.action === 'REPORT' && e.item === 'a').form = { ...L.itemByKey(t, 'a').form.values };
    ents.push({ id: 't1.90', seq: 90, timestamp: 1500, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'a', summary: { title: 'Please also check B', points: [] } });
    if (turn2) t.events.push({ id: 't1#91', seq: 91, timestamp: 1510, kind: 'event', action: 'AGENT_STARTED', item: 'a', role: 'implementer', author: 'claude-implementer', session_id: 'sid123456789', resumed: true, model: 'sonnet-5-5', work: { kind: 'reply', reply: 't1.90' } });
    if (turn2 === 'done') {
      const form = { verdict: 'pass', findings: 'B evidence only.' };
      ents.push({ id: 't1.92', seq: 92, timestamp: 1520, kind: 'msg', action: 'REPORT', author: 'claude-implementer', item: 'a', form, summary: { title: 'B is checked too.', points: [] } });
      L.itemByKey(t, 'a').form.values = form;
      t.events.push({ id: 't1#93', seq: 93, timestamp: 1530, kind: 'event', action: 'AGENT_FINISHED', started: 't1#91', outcome: 'ok', session_id: 'sid123456789', cost_usd: 0.2, data: {} });
    }
    return t;
  };
  const settledRows = () => [...c.querySelectorAll('.th-convo > .msg')].filter(m => !m.classList.contains('is-running'));
  const label = (t) => L.threadLink({ ...t }, L.itemByKey(t, 'a'));
  // ready, no turn 2 yet: Output + Reply = 2 messages; the settled turn-1 output sits above the reply
  {
    const t = reopen('ready', false);
    const rt = await draw(t, 'a');
    assert.equal(rt.messageCount, 2, 'ready: Output + Reply = 2 messages');
    assert.equal(rt.card.primaryTurn.n, 1);
    assert.equal(q('.msg-divider').textContent.trim(), '2 messages');
    assert.equal(label(t).label, '2 messages', 'ready: timeline label matches the divider');
    assert.equal(settledRows().length, 2, 'ready: N = settled rows under the divider');
    assert.equal(q('.th-deliverable'), null, 'ready: the Brief card is compact');
    const o = q('.th-convo > .msg.is-output.is-done');
    assert.ok(o, 'ready: the output is in .th-convo');
    assert.ok(o.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4, 'ready: the reply sits below the output');
    assert.match(o.textContent, /Phase 0 is done/);
    assert.ok(o.querySelector('[data-field="verdict"]'), 'ready: form values on the output');
    assert.match(o.querySelector('.msg-head .msg-stats').textContent, /sonnet-5-5.*\$0\.500/, 'ready: the run\'s numbers on its head');
    o.querySelector('.msg-tools [data-act="session"]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
    assert.deepEqual(copied.slice(0, 1), ['sid123456789'], 'the output offers its session');
  }
  // running turn 2: turn 1 stays unfolded above the reply, the live output is the Deliverable and no message yet
  {
    const t = reopen('running', 'running');
    const rt = await draw(t, 'a');
    assert.equal(rt.card.primaryTurn.n, 2, 'running: the latest turn is the Deliverable');
    assert.equal(rt.messageCount, 2, 'running: Turn 1 + Reply = 2; the live output is none');
    assert.equal(q('.msg-divider').textContent.trim(), '2 messages');
    assert.equal(label(t).label, '2 messages');
    assert.equal(settledRows().length, 2, 'running: N = settled rows under the divider');
    const t1 = q('.th-convo > .msg.is-turn[data-turn="1"]');
    assert.ok(t1 && !t1.classList.contains('is-folded'), 'running: turn 1 is unfolded while turn 2 runs');
    assert.match(t1.textContent, /Phase 0 is done/);
    const live = q('.th-convo > .msg.is-output.is-running');
    assert.ok(live, 'running: the live output sits in .th-convo');
    assert.equal(c.querySelectorAll('.msg.is-output.is-done').length, 0, 'running: no settled output over the live turn');
    assert.ok(t1.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4 && q('.th-convo .msg.is-reply').compareDocumentPosition(live) & 4,
      'running: Turn 1 → Reply → live output');
  }
  // done turn 2: Turn 1 + Reply + Turn 2 = 3 messages; turn 1 folds above the reply, turn 2 is the highlighted output
  {
    const t = reopen('done', 'done');
    const rt = await draw(t, 'a');
    assert.equal(rt.card.primaryTurn.n, 2);
    assert.equal(rt.messageCount, 3, 'Turn1 + Reply + Turn2 = 3 messages');
    assert.equal(L.threadCounts(t).a.count, 3);
    assert.equal(q('.msg-divider').textContent.trim(), '3 messages');
    assert.equal(label(t).label, '3 messages', 'timeline label matches the divider');
    assert.deepEqual(label(t).people.map(p => p.name), ['Chuan', 'implementer'], 'the output author is a participant');
    assert.equal(settledRows().length, 3, 'N = settled rows under the divider');
    const t1 = q('.th-convo > .msg.is-folded[data-turn="1"]');
    assert.ok(t1, 'turn 1 folds once turn 2 settles');
    const o = q('.th-convo > .msg.is-output.is-done');
    assert.ok(o, 'turn 2 is the Deliverable');
    assert.match(o.textContent, /B is checked too/);
    assert.ok(!/Phase 0 is done/.test(o.textContent), 'no turn-1 headline on turn 2\'s output');
    assert.ok(o.querySelector('[data-field="verdict"]'), 'turn 2 carries the form values');
    assert.match(o.querySelector('[data-field="findings"]').textContent, /B evidence only/);
    assert.doesNotMatch(o.textContent, /Key findings/);
    assert.ok(t1.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4 && q('.th-convo .msg.is-reply').compareDocumentPosition(o) & 4,
      'Turn 1 → Reply → Turn 2 output');
    t1.click(); await tick();
    const prior = q('.th-convo > .msg.is-turn[data-turn="1"]');
    assert.match(prior.querySelector('[data-field="findings"]').textContent, /Key findings/);
    assert.doesNotMatch(prior.textContent, /B evidence only/, 'historical findings never borrow the latest report values');
  }
}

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
  const b = q('.th-deliverable .msg.is-output .msg-diff');
  assert.ok(b, 'the card offers the diff');
  assert.match(b.textContent, /2 files.*\+4.*−1/);
  b.click();
  assert.deepEqual(diffs, [['a', undefined]]);
  assert.ok(![...c.querySelectorAll('button')].some(x => /^Open refs\//.test(x.title || '')), 'no raw-ref diff link');
  await draw(withGit({ files: [{ path: 'a.py', added: 3, deleted: 1 }], added: 3, deleted: 1 }), 'a');
  assert.equal(q('.msg-diff'), null, 'no diff ref, no Diff control');
}
// Form-to-fill schema strip is omitted from the root card (internal agent contract); done form chips stay semantic.
{
  const fields = [{ name: 'files', fill: 'creator' }, { name: 'verdict', type: 'choice', options: ['pass', 'fail'], required: true },
    { name: 'pr' }, { name: 'note', fill: 'person' }];
  const withForm = (key, form) => ({ ...base, items: base.items.map(i => i.key === key ? { ...i, form } : i) });
  await draw(withForm('run', { fields, values: {} }), 'run');
  assert.equal(q('.th-form-schema'), null, 'a running item omits the form-to-fill strip');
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
  assert.equal(pth.messageCount, 3, 'yield child + Output + Reply = 3 messages');
  assert.equal(L.threadCounts(t).review.count, 3);
  assert.equal(L.threadLink(t, L.itemByKey(t, 'review')).label, '3 messages', 'timeline label matches the divider');
  assert.equal(c.querySelectorAll('.th-convo > .msg').length, 3, 'N = settled rows under the divider');
  assert.equal(q('.th-deliverable'), null, 'a child yielded before the output: the Brief card stays compact');
  assert.equal(q('.th-nest'), null, 'parent card does not repeat child list in Nest');
  assert.equal(q('.th-prior'), null, 'a normal YIELD turn is not mislabeled as a failed priorAttempt');
  assert.equal(q('.msg-divider').textContent.trim(), '3 messages');
  const childEl = q('.msg.is-child[data-child="review/verify"]');
  assert.ok(childEl && childEl.querySelector('.msg-gutter'), 'yielded child renders as a flat .msg row');
  assert.match(childEl.querySelector('a.msg-title').textContent, /Rerun t44 tests/);
  assert.match(childEl.querySelector('.msg-text').textContent, /1357 pytest passed/);
  // chronological order: yielded child (seq 5) → resumed reviewer Output (seq 9) → human reply (seq 10)
  const outEl = q('.th-convo > .msg.is-output.is-done');
  assert.ok(outEl && outEl.querySelector('.msg-gutter'), 'Output sits chronologically in .th-convo as a flat .msg row');
  assert.equal(q('.msg.is-root .msg-out'), null, 'top root holds Header + goal only');
  assert.match(outEl.querySelector('.msg-head .msg-name').textContent, /reviewer/, 'Output message shows the role as its speaker');
  assert.equal(outEl.querySelector('.msg-head .msg-chip'), null, 'no internal resumed pill in output header');
  assert.ok(childEl.compareDocumentPosition(outEl) & 4, 'yielded child appears BEFORE parent Output');
  assert.ok(outEl.compareDocumentPosition(q('.msg.is-reply')) & 4, 'parent Output appears BEFORE post-output human reply');
  childEl.querySelector('a.msg-title').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  assert.deepEqual(opened.pop(), ['review/verify', undefined], 'clicking child title opens its own subthread');
  // child's own detail view keeps its Inside <parent> back-link
  await drawSub('review/verify');
  assert.ok(q('.th-nest'), 'child card keeps Inside <parent> link');
  assert.match(q('.th-nest').textContent, /Inside.*Review cost fix/);
}
// a role-less thread root (stage C): the planner's card with its thread's takeaway and rolled-up diff, no output
// of its own; its steps are its messages
{
  const t = { id: 't66', run: 'running', files: [], events: [],
    runs: [{ item: 'ex', role: 'explorer', author: 'e', started_at: 10, finished_at: 12, outcome: 'ok', active: false }],
    turns: [{ entries: [
      { id: 't66.1', seq: 1, timestamp: 1, kind: 'msg', action: 'ITEM', author: 'claude-planner', key: 'th', title: 'Fix the pipeline', role: null },
      { id: 't66.2', seq: 2, timestamp: 2, kind: 'msg', action: 'ITEM', author: 'claude-planner', key: 'ex', title: 'Explore', role: 'explorer', parent: 'th' },
      { id: 't66.3', seq: 3, timestamp: 3, kind: 'msg', action: 'ITEM', author: 'claude-planner', key: 'im', title: 'Implement', role: 'implementer', parent: 'th' },
      { id: 't66.4', seq: 4, timestamp: 12, kind: 'msg', action: 'REPORT', author: 'e', item: 'ex', summary: { title: 'The cache key is stale.', points: [] } },
    ] }],
    items: [
      { key: 'planner', title: 'planner', role: 'planner', state: 'done', after: [] },
      { key: 'th', title: 'Fix the pipeline', role: null, state: 'ready', after: [], parent: null, by: 'planner',
        thread_git: { files: ['a.py'], added: 3, deleted: 1, steps: 1 } },
      { key: 'ex', title: 'Explore', role: 'explorer', state: 'done', after: [], parent: 'th' },
      { key: 'im', title: 'Implement', role: 'implementer', state: 'ready', after: ['ex'], parent: 'th' },
    ] };
  const rth = await draw(t, 'th');
  assert.equal(rth.messageCount, 2);
  assert.equal(q('.th-deliverable'), null, 'a thread root has no Deliverable');
  assert.match(q('.msg.is-root .msg-name').textContent, /planner/, 'a thread root speaks for the planner');
  assert.match(q('.msg.is-root .msg-out.is-thread').textContent, /cache key is stale/);
  assert.match(q('.msg.is-root .msg-out.is-thread .msg-diff').textContent, /1 file.*\+3.*−1/);
  assert.equal(c.querySelectorAll('.msg.is-output').length, 0, 'no synthetic output row');
  assert.equal(q('.msg-divider').textContent.trim(), '2 messages');
  assert.equal(L.threadLink(t, L.itemByKey(t, 'th')).label, '2 messages');
}
// a running item that yielded a child: compact card, the live output at the bottom of .th-convo; a reply queued
// during the run sorts below the output
{
  const t = { id: 't67', run: 'running', files: [],
    events: [
      { id: 't67#1', seq: 2, timestamp: 100, kind: 'event', action: 'AGENT_STARTED', item: 'w', role: 'implementer', author: 'i', session_id: 'sw', model: 'sonnet-5-5', work: { kind: 'item' } },
    ],
    runs: [{ item: 'w', role: 'implementer', author: 'i', started: 't67#1', started_at: 100, active: true }],
    turns: [{ entries: [
      { id: 't67.1', seq: 1, timestamp: 99, kind: 'msg', action: 'ITEM', author: 'blast', key: 'w', title: 'Work', role: 'implementer' },
      { id: 't67.2', seq: 3, timestamp: 101, kind: 'msg', action: 'ITEM', author: 'i', key: 'w/sub', title: 'Sub step', role: 'explorer', parent: 'w' },
      { id: 't67.3', seq: 4, timestamp: 105, kind: 'msg', action: 'REPORT', author: 'e', item: 'w/sub', summary: { title: 'Sub done.', points: [] } },
      { id: 't67.4', seq: 5, timestamp: 106, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'w', summary: { title: 'Also do X', points: [] } },
    ] }],
    items: [
      { key: 'w', title: 'Work', role: 'implementer', state: 'running', after: [], parent: null },
      { key: 'w/sub', title: 'Sub step', role: 'explorer', state: 'done', after: [], parent: 'w' },
    ] };
  const wt = await draw(t, 'w');
  assert.equal(wt.messageCount, 2, 'the child and the reply; the live output is none');
  assert.equal(q('.th-deliverable'), null, 'running with a child: compact card');
  assert.equal(q('.msg.is-root .msg-out'), null);
  const live = q('.th-convo > .msg.is-output.is-running');
  assert.ok(live, 'the live output sits in .th-convo');
  const reply = q('.th-convo .msg.is-reply');
  assert.ok(reply && wt.discussionBlocks.find(b => b.kind === 'reply').queued, 'the reply is queued on the open run');
  assert.ok(q('.th-convo .msg.is-child').compareDocumentPosition(live) & 4, 'child before the live output');
  assert.ok(live.compareDocumentPosition(reply) & 4, 'a queued reply sorts below the output');
}
// a done item whose child came before its output, then a reply queued on a later run: the reply stays below
// the output even though the output is in .th-convo
{
  const t = { id: 't68', run: 'running', files: [],
    events: [
      { id: 't68#1', seq: 2, timestamp: 100, kind: 'event', action: 'AGENT_STARTED', item: 'w', role: 'implementer', author: 'i', session_id: 'sw', work: { kind: 'item' } },
      { id: 't68#2', seq: 3, timestamp: 101, kind: 'event', action: 'AGENT_FINISHED', started: 't68#1', outcome: 'ok', session_id: 'sw', data: {} },
      { id: 't68#3', seq: 6, timestamp: 110, kind: 'event', action: 'AGENT_STARTED', item: 'w', role: 'implementer', author: 'i', session_id: 'sw', resumed: true, work: { kind: 'item' } },
      { id: 't68#4', seq: 9, timestamp: 120, kind: 'event', action: 'AGENT_FINISHED', started: 't68#3', outcome: 'ok', session_id: 'sw', data: {} },
    ],
    runs: [],
    turns: [{ entries: [
      { id: 't68.1', seq: 1, timestamp: 99, kind: 'msg', action: 'ITEM', author: 'blast', key: 'w', title: 'Work', role: 'implementer' },
      { id: 't68.2', seq: 4, timestamp: 102, kind: 'msg', action: 'ITEM', author: 'i', key: 'w/sub', title: 'Sub step', role: 'explorer', parent: 'w' },
      { id: 't68.3', seq: 5, timestamp: 105, kind: 'msg', action: 'REPORT', author: 'e', item: 'w/sub', summary: { title: 'Sub done.', points: [] } },
      { id: 't68.4', seq: 7, timestamp: 111, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'w', summary: { title: 'Late thought', points: [] } },
      { id: 't68.5', seq: 8, timestamp: 115, kind: 'msg', action: 'REPORT', author: 'i', item: 'w', summary: { title: 'All done.', points: [] } },
    ] }],
    items: [
      { key: 'w', title: 'Work', role: 'implementer', state: 'done', after: [], parent: null },
      { key: 'w/sub', title: 'Sub step', role: 'explorer', state: 'done', after: [], parent: 'w' },
    ] };
  const wt = await draw(t, 'w');
  const rb = wt.discussionBlocks.find(b => b.kind === 'reply');
  assert.ok(rb.queued && rb.seq < wt.card.outputSeq, 'the reply was written during the run that wrote the output');
  assert.equal(wt.messageCount, 3, 'child + Output + queued Reply = 3 messages');
  assert.equal(q('.msg-divider').textContent.trim(), '3 messages');
  assert.equal(q('.th-deliverable'), null);
  const out2 = q('.th-convo > .msg.is-output.is-done');
  assert.ok(out2, 'the output sits in .th-convo');
  assert.ok(q('.th-convo .msg.is-child').compareDocumentPosition(out2) & 4, 'child before the output');
  assert.ok(out2.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4, 'a queued reply sorts below the output');
}
console.log('ITEMCARD OK');
process.exit(0);
