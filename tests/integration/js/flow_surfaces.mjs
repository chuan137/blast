import assert from 'node:assert/strict';
import fs from 'node:fs';
import {storyItems} from '../../../blast/static/app/lib/board.js';
import {renderStoryBlock} from '../../../blast/static/app/lib/models.js';
import {branchThread, compactTimeline, composerModel, outputContext} from '../../../blast/static/app/lib/thread.js';

const task = JSON.parse(fs.readFileSync(0, 'utf8'));
const [scenario, root] = process.argv.slice(2);
const story = storyItems(task);
const block = story.byKey[root];
assert.equal(story.past.filter(b => b.it?.key === root).length, 1);
assert.ok(!story.past.some(b => ['FLOW','FLOW_LOOP'].includes(b.e?.action) || b.it?.parent === root));
const model = renderStoryBlock(task, block).model;
const thread = branchThread(task, root);
const rows = compactTimeline(task, root);
assert.equal(rows.find(r => r.key === root + '/review').depth, 1);
assert.equal(model.diff.files, scenario === 'group' ? '2 files' : '1 file');
const keys = thread.cards.filter(c => c.counted && ['turn', 'record'].includes(c.kind)).map(c => c.itemKey);
if (scenario === 'human') {
  assert.equal(story.byKey.A.it.state, 'done');
  assert.equal(model.tag, 'Needs your decision');
  assert.equal(composerModel(task, block.it, thread).visible, false);
} else {
  assert.equal(model.outcome.v, 'pass');
  assert.deepEqual(keys, scenario === 'group' ? ['A','B','g/review','B','g/review'] : ['A','A/review']);
  assert.equal(thread.messageCount, keys.length);
}
if (scenario === 'group') {
  assert.ok(outputContext(task, 'B', [], {turn: 2}).some(r => r.path?.endsWith('B.turn-2.diff')));
}
const row = key => rows.find(r => r.key === key);
const reviewReports = thread.cards.filter(c => c.itemKey === root + '/review' && c.counted)
  .map(c => (c.turn?.report || c.e).form);
if (scenario === 'group') {
  assert.deepEqual(reviewReports.map(f => f.verdict), ['fail', 'pass']);
  assert.deepEqual(reviewReports[0].fix_targets, ['B']);
  for (const key of ['A', 'B']) {
    assert.equal(row(key).depth, 1);
    assert.equal(row(key).parent, root);
  }
  assert.deepEqual(block.it.thread_git.files.sort(), ['A.py', 'B.py']);
} else if (scenario === 'human') {
  for (const key of ['A', 'B']) {
    assert.equal(row(key).depth, 0);
    assert.equal(row(key + '/review').parent, key);
    assert.equal(row(key + '/review').depth, 1);
    assert.deepEqual(branchThread(task, key).items.map(it => it.key).sort(), [key, key + '/review']);
    assert.deepEqual(story.byKey[key].it.git.files.map(f => f.path), [key + '.py']);
    assert.deepEqual(outputContext(task, key, []).filter(r => r.kind === 'diff').map(r => r.item), [key]);
  }
} else {
  assert.deepEqual(reviewReports.map(f => f.verdict), ['pass']);
}

