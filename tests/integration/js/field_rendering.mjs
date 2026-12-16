import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="main"></div><div id="thread"></div><div id="panel"></div>', { url: 'http://localhost' });
globalThis.window = dom.window; globalThis.document = dom.window.document;
globalThis.localStorage = dom.window.localStorage;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const L = await import(S + '/app/lib/index.js');
const { expand, PANELS_KEY } = await import(S + '/app/store.js');
const ui = window.blastUI, tick = () => new Promise(r => setTimeout(r, 0));
const main = document.getElementById('main'), thread = document.getElementById('thread'), panel = document.getElementById('panel');
const files = [], diffs = [];
const ctx = { openItem() {}, openFile: p => files.push(p), fileModel: f => ({ ...f, key: f.path, interactive: true }),
  openDiff: k => diffs.push(k), copyText() {} };
const field = (name, type = 'text', extra = {}) => ({ name, type, fill: 'agent', ...extra });
const cases = [
  ['reviewer', [field('verdict', 'choice', { core: true, halt_on: ['fail'] }), field('findings', 'text', { display: 'body' })], { verdict: 'fail', findings: '### Evidence\n- **Problem**: hidden detail.' }, null, null],
  ['explorer', [field('recommendation', 'choice', { halt_on: ['rework', 'stop'], display: 'chip' }), field('scope'), field('findings', 'text', { display: 'body' })], { recommendation: 'proceed', scope: 'Inventory only', findings: 'Inventory is complete.' }, 'recommendation', 'pass'],
  ['discussant', [field('stance', 'text', { display: 'compact' }), field('changed_mind', 'choice', { tones: { yes: 'warn', no: '' } }), field('arguments')], { stance: 'Use the shared renderer.\nKeep this second line in the panel.', changed_mind: 'yes', arguments: 'The supporting argument.' }, null, null],
  ['chair', [field('topic', 'text', { fill: 'creator', value: 'Locked meeting topic' }), field('decision', 'text', { display: 'compact' }), field('rationale'), field('dissent')],
    { topic: 'Locked meeting topic', decision: 'Proceed with the plan.', rationale: '### Rationale\nUse shared fields.', dissent: 'A minority concern.\nA second concern.' }, null, null],
  ['implementer', [field('files', 'ref', { fill: 'creator', kind: 'file', value: ['calc.py'] }), field('pr', 'ref', { kind: 'pr' }), field('tests', 'text', { display: 'compact' }), field('test_stats', 'text', { display: 'compact', summary_of: 'tests' })],
    { files: ['calc.py'], pr: '128', tests: '### Tests\n`node field_rendering.mjs`: 8 passed, 0 failed.\n- Checks rich text and inspection.' }, 'pr', 'pr'],
];
const keyOf = role => role === 'chair' ? 'chair-work' : role;
const items = cases.map(([role, fields, values]) => ({ key: keyOf(role), title: role + ' work', role, state: 'done', stored: 'done', after: [],
  form: { fields, values }, git: role === 'reviewer' ? { files: [{ path: 'calc.py', added: 2, deleted: 1 }], added: 2, deleted: 1, diff_ref: 'refs/tFields/reviewer.diff' } : null }));
