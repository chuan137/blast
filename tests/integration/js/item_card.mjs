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

// A message's generated headline may be shorter than its first line.
{
  const task = structuredClone(base);
  const title = '按用户要求重新开始。' + '独立验证每一步。'.repeat(16) + '保留测试和评审。';
  Object.assign(L.itemByKey(task, 'a'), {
    headline: title.slice(0, 120), input_prompt: title + '\n\n后续要求',
    why: { kind: 'message' }, added_by: 'codex', transfer: { owner: 'planner', recipient: 'a' },
    input_form: { fields: [{ name: 'lang', label: 'Language' }], values: { lang: 'zh' } },
    refs: [{ type: 'record', value: 't179.5' }, { type: 'url', value: 'https://example.org' }],
  });
  await draw(task, 'a');
  const card = q('.msg.is-root');
  assert.equal(card.querySelector('.msg-title').textContent, title);
  assert.equal(card.querySelector('.th-card-in').textContent.trim(), '后续要求');
  assert.equal(card.querySelector('.msg-source, [data-input="lang"], .is-record'), null);
  assert.ok(card.querySelector('.is-url'));
}

// done agent item, one run (stage A, docs/design/branch-routing-and-waterfall.md §2): the Brief card, then its
// Deliverable right below it — no fake '1 条消息' micro-subthread; the run's numbers sit on the output head
let th = await draw(base, 'a');
assert.equal(c.querySelectorAll('.msg.is-root').length, 1);
assert.match(q('.msg.is-root .msg-title').textContent, /Phase 0/);
assert.match(q('.msg.is-root .msg-decl').textContent, /after init.*模板 implementer@1/);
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
assert.ok(out.querySelector('.msg-head [data-field="verdict"]'), 'status chips sit in .msg-head');
const findings = out.querySelector('.msg-body-field[data-field="findings"]');
assert.match(findings.querySelector('.rich-h').textContent, /Key findings/);
assert.equal(findings.querySelectorAll('ul > li > ul > li').length, 1, 'findings preserve nested rich text in the message');
const panel = document.createElement('div'); document.body.appendChild(panel);
ui.renderRightTimeline(panel, { taskId: base.id, openKey: 'a', rows: [],
  context: L.inputContext(base, 'a'), outputs: L.outputContext(base, 'a', []), onOpenFile() {} });
await tick();
const findingsRow = panel.querySelector('.rt-field[data-field="findings"]');
assert.ok(findingsRow, 'full Output includes body fields');
assert.equal(out.querySelector('.th-next'), null);

// prior attempts fold above the Deliverable and are not counted as messages
th = await draw(base, 'retry');
assert.equal(th.messageCount, 0);
assert.equal(c.querySelectorAll('.th-deliverable > .msg-priors .th-prior').length, 1);
assert.match(q('.th-prior').textContent, /第 1 轮 · error/);
q('.th-prior .th-fold').click();
await tick();
assert.ok(q('.th-prior-body'));
assert.doesNotMatch(q('.th-prior-body').textContent, /\berror\b/i);
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-deliverable > .msg.is-output.is-done').textContent, /Second try worked/);

// A failed run can arrive in a "success" envelope and leave the item ready to retry.
const limited = structuredClone(base);
const worker = L.itemByKey(limited, 'run');
worker.state = 'ready';
const reason = "You've hit your 5-hour limit · resets 12:30pm (Europe/Berlin)";
limited.events.push({ id: 't1#13', seq: 13, kind: 'event', action: 'AGENT_FINISHED',
  started: 't1#12', outcome: 'error', timestamp: 1302, data: { subtype: 'success', result: reason, billing_error: true, returncode: 1 } });
limited.events.find(e => e.id === 't1#12').prompt_ref = 'refs/t1/run-prompt.md';
await draw(limited, worker.key);
assert.equal(q('.th-turn-toggle'), null);
assert.equal(q('.msg.is-turn .msg-head span.th-turn').textContent, '第 1 轮');
assert.match(q('.msg-fail').textContent, /Exit code 1/);
assert.equal(q('[data-act="prompt"], .msg-prompt'), null);
assert.ok(q('.msg-fail').textContent.includes(reason));
assert.doesNotMatch(q('.msg-fail').textContent, /success|\berror\b/i);