const { JSDOM } = await import('jsdom');
const dom = new JSDOM('<div id="main"></div><div id="detail"></div>', { url: 'http://localhost' });
globalThis.window = dom.window;
globalThis.document = window.document;
for (const k of ['Node','Element','HTMLElement','Text','MouseEvent','Event']) globalThis[k] = window[k];
await import(process.env.STATIC + '/app/index.js');
const { itemThread } = await import(process.env.STATIC + '/app/lib/thread.js');
const opened = [], files = [];
const ctx = {reviewAction() {}, openItem() {}, openFile: path => files.push(path), openDiff: k => opened.push(k), fileModel: f => f, copyText() {}};
const main = document.querySelector('#main'), detail = document.querySelector('#detail');
window.blastUI.renderStream(main, {taskId: task.id, blocks: [{key: root, kind: 'story', model}], ctx});
window.blastUI.renderItemView(detail, {task, item: block.it, thread: itemThread(task, root), ctx});
assert.equal(detail.querySelectorAll('[data-review]').length, scenario === 'human' ? 1 : 0);
if (scenario === 'human') assert.match(detail.querySelector('[data-review]').textContent, /待你决定.*轮自动评审/s);
for (const view of [main, detail]) view.querySelector('.msg-diff').click();
if (scenario === 'group') {
  for (const button of detail.querySelectorAll('[data-diff="B"]')) button.click();
  assert.deepEqual(files, ['refs/t1/B.turn-1.diff', 'refs/t1/B.turn-2.diff']);
} else {
  if (scenario === 'human') detail.querySelectorAll('.msg-diff')[1].click();
  const turns = scenario === 'human' ? [1, 2] : [1];
  assert.deepEqual(files, turns.map(n => 'refs/t1/' + root + '.turn-' + n + '.diff'));
}
if (scenario === 'group') {
  // While A runs, both pending cards have earlier ITEM records. Source array order is irrelevant.
  const start = task.events.find(e => e.action === 'AGENT_STARTED' && e.item === 'A');
  const live = {
    ...task, runs: [], events: task.events.filter(e => e.seq <= start.seq),
    turns: task.turns.map(t => ({entries: t.entries.filter(e => e.seq <= start.seq)})),
    items: task.items.slice().reverse().map(it => ({...it, turns: it.key === 'A' ? 1 : 0,
      state: it.key === root ? 'waiting' : it.key === 'A' ? 'running' : 'staged'})),
  };
  delete live._threadCounts; // The completed task's cached messages don't exist yet.
  for (const step of live.items.filter(it => ['A', 'B'].includes(it.key))) step.role = 'implementer';
  live.items.find(it => it.key === 'A').headline = 'Fix cache invalidation';
  live.items.find(it => it.key === 'B').headline = 'Add regression tests';
  const expected = ['A', 'B', 'g/review'];
  const group = storyItems(live).byKey[root];
  const preview = renderStoryBlock(live, group).model;
  assert.deepEqual(compactTimeline(live, root).filter(r => r.parent === root).map(r => r.key), expected);
  const clicks = [];
  window.blastUI.renderStream(main, {taskId: live.id, blocks: [{key: root, kind: 'story', model: preview}],
    ctx: {...ctx, openItem: k => clicks.push(k)}});
  for (const step of main.querySelectorAll('[data-step]')) step.click();
  assert.deepEqual(clicks, expected);
  window.blastUI.renderItemView(detail, {task: live, item: group.it, thread: itemThread(live, root), ctx});
  for (const view of [main, detail]) {
    assert.equal(view.querySelector('.msg-title').textContent, 'Prevent stale cache reads');
  }
  const avatars = () => [...main.querySelectorAll('.msg-reply-av')].map(a => a.textContent.trim());
  assert.deepEqual(avatars(), ['I1', 'I2', 'R']);
  assert.equal(main.querySelector('.msg-reply-av.is-busy').textContent.trim(), 'I1');
  assert.equal(main.querySelector('.msg-reply-av.is-waiting').textContent.trim(), 'I2');
  const legacy = {...group, it: {...group.it, headline: 'Review group g'}};
  assert.equal(renderStoryBlock(live, legacy).model.title, 'Fix cache invalidation · Add regression tests');
  const children = [...detail.querySelectorAll('[data-child]')];
  assert.deepEqual(children.map(el => el.dataset.child), expected);
  assert.deepEqual(children.map(el => el.querySelector('.msg-avatar').textContent), ['I1', 'I2', 'R']);
  // A resumed worker must not jump over its answered question into a pending step's slot.
  const ask = {key: 'ask', role: 'human', parent: 'A', title: 'Ready?', state: 'done', after: []};
  const resumed = {...live, items: live.items.concat(ask),
    events: live.events.map(e => e === start ? {...e, seq: start.seq + 2} : e),
    turns: live.turns.concat({entries: [
      {...ask, id: 'q', action: 'ITEM', seq: start.seq},
      {id: 'answer', action: 'REPORT', item: 'ask', author: 'human', summary: {title: 'Ready'}, seq: start.seq + 1},
    ]})};
  window.blastUI.renderItemView(detail, {task: resumed, item: group.it, thread: itemThread(resumed, root), ctx});
  const order = [...detail.querySelectorAll('[data-child]')].map(el => el.dataset.child);
  assert.deepEqual(order, ['ask', 'A', 'B', 'g/review']);

  live.items.find(it => it.key === 'A').state = 'done';
  live.items.find(it => it.key === 'B').state = 'running';
  delete live._threadCounts;
  const next = renderStoryBlock(live, group).model;
  window.blastUI.renderStream(main, {taskId: live.id, blocks: [{key: root, kind: 'story', model: next}], ctx});
  assert.deepEqual(avatars(), ['I1', 'I2', 'R']);
  assert.equal(main.querySelector('.msg-reply-av.is-busy').textContent.trim(), 'I2');
  assert.deepEqual(children.map(el => el.querySelector('.msg-head .msg-stats .msg-id').textContent), expected);
  assert.ok(children.every(el => !el.querySelector('.msg-head strong')));
  assert.ok(!detail.querySelector('.is-root').textContent.includes('Review group'));
}
console.log(JSON.stringify(opened));
const { render } = await import('preact');
render(null, detail);
render(null, main);
dom.window.close();