const task = { id: 'tFields', run: 'paused', items, events: [], refs: [], turns: [{ entries: items.flatMap((it, i) => [
  { id: 'tFields.' + (i * 2 + 1), seq: i * 2 + 1, timestamp: 1000 + i, kind: 'msg', action: 'ITEM', key: it.key, role: it.role, title: it.title },
  { id: 'tFields.' + (i * 2 + 2), seq: i * 2 + 2, timestamp: 1100 + i, kind: 'msg', action: 'REPORT', item: it.key, author: it.role, summary: { title: 'Completed ' + it.role + ' work.', points: [] } },
]) }] };
const artifacts = [{ path: 'refs/tFields/evidence.md', item: 'reviewer', kind: 'doc' }];
async function draw(role) {
  const key = keyOf(role);
  const it = L.itemByKey(task, key), story = L.storyItems(task);
  const block = story.past.concat(story.future).find(b => b.kind === 'block' && b.it.key === key);
  ui.renderStream(main, { taskId: task.id, blocks: [{ key, kind: 'story', model: L.renderStoryBlock(task, block).model }], ctx });
  ui.renderItemView(thread, { task, item: it, thread: L.itemThread(task, key), ctx });
  ui.renderRightTimeline(panel, { taskId: task.id, openKey: key, rows: [], context: L.inputContext(task, key),
    outputs: L.outputContext(task, key, artifacts), onOpenFile: ctx.openFile, onOpenDiff: ctx.openDiff });
  await tick();
}
for (const [role, , values, chip, cls] of cases) {
  await draw(role);
  for (const view of [main, thread]) {
    if (chip === 'pr' && view === thread) assert.ok(view.querySelector('[data-field="pr"] .ref-chip.is-pr'));
    else if (chip) assert.ok(view.querySelector('[data-field="' + chip + '"].is-' + cls), role + ': semantic chip in both views');
    for (const name of ['arguments', 'rationale', 'dissent']) {
      assert.equal(view.querySelector('[data-field="' + name + '"]'), null, name + ': full output belongs in the right panel only');
    }
    for (const name of ['topic', 'files']) assert.equal(!!view.querySelector('[data-input="' + name + '"]'), name in values);
    if (values.findings) assert.equal(view.querySelector('.msg-body-field[data-field="findings"]').textContent.trim(),
      L.renderRich(values.findings).replace(/<[^>]+>/g, '').trim(), 'findings remain message content in both views');
    if (values.findings && view.querySelector('.msg-outcomes')) assert.ok(view.querySelector('[data-field="findings"]').compareDocumentPosition(view.querySelector('.msg-outcomes')) & 4, 'outcome metadata follows findings');
  }
  assert.equal(main.querySelector('.msg-thread-preview .msg-chip'), null, 'outcome chips never mix with main message content');
  if (values.tests) {
    assert.equal(main.querySelector('.msg-outcomes [data-field="tests"] .msg-field-preview').textContent, values.tests.split('\n')[0]);
    assert.doesNotMatch(main.querySelector('.msg-outcomes').textContent, /8 passed/);
    assert.equal(thread.querySelector('[data-field="tests"]'), null, 'the thread does not list test details');
  }
  if (role === 'discussant') {
    assert.equal(main.querySelector('.msg-field-preview').textContent, values.stance.split('\n')[0]);
    assert.doesNotMatch(main.textContent, /Keep this second line/);
  }
  const outNames = [...panel.querySelectorAll('.rt-out .rt-field')].map(n => n.dataset.field);
  const inNames = [...panel.querySelectorAll('.rt-ctx .rt-field')].map(n => n.dataset.field);
  assert.deepEqual(outNames, L.fieldRows(L.itemByKey(task, keyOf(role))).map(r => r.f.name));
  assert.deepEqual(inNames, L.fieldRows(L.itemByKey(task, keyOf(role)), true).map(r => r.f.name));
}
for (const [role, name, value, cls] of [
  ['explorer', 'recommendation', 'rework', 'warn'],
  ['explorer', 'recommendation', 'stop', 'warn'],
]) {
  L.itemByKey(task, role).form.values[name] = value;
  await draw(role);
  assert.ok(main.querySelector('[data-field="' + name + '"].is-' + cls));
  assert.ok(thread.querySelector('[data-field="' + name + '"].is-' + cls));
}
L.itemByKey(task, 'discussant').form.values.changed_mind = 'no';
await draw('discussant');
assert.equal(main.querySelector('[data-field="changed_mind"]'), null, 'changed_mind without display:chip is not shown as a header pill');
L.itemByKey(task, 'implementer').form.values.pr = 'https://github.com/example/demo/pull/128';
await draw('implementer');
assert.equal(main.querySelector('.msg-chip.is-pr a').href, 'https://github.com/example/demo/pull/128');
assert.equal(main.querySelector('.msg-chip.is-pr code').textContent, '128');
const implReport = task.turns[0].entries.find(e => e.item === 'implementer');
implReport.refs = [{ type: 'pr', value: 'https://github.com/example/demo/pull/128' },
  { type: 'commit', value: 'abc1234' }, { type: 'commit', value: 'abc1234' }];