// blocked, waiting, dropped, running, start (0 messages): a blocked or running output is the Deliverable below the
// Brief; a status with no output yet (waiting, dropped, not started) stays on the card
await draw(base, 'blk');
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-deliverable > .msg.is-output.is-blocked').textContent, /No benchmark.*受阻/i);
await draw(base, 'wait');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg.is-root .msg-out').textContent, /等待依赖完成…/);
assert.equal(q('.th-deliverable'), null, 'no Deliverable before any output');
await draw(base, 'drop');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg.is-root .msg-out').textContent, /已放弃/);
assert.equal(q('.th-deliverable'), null);
await draw(base, 'run');
assert.equal(q('.msg-divider'), null);
assert.match(q('.th-deliverable > .msg.is-output.is-running .msg-head .msg-stats').textContent, /sonnet-5-5/);
assert.match(q('.th-deliverable > .msg.is-output.is-running .run-progress time').textContent, /\d+[smh]/);
await draw(base, 'start');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg.is-root .msg-out').textContent, /等待启动…/);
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
    assert.equal(q('.msg-divider').textContent.trim(), '2 条消息');
    assert.equal(label(t).label, '2 条消息', 'ready: timeline label matches the divider');
    assert.equal(settledRows().length, 2, 'ready: N = settled rows under the divider');
    assert.equal(q('.th-deliverable'), null, 'ready: the Brief card is compact');
    const o = q('.th-convo > .msg.is-output.is-done');
    assert.ok(o, 'ready: the output is in .th-convo');
    assert.ok(o.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4, 'ready: the reply sits below the output');
    assert.match(o.textContent, /Phase 0 is done/);
    assert.ok(o.querySelector('[data-field="verdict"]'), 'ready: form values on the output');
    assert.match(o.querySelector('.msg-head .msg-stats').textContent, /sonnet-5-5.*\$0\.500/, 'ready: the run\'s numbers on its head');
    o.querySelector('.msg-tools [data-act="session"]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
    assert.deepEqual(copied.slice(0, 1), ['claude --resume sid123456789'], 'the output offers its session');
  }
  {
    const t = reopen('ready', false);
    const start = t.events.find(e => e.item === 'a' && e.action === 'AGENT_STARTED');
    const finish = t.events.find(e => e.started === start.id);
    finish.session_id = 'thread-id';
    start.model = 'codex-srt:gpt-6.2-sol';
    start.cwd = '/repo';
    await draw(t, 'a');
    assert.equal(q('.msg.is-output [data-act="session"]'), null);
    assert.equal(L.resumeCommand(L.itemThread(t, 'a')), '');
    assert.equal(L.runResumeCommand(start), '');
    start.model = 'codex:gpt-6.2-sol';
    start.codex_home = '/run dir/codex_home';
    await draw(t, 'a');
    const cmd = "cd /repo && CODEX_HOME='/run dir/codex_home' codex resume thread-id";
    assert.equal(L.resumeCommand(L.itemThread(t, 'a')), cmd);
    assert.equal(q('.msg.is-output [data-act="session"]').title, 'Copy session: ' + cmd);
    assert.equal(L.runResumeCommand({...start, session_id: finish.session_id}), cmd);
    assert.equal(L.runResumeCommand({model: 'copilot:auto', session_id: 's1'}), 'copilot --resume=s1');
  }
  // running turn 2: turn 1 stays unfolded above the reply, the live output is the Deliverable and no message yet
  {
    const t = reopen('running', 'running');
    const rt = await draw(t, 'a');
    assert.equal(rt.card.primaryTurn.n, 2, 'running: the latest turn is the Deliverable');
    assert.equal(rt.messageCount, 2, 'running: Turn 1 + Reply = 2; the live output is none');
    assert.equal(q('.msg-divider').textContent.trim(), '2 条消息');
    assert.equal(label(t).label, '2 条消息');
    assert.equal(settledRows().length, 2, 'running: N = settled rows under the divider');
    const t1 = q('.th-convo > .msg.is-turn[data-turn="1"]');
    assert.ok(t1 && !t1.classList.contains('is-folded'), 'running: turn 1 is unfolded while turn 2 runs');
    assert.match(t1.textContent, /Phase 0 is done/);
    const live = q('.th-convo > .msg.is-output.is-running');
    assert.ok(live, 'running: the live output sits in .th-convo');
    assert.equal(c.querySelectorAll('.msg.is-output.is-done[data-turn="2"]').length, 0, 'running: no settled output over the live turn');
    assert.ok(t1.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4 && q('.th-convo .msg.is-reply').compareDocumentPosition(live) & 4,
      'running: Turn 1 → Reply → live output');
  }
  // A verification-only second turn inherits the first patch in its git snapshot.
  {
    const t = reopen('done', 'done');
    const git = { files: [{ path: 'a.py' }], diff_ref: 'refs/t1/a.diff', turn_diff_ref: 'refs/t1/a.turn-1.diff', turn_files: 1 };
    t.events.find(e => e.id === 't1#3').data.git = git;
    t.events.find(e => e.id === 't1#93').data.git = { ...git, turn_files: 0 };
    L.itemByKey(t, 'a').git = { ...git, turn_files: 0 };
    await draw(t, 'a');
    assert.match(q('[data-turn="1"] .msg-diff').textContent, /turn 1 · 1 file/);
    assert.equal(q('[data-turn="2"] .msg-diff'), null);
    assert.ok(L.renderStoryBlock(t, L.storyItems(t).byKey.a).model.diff, 'item still has its cumulative diff');
  }
  // done turn 2: Turn 1 + Reply + Turn 2 = 3 messages; turn 1 folds above the reply, turn 2 is the highlighted output
  {
    const t = reopen('done', 'done');
    const rt = await draw(t, 'a');
    assert.equal(rt.card.primaryTurn.n, 2);
    assert.equal(rt.messageCount, 3, 'Turn1 + Reply + Turn2 = 3 messages');
    assert.equal(L.threadCounts(t).a.count, 3);
    assert.equal(q('.msg-divider').textContent.trim(), '3 条消息');
    assert.equal(label(t).label, '3 条消息', 'timeline label matches the divider');
    assert.deepEqual(label(t).people.map(p => p.name), ['Chuan', 'implementer'], 'the output author is a participant');
    assert.equal(settledRows().length, 3, 'N = settled rows under the divider');
    const t1 = q('.th-convo > .msg.is-turn[data-turn="1"]');
    assert.ok(t1 && !t1.classList.contains('is-folded'), 'turn 1 stays a full card once turn 2 settles');
    assert.match(t1.textContent, /Phase 0 is done/);
    const o = q('.th-convo > .msg.is-turn[data-turn="2"]');
    assert.match(o.textContent, /B is checked too/);
    assert.ok(!/Phase 0 is done/.test(o.textContent), 'no turn-1 headline on turn 2\'s card');
    assert.ok(o.querySelector('[data-field="verdict"]'), 'turn 2 carries the form values');
    assert.match(o.querySelector('[data-field="findings"]').textContent, /B evidence only/);
    assert.match(t1.querySelector('[data-field="findings"]').textContent, /Key findings/);
    assert.doesNotMatch(t1.textContent, /B evidence only/, 'historical findings never borrow the latest report values');
    assert.ok(t1.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4 && q('.th-convo .msg.is-reply').compareDocumentPosition(o) & 4,
      'Turn 1 → Reply → Turn 2');
  }
}

