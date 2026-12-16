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
  assert.ok(composerModel(task, block.it, thread).needNote);
} else {
  assert.equal(model.outcome.v, 'pass');
  assert.deepEqual(keys, scenario === 'group' ? ['A','B','g/review','B','g/review'] : ['A','A/review']);
  assert.equal(thread.messageCount, keys.length);
}
if (scenario === 'group') {
  assert.ok(outputContext(task, 'B', [], {turn: 2}).some(r => r.path?.endsWith('B.turn-2.diff')));
}