await draw('implementer');
for (const view of [main, thread, panel]) {
  assert.equal(view.querySelectorAll('.ref-chip.is-commit').length, 1, 'a report commit appears once');
}
assert.equal(main.querySelectorAll('.ref-chip.is-pr').length, 1, 'a legacy PR field already represents its ref');
const sha = 'abcd1234'.repeat(5);
const copied = [];
ctx.copyText = value => copied.push(value);
implReport.refs = [{ type: 'commit', relation: 'report', value: sha }];
const impl = L.itemByKey(task, 'implementer');
impl.refs = [{ type: 'task', value: 't12' }];
impl.git = { files: [{ path: 'a.py' }], diff_ref: 'refs/impl.diff' };
await draw('implementer');
for (const view of [main, thread]) {
  const footer = view.querySelector('.msg-main > .msg-attach:last-child:has(.is-commit)');
  assert.ok(footer.querySelector('.msg-diff'));
  assert.ok(view.querySelector('.msg-attach [data-input="files"] .file-link'));
  assert.equal(footer.querySelector('.is-commit code').textContent, sha.slice(0, 8));
  footer.querySelector('button.is-commit').click();
  assert.ok(view.querySelector('.msg-main > .msg-attach:last-child .ref-chip.is-task'));
}
assert.deepEqual(copied, [sha, sha]);
assert.ok(main.querySelector('.msg-main > .msg-context').compareDocumentPosition(main.querySelector('.msg-attach')) & 4);
impl.refs = [];
impl.git = null;
implReport.refs = [{ type: 'pr', value: 'https://github.com/example/demo/pull/128' }];
delete L.itemByKey(task, 'implementer').form.values.pr;
await draw('implementer');
for (const view of [main, thread, panel]) {
  assert.equal(view.querySelector('.ref-chip.is-pr').href, 'https://github.com/example/demo/pull/128');
}
await draw('reviewer');
const row = name => panel.querySelector('.rt-field[data-field="' + name + '"]');
const head = name => row(name).querySelector('button');
assert.ok(row('findings'), 'the inspector includes body fields');
assert.equal(main.querySelector('.msg-head .msg-chip[data-field="verdict"]'), null, 'verdict without display:chip is not shown in the header');
main.querySelector('.msg-attach .msg-diff').click();
assert.equal(head('verdict'), null);
assert.equal(row('verdict').querySelector('.rt-field-preview').textContent, 'fail');
await draw('chair');
assert.equal(head('rationale').getAttribute('aria-expanded'), 'false');
head('rationale').click();
await tick();
assert.equal(row('rationale').querySelector('.rt-field-preview'), null);
assert.match(row('rationale').querySelector('.rt-field-body .rich-h').textContent, /Rationale/);
assert.equal(head('topic'), null, 'short locked input has no toggle');
assert.equal(row('topic').querySelector('.rt-field-lock').textContent, 'locked');
head('dissent').click();
await tick();
assert.ok(row('rationale').querySelector('.rt-field-body') && row('dissent').querySelector('.rt-field-body'), 'multiple fields stay open');
assert.equal(expand.peek('field:tFields:chair-work:rationale'), true);
expand.flush();
assert.equal(JSON.parse(localStorage.getItem(PANELS_KEY)).open['field:tFields:chair-work:rationale'], true);
head('rationale').click();
await tick();
assert.equal(row('rationale').querySelector('.rt-field-body'), null);
assert.match(row('rationale').querySelector('.rt-field-preview').textContent, /^Rationale/, 'a collapsed preview drops markdown markers');
await draw('reviewer');
panel.querySelector('.rt-out .is-diff').click();
panel.querySelector('.rt-out .is-doc').click();
assert.deepEqual(diffs, ['reviewer', 'reviewer'], 'the trailing main Diff and Output Diff use the same Changes callback');
assert.deepEqual(files, ['refs/tFields/evidence.md'], 'opening fields never invokes the file callback');
await draw('implementer');
assert.equal(head('tests').getAttribute('aria-expanded'), 'true', 'selected tests show their details without an extra click');
assert.equal(row('tests').querySelector('.rich-h').textContent, 'Tests');
assert.match(row('tests').querySelector('.rt-field-body').textContent, /8 passed, 0 failed/);
head('tests').click(); await tick();
assert.equal(row('tests').querySelector('.rt-field-body'), null);
expand.flush();
assert.equal(JSON.parse(localStorage.getItem(PANELS_KEY)).open['field:tFields:implementer:tests'], false);
assert.equal(row('files').dataset.locked, 'true');
head('files').click();
await tick();
row('files').querySelector('.file-link').click();
assert.equal(files.at(-1), 'calc.py', 'expanded ref fields use the existing file viewer');
await draw('reviewer');
assert.ok(row('findings'));
assert.ok(!row('verdict').querySelector('.rt-io-ic, .rt-field-body'));
await draw('implementer');
assert.equal(head('tests').getAttribute('aria-expanded'), 'false', 'an explicit tests fold survives switching items');
const implementer = L.itemByKey(task, 'implementer'), savedForm = implementer.form;
implementer.form = { values: { tests: 'Not run: the test environment is unavailable.' } };
expand.delete('field:tFields:implementer:tests');
await draw('implementer');
assert.match(row('tests').querySelector('.rt-field-body').textContent, /Not run: the test environment is unavailable/, 'legacy reports without a field schema retain the exact test details');
implementer.form = savedForm;
expand.delete('field:tFields:implementer:tests');
const savedTests = implementer.form.values.tests;
implementer.form.values.test_stats = '8 passed, 0 failed';
await draw('implementer');
assert.equal(thread.querySelector('[data-field="tests"], [data-field="test_stats"]'), null, 'test details stay in the right panel');
{
  const view = main;
  assert.match(view.querySelector('.msg-outcomes [data-field="test_stats"]').textContent, /8 passed, 0 failed/);
  assert.equal(view.querySelector('.msg-outcomes [data-field="tests"]'), null, 'explicit stats replace the summarized preview, not the detailed tests');
}
// the panel shows one row for both: the stats line, the details behind it
assert.equal(row('test_stats'), null);
assert.equal(head('tests').getAttribute('aria-expanded'), 'false');
assert.equal(row('tests').querySelector('.rt-field-preview').textContent, '8 passed, 0 failed');
head('tests').click(); await tick();
assert.match(row('tests').querySelector('.rt-field-body').textContent, /node field_rendering.mjs/);
implementer.form.values.tests = { type: 'file', value: 'refs/tFields/tests.md', preview: '### Tests\n| cut off…' };
await draw('implementer');
assert.equal(row('tests').querySelector('[aria-expanded]'), null, 'a stored file holds the details: nothing to unfold');
assert.equal(row('tests').querySelector('.rt-field-preview').textContent, '8 passed, 0 failed');
assert.doesNotMatch(row('tests').textContent, /cut off/);
row('tests').querySelector('.file-link').click();
assert.equal(files.at(-1), 'refs/tFields/tests.md');
implementer.form.values.tests = savedTests;
expand.delete('field:tFields:implementer:tests');
implementer.form.values.test_stats = '';
await draw('implementer');
assert.equal(main.querySelector('[data-field="test_stats"]'), null);
assert.equal(main.querySelector('[data-field="tests"] .msg-field-preview').textContent, '### Tests');
implementer.form.values.tests = 'Not run: environment unavailable.\nNo test results exist.';
await draw('implementer');
assert.match(main.querySelector('[data-field="tests"]').textContent, /Not run: environment unavailable/);
assert.doesNotMatch(main.querySelector('[data-field="tests"]').textContent, /passed|0 failed/);
implementer.form.values.tests = '';
await draw('implementer');
assert.equal(main.querySelector('[data-field="tests"]'), null, 'empty tests create no summary');
implementer.form.values.tests = savedTests;
const explorer = L.itemByKey(task, 'explorer'), savedFindings = explorer.form.values.findings;
const union = [{ text: { len_lt: 200 } }, { file: { exists_in: 'refs' } }];  // FINDINGS_TYPE as the server serves it
explorer.form.fields.find(f => f.name === 'findings').type = union;
explorer.form.values.findings = { type: 'file', value: 'refs/tFields/findings.md', preview: 'Stored findings preview.', chars: 900 };
const explorerReport = task.turns[0].entries.find(e => e.action === 'REPORT' && e.item === 'explorer');
explorerReport.form = { ...explorer.form.values };   // the REPORT record carries the form too
await draw('explorer');
for (const [view, root] of [['main timeline', main], ['subthread', thread]]) {
  const link = root.querySelector('.msg-attach:last-child [data-field="findings"] .file-link');
  assert.ok(link, `a findings file value is a file link in the ${view}`);
  assert.equal(link.dataset.path, 'refs/tFields/findings.md');
  assert.match(root.querySelector('[data-field="findings"]').textContent, /Stored findings preview\./, `the ${view} shows the preview`);
  assert.equal(root.querySelector('[data-field="findings"] .msg-text'), null, `the ${view} does not render the file as prose`);
}
main.querySelector('[data-field="findings"] .file-link').click();
assert.equal(files.at(-1), 'refs/tFields/findings.md', 'the findings link opens the existing file panel');
explorer.form.values.findings = explorerReport.form.findings = 'refs/tFields/findings.md';
await draw('explorer');
assert.equal(main.querySelector('[data-field="findings"] .file-link'), null, 'a text value that names a path stays text');
delete explorerReport.form;
explorer.form.values.findings = savedFindings;
// right column: a file-typed value is a RefChip when collapsed (task Input, item Output, item Input), never JSON
const fileRow = { kind: 'field', item: 'explorer', name: 'findings', value: { type: 'file', value: 'refs/tFields/findings.md', preview: 'Stored findings preview.' }, field: { name: 'findings' } };
for (const [scope, openKey] of [['task Input', ''], ['item Output', 'explorer']]) {
  ui.renderRightTimeline(panel, { taskId: task.id, openKey, rows: [], context: [{ ...fileRow, locked: true }], outputs: [fileRow], onOpenFile: ctx.openFile });
  await tick();
  if (!openKey) assert.ok(!panel.querySelector('.rt-out'));
  for (const sel of openKey ? ['.rt-out', '.rt-ctx'] : ['.rt-ctx']) {
    const f = panel.querySelector(sel + ' .rt-field[data-field="findings"]');
    assert.ok(f, `${scope} ${sel} lists findings`);
    const chip = f.querySelector('.rt-field-chip .ref-chip.is-file .file-link');
    assert.ok(chip, `${scope} ${sel}: collapsed file value is a RefChip`);
    assert.equal(chip.dataset.path, 'refs/tFields/findings.md');
    assert.doesNotMatch(f.textContent, /\{|"type"/, `${scope} ${sel}: no JSON`);
    assert.equal(f.querySelector('.rt-field-preview').textContent, 'Stored findings preview.', `${scope} ${sel}: preview`);
    chip.click();
    assert.equal(files.at(-1), 'refs/tFields/findings.md', `${scope} ${sel}: chip opens the file`);
    f.querySelector('button.rt-field-head').click();
    await tick();
    assert.ok(panel.querySelector(sel + ' .rt-field[data-field="findings"] .rt-field-body .file-link'), `${scope} ${sel}: expanded still a file link`);
    panel.querySelector(sel + ' .rt-field[data-field="findings"] button.rt-field-head').click();
    await tick();
  }
}
const all = L.outputContext(task, '', artifacts).filter(r => r.kind === 'field');
assert.ok(all.some(r => r.item === 'discussant' && r.name === 'arguments'), 'main-view Output retains every item detail with attribution');
assert.ok(all.some(r => r.name === 'findings'), 'task-wide Output includes findings');
assert.ok(all.some(r => r.name === 'recommendation'), 'task-wide Output includes chip fields');
ui.renderRightTimeline(panel, { taskId: task.id, openKey: '', rows: [], context: [], outputs: all, onOpenFile: ctx.openFile });
await tick();
assert.equal(panel.querySelector('.rt-io-card'), null, 'clearing selection removes output even with task-wide fields');
ui.renderRightTimeline(panel, { taskId: 'empty', rows: [], context: [], outputs: [] });
await tick();
assert.equal(panel.querySelector('.rt-io-card'), null);
// a picked round: its own prompt, report fields, files and diff; never another round's
{
  const ev = (seq, action, x) => ({ id: 'tR#' + seq, seq, kind: 'event', action, item: 'impl', timestamp: 2000 + seq, ...x });
  const msg = (seq, action, x) => ({ id: 'tR.' + seq, seq, kind: 'msg', action, item: 'impl', timestamp: 2000 + seq, author: 'implementer', summary: { title: action + ' ' + seq, points: [] }, ...x });
  const git = (extra) => ({ diff_ref: 'refs/tR/impl.diff', files: [{ path: 'a.py' }], added: 5, deleted: 1, turn_files: 1, ...extra });
  const rounds = { id: 'tR', run: 'paused', refs: [], items: [{ key: 'impl', title: 'Impl', role: 'implementer', state: 'done', after: [], git: git(),
    form: { fields: [field('tests', 'text', { display: 'compact' })], values: { tests: 'round three' } } }],
    turns: [{ entries: [
      msg(2, 'REPORT', { form: { tests: 'round one' }, refs: [{ type: 'file', value: 'refs/tR/one.md' }] }),
      msg(5, 'HUMAN_REPLY', { author: 'human' }),
      msg(8, 'REPORT', { form: { tests: 'round two' }, refs: [
        { type: 'commit', value: 'abc1234' }, { type: 'file', value: 'refs/tR/impl.turn-2.diff' }] }),
      msg(12, 'REPORT', { form: { tests: 'round three' }, refs: [{ type: 'file', value: 'refs/tR/three.md' }] }),
    ] }],
    events: [
      ev(1, 'AGENT_STARTED', { prompt_ref: 'refs/tR/p-1.md' }), ev(3, 'AGENT_FINISHED', { started: 'tR#1', outcome: 'ok', data: { git: git() } }),
      ev(6, 'AGENT_STARTED', { prompt_ref: 'refs/tR/p-2.md' }), ev(9, 'AGENT_FINISHED', { started: 'tR#6', outcome: 'ok', data: { git: git({ turn_diff_ref: 'refs/tR/impl.turn-2.diff' }) } }),
      ev(10, 'AGENT_STARTED', { prompt_ref: 'refs/tR/p-3.md' }), ev(13, 'AGENT_FINISHED', { started: 'tR#10', outcome: 'ok', data: { git: git({ turn_diff_ref: 'refs/tR/impl.turn-2.diff', turn_files: 0 }) } }),
    ] };
  const cards = L.branchThread(rounds, 'impl').cards;
  const pick = n => { const card = cards.find(c => c.id === 'impl:' + n); return { turn: n, card }; };
  const io = sel => ({ input: L.inputContext(rounds, 'impl', sel), out: L.outputContext(rounds, 'impl', [], sel) });
  for (const [n, value, files] of [[1, 'round one', ['refs/tR/one.md']], [2, 'round two', []], [3, 'round three', ['refs/tR/three.md']]]) {
    const { input, out } = io(pick(n));
    assert.deepEqual(input.filter(c => c.kind === 'prompt').map(c => c.path), ['refs/tR/p-' + n + '.md']);
    assert.deepEqual(out.filter(o => o.kind === 'field').map(o => o.value), [value]);
    assert.deepEqual(out.filter(o => o.kind === 'file').map(o => o.path), files);
  }
  assert.deepEqual(io(pick(2)).out.filter(o => o.kind === 'ref').map(o => o.ref.value), ['abc1234']);
  assert.ok(!io(pick(3)).out.some(o => o.kind === 'ref'));
  const diff = n => io(pick(n)).out.find(o => o.kind === 'diff');
  assert.equal(diff(1), undefined, 'historical turn cannot use the mutable item-level diff');
  assert.equal(diff(2).path, 'refs/tR/impl.turn-2.diff');
  assert.equal(diff(3), undefined, 'a run that changed nothing does not claim the earlier turn diff');
  const reply = cards.find(c => c.kind === 'reply');
  assert.deepEqual(io({ turn: null, card: reply }), { input: [], out: [] }, 'a reply has no prompt and no diff');
  assert.equal(L.inputContext(rounds, 'impl').filter(c => c.kind === 'prompt').length, 3, 'nothing picked: every prompt');
  const opened = [];
  const draw = async n => {
    ui.renderRightTimeline(panel, { taskId: 'tR', openKey: 'impl', rows: [], context: io(pick(n)).input, outputs: io(pick(n)).out,
      onOpenFile: p => opened.push(p), onOpenDiff: k => opened.push('item:' + k) });
    await tick();
    panel.querySelector('.rt-out .is-diff').click();
    return panel.querySelector('.rt-out .is-diff').textContent;
  };
  assert.equal(L.outputContext(rounds, 'impl', [])[0].kind, 'diff', 'whole item still has its cumulative diff');
  assert.doesNotMatch(await draw(2), /cumulative/);
  assert.equal(opened.at(-1), 'refs/tR/impl.turn-2.diff');
}
// records without a schema: the legacy names still drive the panel and the message
{
  const legacy = { key: 'old', state: 'done', form: { values: { findings: 'f', recommendation: 'stop', scope: 's', tests: 't', test_stats: '1 passed' } } };
  const t = { id: 'tL', items: [legacy], events: [], turns: [], refs: [] };
  const out = L.outputContext(t, 'old', []);
  assert.deepEqual(out.map(r => [r.name, !!r.summarized]), [['findings', false], ['recommendation', false], ['scope', false], ['tests', true], ['test_stats', false]]);
  const rows = L.fieldRows(legacy);
  assert.deepEqual(rows.filter(r => L.isBodyField(r.f)).map(r => r.f.name), ['findings']);
  assert.deepEqual(L.dropSummarized(rows.filter(r => L.isCompactField(r.f))).map(r => r.f.name), ['recommendation', 'test_stats']);
}
// A current dashboard projection has neither the legacy title nor the combined form.
{
  const review = L.itemByKey(task, 'reviewer');
  review.headline = 'Check bounds';
  review.input_prompt = '# Check bounds\n\nLook at **zero**.';
  review.input_form = { fields: [{ name: 'lang', type: 'text', fill: 'input' }], values: { lang: 'Python' } };
  review.output_form = review.form;
  delete review.title;
  delete review.form;
  await draw('reviewer');
  assert.equal(main.querySelector('.msg-head .msg-context'), null);
  const prompt = main.querySelector('.msg-main > .msg-title ~ .msg-context');
  assert.equal(prompt.textContent, review.headline);
  assert.ok(prompt.querySelector('svg'));
  assert.equal(thread.querySelector('.msg.is-root .msg-title').textContent, review.headline);
  assert.equal(thread.textContent.split(review.headline).length, 2, 'one instruction headline');
  assert.match(thread.querySelector('.th-card-in').textContent, /Look at zero/);
  assert.equal(main.querySelector('[data-input="lang"]'), null, 'timeline cards hide the shared lang input');
  assert.match(thread.querySelector('[data-input="lang"]').textContent, /Python/);
  assert.deepEqual([...panel.querySelectorAll('.rt-sec span:first-child')].map(e => e.textContent),
    ['Input Prompt', 'Input Form', 'Output Form', 'References']);
  assert.match(panel.querySelector('.rt-instruction').textContent, /Look at zero/);
  assert.match(panel.querySelector('[data-field="lang"]').textContent, /Python/);
  assert.equal(panel.querySelector('.rt-out [data-field="lang"]'), null);
}
console.log('FIELD RENDERING OK');