// human items without a form: 等待答复…
await draw(base, 'hq');
assert.equal(q('.msg-divider'), null);
assert.match(q('.msg-out.is-waiting').textContent, /等待答复…/);
assert.match(q('.msg.is-root .msg-chip.is-ask').textContent, /待答复/);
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
  const fields = [{ name: 'files', fill: 'creator' }, { name: 'verdict', type: 'choice', options: ['pass', 'fail'], required: true, display: 'chip' },
    { name: 'pr' }, { name: 'note', fill: 'person' }];
  const withForm = (key, form) => ({ ...base, items: base.items.map(i => i.key === key ? { ...i, form } : i) });
  await draw(withForm('run', { fields, values: {} }), 'run');
  assert.equal(q('.th-form-schema'), null, 'a running item omits the form-to-fill strip');
  await draw(withForm('a', { fields, values: { verdict: 'pass' } }), 'a');
  assert.equal(q('.th-form-schema'), null, 'a done item has no strip');
  assert.ok(q('.msg-chip[data-field=verdict].is-pass'), 'verdict=pass chip is semantic');
}
// yielded child items' runs and the initiator's output render as flat chronological cards
{
  const subCtx = { ...ctx, openItem() {}, submitItemAction() {}, submitForm: () => Promise.resolve(true) };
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
  assert.equal(L.threadLink(t, L.itemByKey(t, 'review')).label, '3 条消息', 'timeline label matches the divider');
  assert.equal(c.querySelectorAll('.th-convo > .msg').length, 3, 'N = settled rows under the divider');
  assert.equal(q('.th-deliverable'), null, 'a child yielded before the output: the Brief card stays compact');
  assert.equal(q('.th-prior'), null, 'a normal YIELD turn is not mislabeled as a failed priorAttempt');
  assert.equal(q('.msg-divider').textContent.trim(), '3 条消息');
  const childEl = q('.th-convo > .msg[data-child="review/verify"]');
  assert.ok(childEl && childEl.querySelector('.msg-gutter'), 'the child\'s report is a card of its own');
  assert.match(childEl.querySelector('.msg-context').textContent, /Rerun t44 tests/);
  assert.match(childEl.textContent, /1357 pytest passed/);
  // chronological order: yielded child (seq 5) → resumed reviewer Output (seq 9) → human reply (seq 10)
  const outEl = q('.th-convo > .msg.is-output.is-done');
  assert.ok(outEl && outEl.querySelector('.msg-gutter'), 'Output sits chronologically in .th-convo as a flat .msg row');
  assert.equal(q('.msg.is-root .msg-out'), null, 'top root holds Header + goal only');
  assert.match(outEl.querySelector('.msg-head .msg-name').textContent, /评审/, 'Output message shows the role as its speaker');
  assert.doesNotMatch(outEl.querySelector('.msg-head').textContent, /resumed/, 'no internal resumed pill in output header');
  assert.ok(childEl.compareDocumentPosition(outEl) & 4, 'yielded child appears BEFORE parent Output');
  assert.ok(outEl.compareDocumentPosition(q('.msg.is-reply')) & 4, 'parent Output appears BEFORE post-output human reply');
  // a child's own route draws only its own cards
  await drawSub('review/verify');
  assert.equal(c.querySelectorAll('.th-convo > .msg[data-child]').length, 0);
}
// a role-less thread root (stage C): a container card with its thread's takeaway and rolled-up diff, no output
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
  assert.equal(L.branchThread(t, 'th').messageCount, 1, 'the explorer\'s report is the one card; the waiting step is a status line');
  assert.equal(q('.th-deliverable'), null, 'a thread root has no Deliverable');
  const head = () => q('.msg.is-root');
  const noPlanner = (why) => {
    assert.equal(head().querySelector('.msg-head .msg-name').textContent, '支线');
    assert.equal(head().querySelector('.msg-id').textContent, 'th', why + ': the container is marked by its branch key');
    assert.ok(head().querySelector('.msg-avatar svg'), why + ': branch icon, not a role initial');
    assert.doesNotMatch(head().querySelector('.msg-head').textContent + head().querySelector('.msg-avatar').title, /planner/, why);
  };
  noPlanner('ready step');
  assert.equal(head().querySelectorAll('.msg-title').length, 1, 'one main line');
  assert.match(head().querySelector('.msg-main > .msg-title').textContent, /cache key is stale/, 'the takeaway is the main line');
  assert.equal(head().querySelector('.msg-head .msg-context').textContent, 'Fix the pipeline', 'the title is the head label');
  assert.equal(head().querySelector('.msg-step'), null, 'a container shows its branch key only');
  const im = t.items.find((i) => i.key === 'im'), ex = t.items.find((i) => i.key === 'ex');
  im.state = 'waiting'; ex.state = 'done';
  await draw(t, 'th');
  noPlanner('settled step');
  im.state = 'ready';
  await draw(t, 'th');
  assert.match(q('.msg.is-root .msg-main > .msg-attach:last-child .msg-diff').textContent, /1 file.*\+3.*−1/);
  assert.equal(c.querySelectorAll('.msg.is-output').length, 0, 'no synthetic output row');
  assert.equal(q('.msg-divider').textContent.trim(), '1 条消息');
  assert.equal(L.threadLink(t, L.itemByKey(t, 'th')).label, '1 条消息');
  const st = q('.th-convo > .msg.is-status[data-status="ready"][data-child="im"][data-card]');
  assert.ok(st.querySelector('.msg-avatar'), 'an unstarted step is a two-line card with an avatar');
  assert.match(st.querySelector('.msg-head').textContent, /实现.*就绪/);
  assert.equal(st.querySelector('.msg-title').textContent, 'Implement');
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
  assert.ok(q('.th-convo .msg[data-child="w/sub"]').compareDocumentPosition(live) & 4, 'child before the live output');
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
  assert.equal(q('.msg-divider').textContent.trim(), '3 条消息');
  assert.equal(q('.th-deliverable'), null);
  const out2 = q('.th-convo > .msg.is-output.is-done');
  assert.ok(out2, 'the output sits in .th-convo');
  assert.ok(q('.th-convo .msg[data-child="w/sub"]').compareDocumentPosition(out2) & 4, 'child before the output');
  assert.ok(out2.compareDocumentPosition(q('.th-convo .msg.is-reply')) & 4, 'a queued reply sorts below the output');
}
// t104 shape: three implement rounds and three review rounds under one root, two replies: 8 sibling cards in board
// order, no folded turn, no child row; the timeline's count, the divider and the cards agree
{
  const events = [], entries = [
    { id: 'e1', seq: 1, timestamp: 1, kind: 'msg', action: 'ITEM', author: 'claude-planner', key: 'impl', title: 'Implement', role: 'implementer' },
  ];
  const run = (key, seq, n) => {
    const role = key === 'impl' ? 'implementer' : 'reviewer';
    events.push({ id: 'run' + seq, seq, timestamp: seq, kind: 'event', action: 'AGENT_STARTED', item: key, role, author: role, session_id: 's-' + key });
    entries.push({ id: 'rep' + seq, seq: seq + 1, timestamp: seq + 1, kind: 'msg', action: 'REPORT', author: role, item: key, summary: { title: key + ' round ' + n, points: [] } });
    events.push({ id: 'fin' + seq, seq: seq + 2, timestamp: seq + 2, kind: 'event', action: 'AGENT_FINISHED', started: 'run' + seq, outcome: 'ok', session_id: 's-' + key, data: {} });
  };
  const reply = (seq) => entries.push({ id: 'say' + seq, seq, timestamp: seq, kind: 'msg', action: 'HUMAN_REPLY', author: 'Chuan', item: 'impl', summary: { title: 'note ' + seq, points: [] } });
  run('impl', 10, 1);
  entries.push({ id: 'e2', seq: 14, timestamp: 14, kind: 'msg', action: 'ITEM', author: 'blast', key: 'impl/review', title: 'Review', role: 'reviewer', parent: 'impl' });
  // a failed attempt of the same round stays light, on the card that follows it
  events.push({ id: 'run15', seq: 15, timestamp: 15, kind: 'event', action: 'AGENT_STARTED', item: 'impl/review', role: 'reviewer', session_id: 's-x' },
    { id: 'fin16', seq: 16, timestamp: 16, kind: 'event', action: 'AGENT_FINISHED', started: 'run15', outcome: 'error', session_id: 's-x', data: {} });
  run('impl/review', 20, 1); reply(30); run('impl', 40, 2); run('impl/review', 50, 2); reply(60); run('impl', 70, 3); run('impl/review', 80, 3);
  const item = (key, role, parent) => ({ key, title: parent ? 'Review' : 'Implement', role, parent, state: 'done', stored: 'done', after: [] });
  const t = { id: 't104', run: 'running', files: [], events, runs: [], turns: [{ entries }],
    items: [item('impl', 'implementer', null), item('impl/review', 'reviewer', 'impl')] };
  await draw(t, 'impl');
  const cards = [...c.querySelectorAll('.th-convo > [data-card]')];
  assert.deepEqual(cards.map(x => x.getAttribute('data-card')),
    ['impl:1', 'impl/review:2', 'impl:say30', 'impl:2', 'impl/review:3', 'impl:say60', 'impl:3', 'impl/review:4']);
  assert.deepEqual(cards.map(x => x.getAttribute('data-child')).filter(Boolean), ['impl/review', 'impl/review', 'impl/review']);
  assert.match(cards[1].querySelector('.msg-context').textContent, /Review/);
  assert.equal(cards[0].querySelector('.msg-context'), null, 'the root\'s own cards carry no step label');
  assert.equal(c.querySelector('.is-folded, .is-child, .th-nest, .th-deliverable'), null);
  const prior = cards[1].previousElementSibling.querySelector('.th-fold');
  assert.equal(cards[1].querySelector('span.th-turn').textContent, '第 2 轮');
  prior.click();
  await tick();
  assert.equal(prior.getAttribute('aria-expanded'), 'true');
  assert.match(q('.th-prior-body').textContent, /No diagnostic message was recorded/);
  assert.ok(cards[1].querySelector('.msg-title'));
  assert.equal(c.querySelectorAll('.th-prior').length, 1);
  assert.equal(q('.msg-divider').textContent.trim(), '8 条消息');
  assert.equal(L.threadCounts(t).impl.count, 8);
  assert.equal(L.threadLink(t, L.itemByKey(t, 'impl')).label, '8 条消息');
  assert.equal(L.branchRoot(t, 'impl/review'), 'impl');
  // a director's thread holds only its own records
  const d = JSON.parse(JSON.stringify(t));
  d.items.push({ key: 'planner', title: 'planner', role: 'planner', state: 'done', after: [] });
  d.items[0].parent = 'planner';
  assert.equal(L.branchRoot(d, 'impl/review'), 'impl');
  assert.deepEqual(L.branchThread(d, 'planner').items.map(i => i.key), ['planner']);
}
// A shared review is shown once while one step retries and another waits.
{
  const task = structuredClone(base);
  task.items.push({ key: 'group', state: 'waiting', review: { scope: 'group', reviewer: 'a' } });
  const review = task.turns[0].entries.find(e => e.id === 't1.2');
  const ruling = { id: 't1.37', prompt: 'Shared retry guidance' };
  for (const key of ['wait', 'run', 'a']) {
    Object.assign(L.itemByKey(task, key), { parent: 'group', transfer: { open: [review], ruling } });
  }
  L.itemByKey(task, 'a').role = 'reviewer';
  Object.assign(L.itemByKey(task, 'run').transfer, { owner: 'reviewer', dispositions: { 't1.26': 'verified' } });
  L.itemByKey(task, 'run').transfer.open = [review, { id: 't1.99', summary: { title: 'Separate issue' } }];
  L.itemByKey(task, 'run').transfer.pins = ['refs/t1/findings.md'];
  await draw(task, 'group');
  assert.match(c.textContent, /Phase 0 is done/);
  assert.doesNotMatch(c.textContent, /With reviewer|t1\.26 verified|Shared retry guidance|Next attempt|Separate issue/);
}
// One routing decision may be in several branches without becoming a child of any one.
{
  const task = JSON.parse(JSON.stringify(base));
  const ruling = { id: 't1.20', action: 'REPORT', item: 'planner@2', seq: 20, timestamp: 1400,
    summary: { title: 'Only check quantity', points: ['Verify refresh'] } };
  task.turns[0].entries.push(ruling);
  task.items.push({ key: ruling.item, role: 'planner', state: 'done', transfer: { scopes: ['blk', 'start'] } });
  const blocked = task.items.find(it => it.key === 'blk');
  blocked.transfer = { owner: 'human', ruling, open: [{ id: 't1.10', summary: { title: 'Quantity lost' } }] };
  const planned = L.composerModel({ ...task, run: 'paused' }, { ...blocked, review_state: 'planner' });
  assert.equal(planned.visible, false);
  assert.deepEqual(L.composerRequest('retry', '', planned), { endpoint: 'retry', body: {} });
  blocked.review_state = 'human';
  const comp = L.composerModel(task, blocked);
  assert.equal(comp.visible, false);
  assert.equal(L.composerRequest('retry', ' ', { needNote: true }), null);
  assert.deepEqual(L.composerRequest('retry', 'Fix it', comp), { endpoint: 'retry', body: { note: 'Fix it' } });
  await draw(task, 'blk');
  assert.doesNotMatch(c.textContent, /With human|Quantity lost/);
  assert.equal(q('.th-route').getAttribute('data-card'), 'planner@2:routing');
  blocked.transfer = { owner: 'human', ruling };
  await draw(task, 'blk');
  assert.equal(L.branchThread(task, 'start').cards[0].id, 'planner@2:routing');
  assert.equal(L.branchThread(task, 'a').cards.some(card => card.kind === 'routing'), false);
  assert.deepEqual(L.branchThread(task, 'blk').items.map(it => it.key), ['blk']);
  const local = structuredClone(task);
  const planner = L.itemByKey(local, ruling.item);
  const report = local.turns[0].entries.find(e => e.id === ruling.id);
  report.retry = ['blk'];
  const covered = () => !!L.storyItems(local).byKey[planner.key].covered;
  assert.equal(covered(), false, 'cross-branch coordination stays on the timeline');
  planner.transfer.scopes = ['blk'];
  assert.equal(covered(), true);
  await draw(local, 'blk');
  assert.equal(q('.th-route'), null);
  const decision = q('.msg[data-card="planner@2:routing"]');
  assert.match(decision.textContent, /规划/i);
  assert.match(decision.textContent, /Only check quantity/);
  assert.match(decision.textContent, /Verify refresh/);
  assert.equal(c.textContent.split('Verify refresh').length, 2);
  report.close = true;
  assert.equal(covered(), false, 'a closing report stays on the timeline');
  delete report.close;
  report.flow_id = 'f1';
  assert.equal(covered(), false, 'a new plan stays on the timeline');
  const assigned = JSON.parse(JSON.stringify(task));
  assigned.items.find(it => it.key === 'blk').transfer = { owner: 'reviewer', recipient: 'blk/review' };
  assigned.turns[0].entries.push({ action: 'STALE_REPORT', item: 'blk', id: 't1.21', seq: 21,
    summary: { title: 'Old constraint' } });
  await draw(assigned, 'blk');
  assert.match(c.textContent, /Superseded review · t1.21.*Old constraint/);
  assert.doesNotMatch(c.textContent, /Preview context/);
  assigned.items.find(it => it.key === 'blk').transfer.pins = ['refs/t1/proof.md'];
  await draw(assigned, 'blk');
  assert.doesNotMatch(c.textContent, /With reviewer|Next attempt/);
  let sent;
  ctx.reviewFiles = ['refs/t1/proof.md'];
  ctx.reviewAction = async (item, ...args) => { sent = [item.key, ...args]; return false; };
  await draw(task, 'blk');
  const panel = q('[data-review=blk]');
  panel.querySelector('[data-act=retry]').click(); await tick();
  const pin = panel.querySelector('select');
  pin.value = 'refs/t1/proof.md';
  pin.dispatchEvent(new Event('change'));
  const box = panel.querySelector('textarea');
  box.value = 'check totals';
  box.dispatchEvent(new Event('input'));
  await tick();
  panel.querySelector('[data-act=confirm]').click();
  await tick();
  assert.deepEqual(sent, ['blk', 'retry', 'check totals', ['refs/t1/proof.md']]);
  assert.equal(pin.value, 'refs/t1/proof.md');
  assert.equal(panel.querySelector('textarea').value, 'check totals');
  assert.ok(panel.querySelector('[role=alert]'));
  delete ctx.reviewAction;
}
// run health: only warning badges on the run's output and its failed attempt, the cost bar of an item that ran twice
{
  const health = (category, warnings, extra = {}) => ({ category, warnings, ...extra });
  const one = { ...base, runs: [{ started: 't1#1', item: 'a', cost_usd: 0.5, health: health('first', ['session_snowball'], {
    prompt_sections: { materials: 40 }, refs_read: [{ path: 'refs/t1/a.diff', reads: 2, chars: 30000 }] }) }] };
  await draw(one, 'a');
  assert.equal(q('.th-deliverable .msg-head [data-warning="session_snowball"]').textContent, 'session snowball');
  assert.equal(q('.rh-details, .rh-run'), null);
  assert.doesNotMatch(c.textContent, /Run context/);
  assert.equal(q('.rh-cost'), null, 'one run: no cost bar');
  const two = { ...base, runs: [
    { started: 't1#4', item: 'retry', cost_usd: 1, health: health('first', ['ref_storm']) },
    { started: 't1#6', item: 'retry', cost_usd: 1, health: health('rework', []) }] };
  await draw(two, 'retry');
  assert.deepEqual([...c.querySelectorAll('.rh-seg')].map(s => s.style.width), ['50%', '50%', '0%']);
  if (!q('.th-prior-body')) { q('.th-prior .th-fold').click(); await tick(); await draw(two, 'retry'); }
  assert.ok(q('.th-prior-body [data-warning="ref_storm"]'), 'badge on the earlier attempt');
}
console.log('ITEMCARD OK');
process.exit(0);
