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
  ['reviewer', [field('verdict', 'choice'), field('findings')], { verdict: 'fail', findings: '### Evidence\n- **Problem**: hidden detail.' }, 'verdict', 'fail'],
  ['explorer', [field('recommendation', 'choice'), field('findings')], { recommendation: 'proceed', findings: 'Inventory is complete.' }, 'recommendation', 'pass'],
  ['discussant', [field('stance'), field('changed_mind', 'choice'), field('arguments')], { stance: 'Use the shared renderer.\nKeep this second line in the panel.', changed_mind: 'yes', arguments: 'The supporting argument.' }, 'changed_mind', 'warn'],
  ['chair', [field('topic', 'text', { fill: 'creator', value: 'Locked meeting topic' }), field('decision'), field('rationale'), field('dissent')],
    { topic: 'Locked meeting topic', decision: 'Proceed with the plan.', rationale: '### Rationale\nUse shared fields.', dissent: 'A minority concern.' }, null, null],
  ['implementer', [field('files', 'ref', { fill: 'creator', kind: 'file', value: ['calc.py'] }), field('pr', 'ref', { kind: 'pr' }), field('tests')],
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
    if (chip) assert.ok(view.querySelector('[data-field="' + chip + '"].is-' + cls), role + ': semantic chip in both views');
    for (const name of ['arguments', 'rationale', 'dissent', 'topic', 'files']) {
      assert.equal(view.querySelector('[data-field="' + name + '"]'), null, name + ': no detailed field outside the panel');
    }
    if (values.findings) assert.equal(view.querySelector('.msg-body-field[data-field="findings"]').textContent.trim(),
      L.renderRich(values.findings).replace(/<[^>]+>/g, '').trim(), 'findings remain message content in both views');
    if (values.findings) assert.ok(view.querySelector('[data-field="findings"]').compareDocumentPosition(view.querySelector('.msg-outcomes')) & 4, 'outcome metadata follows findings');
  }
  assert.equal(main.querySelector('.msg-thread-preview .msg-chip'), null, 'outcome chips never mix with main message content');
  if (values.tests) for (const view of [main, thread]) {
    assert.equal(view.querySelector('.msg-outcomes [data-field="tests"] .msg-field-preview').textContent, values.tests.split('\n')[0], 'legacy tests use their verbatim first line, not invented counts');
    assert.doesNotMatch(view.querySelector('.msg-outcomes').textContent, /8 passed/);
  }
  if (role === 'discussant') {
    assert.equal(main.querySelector('.msg-field-preview').textContent, values.stance.split('\n')[0]);
    assert.doesNotMatch(main.textContent, /Keep this second line/);
  }
  const outNames = [...panel.querySelectorAll('.rt-out .rt-field')].map(n => n.dataset.field);
  const inNames = [...panel.querySelectorAll('.rt-ctx .rt-field')].map(n => n.dataset.field);
  assert.deepEqual(outNames, L.fieldRows(L.itemByKey(task, keyOf(role))).filter(r => !L.isBodyField(r.f)).map(r => r.f.name));
  assert.deepEqual(inNames, L.fieldRows(L.itemByKey(task, keyOf(role)), true).map(r => r.f.name));
}
for (const [role, name, value, cls] of [
  ['reviewer', 'verdict', 'pass', 'pass'],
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
assert.equal(main.querySelector('[data-field="changed_mind"]').className, 'msg-chip', 'changed_mind=no is neutral');
L.itemByKey(task, 'implementer').form.values.pr = 'https://github.com/example/demo/pull/128';
await draw('implementer');
assert.equal(main.querySelector('.msg-chip.is-pr a').href, 'https://github.com/example/demo/pull/128');
assert.equal(main.querySelector('.msg-chip.is-pr code').textContent, '128');
await draw('reviewer');
const row = name => panel.querySelector('.rt-field[data-field="' + name + '"]');
const head = name => row(name).querySelector('button');
assert.equal(row('findings'), null, 'findings are not duplicated in Output');
assert.ok(main.querySelector('.msg-attach .msg-outcomes'));
main.querySelector('.msg-attach .msg-diff').click();
head('verdict').click();
await tick();
await draw('chair');
assert.equal(head('rationale').getAttribute('aria-expanded'), 'false');
head('rationale').click();
await tick();
assert.match(row('rationale').querySelector('.rt-field-body .rich-h').textContent, /Rationale/);
head('dissent').click();
await tick();
assert.ok(row('rationale').querySelector('.rt-field-body') && row('dissent').querySelector('.rt-field-body'), 'multiple fields stay open');
assert.equal(expand.peek('field:tFields:chair-work:rationale'), true);
expand.flush();
assert.equal(JSON.parse(localStorage.getItem(PANELS_KEY)).open['field:tFields:chair-work:rationale'], true);
head('rationale').click();
await tick();
assert.equal(row('rationale').querySelector('.rt-field-body'), null);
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
assert.equal(row('findings'), null);
assert.equal(head('verdict').getAttribute('aria-expanded'), 'true', 'expansion survives switching items');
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
implementer.form.fields.push(field('test_stats'));
implementer.form.values.test_stats = '8 passed, 0 failed';
await draw('implementer');
for (const view of [main, thread]) {
  assert.match(view.querySelector('.msg-outcomes [data-field="test_stats"]').textContent, /8 passed, 0 failed/);
  assert.equal(view.querySelector('.msg-outcomes [data-field="tests"]'), null, 'explicit stats replace the legacy preview, not the detailed tests');
}
assert.match(row('tests').querySelector('.rt-field-body').textContent, /node field_rendering.mjs/);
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
const all = L.outputContext(task, '', artifacts).filter(r => r.kind === 'field');
assert.ok(all.some(r => r.item === 'discussant' && r.name === 'arguments'), 'main-view Output retains every item detail with attribution');
assert.ok(!all.some(r => r.name === 'findings'), 'task-wide Output also excludes findings');
ui.renderRightTimeline(panel, { taskId: task.id, openKey: '', rows: [], context: [], outputs: all, onOpenFile: ctx.openFile });
await tick();
assert.equal(panel.querySelector('.rt-field[data-item="reviewer"][data-field="verdict"] button').getAttribute('aria-expanded'), 'true');
assert.equal(panel.querySelector('.rt-field[data-item="implementer"][data-field="tests"] button').getAttribute('aria-expanded'), 'false', 'unselected task-wide tests stay compact');
ui.renderRightTimeline(panel, { taskId: 'empty', rows: [], context: [], outputs: [] });
await tick();
assert.equal(panel.querySelector('.rt-io-card'), null);
console.log('FIELD RENDERING OK');
