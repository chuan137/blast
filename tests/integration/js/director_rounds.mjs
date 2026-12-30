// A planning round is a director-role item without a parent (lib/board.js isDirectorItem): the main
// stream hides its empty rows and the status bar counts its queued ones. Rows come from the real
// activityRows / renderStoryBlock / topicBlocks.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';

const dom = new JSDOM('<div id="live-activity-strip"></div>');
globalThis.window = dom.window;
globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const L = await import(S + '/app/lib/index.js');
const { quietRows } = await import(S + '/app/topic.js');

const roles = { director: 'planner', director_roles: ['planner', 'lead'] };
const item = (key, role, state, extra = {}) => ({ key, role, state, headline: key, after: [], added_at: 10, ...extra });
function hidden(task) {
  const rows = L.activityRows(task, L.storyItems(task).past).filter(x => x.it)
    .map(x => ({ key: x.activityKey || x.it.key, ...L.renderStoryBlock(task, x) }));
  const blocks = L.topicBlocks(rows, task).filter(b => b.kind === 'topic');
  const quiet = quietRows(blocks, task);
  return blocks.map(b => ({ ...b.model.block.model, quiet: quiet.has(b) }));
}

const failures = [];
function check(name, fn) {
  try { fn(); } catch (e) { failures.push(`- ${name}: ${e.message}`); }
}

for (const [name, state, queued] of [['queued', 'waiting', true], ['running', 'running'], ['done', 'done']]) {
  check(`empty ${name} lead round is quiet`, () => {
    const rows = hidden({ id: 't', ...roles, items: [item('lead@1', 'lead', state, { queued })], turns: [] });
    assert.deepEqual(rows.map(r => [r.role, r.quiet]), [['lead', true]]);
  });
}

check('a lead round with decisions stays', () => {
  const rows = hidden({ id: 't', ...roles, items: [item('lead@1', 'lead', 'done')], turns: [{ entries: [
    { id: 'r1', action: 'REPORT', item: 'lead@1', timestamp: 11, summary: { title: 'Scope set', points: ['决策：Ship it'] } },
  ] }] });
  assert.equal(rows.length, 1);
  assert.ok(rows[0].decisions);
  assert.equal(rows[0].quiet, false);
});

// The main line folds a child into its parent's thread, so take its block from storyItems itself.
check('a planner child of a work item stays', () => {
  const task = { id: 't', ...roles, turns: [], items: [
    item('impl', 'implementer', 'waiting'), item('guide', 'planner', 'done', { parent: 'impl' }),
  ] };
  const block = L.renderStoryBlock(task, L.storyItems(task).byKey.guide);
  assert.equal(quietRows([{ model: { block } }], task).size, 0);
});

check('the answer row of an empty round stays', () => {
  const rows = hidden({ id: 't', ...roles, items: [
    item('lead@1', 'lead', 'done'),
    item('q', 'human', 'done', { parent: 'lead@1', added_id: 'q1', form: { fields: [], values: {} } }),
  ], turns: [{ entries: [
    { id: 'q1', action: 'ITEM', key: 'q', timestamp: 11 },
    { id: 'q2', action: 'REPORT', item: 'q', timestamp: 12, summary: { title: 'Answered' } },
  ] }] });
  const answer = rows.find(r => r.activity === 'answer');
  assert.ok(answer?.question);
  assert.equal(answer.quiet, false);
});

// The real renderStickyStatusBar(), cut out of the page's inline script
const page = readFileSync(S + '/dashboard.html', 'utf8');
const source = page.slice(page.indexOf('function renderStickyStatusBar'), page.indexOf('function tickElapsed'));
const render = new Function('task', 'fmtSpan', 'directorOf', 'costFact', 'escapeHtml', 'currentItemKey', 'currentViewMode',
  source + '\nrenderStickyStatusBar(task);');
const bar = document.getElementById('live-activity-strip');

check('the queue count takes top-level director rounds only', () => {
  render({ ...roles, active_run: { item: 'impl', role: 'implementer', started_at: Date.now() / 1000 - 5 }, items: [
    item('impl', 'implementer', 'running'),
    item('guide', 'planner', 'waiting', { parent: 'impl', queued: true }),
    item('lead@1', 'lead', 'waiting', { queued: true }),
  ] }, L.fmtSpan, L.directorOf, () => null, String, null, 'THREAD');
  assert.match(bar.textContent, / · 1 项排队中$/);
});

check('a queued planner child alone adds no queue text', () => {
  render({ ...roles, active_run: { item: 'impl', role: 'implementer', started_at: Date.now() / 1000 - 5 }, items: [
    item('impl', 'implementer', 'running'), item('guide', 'planner', 'waiting', { parent: 'impl', queued: true }),
  ] }, L.fmtSpan, L.directorOf, () => null, String, null, 'THREAD');
  assert.doesNotMatch(bar.textContent, /排队/);
});

if (failures.length) {
  console.error(failures.join('\n'));
  process.exitCode = 1;
} else console.log('DIRECTOR ROUNDS OK');
