// The planner dispatch in the Buddy dock: a decision switch (aria-pressed) marks the next message as a decision.
// Sending it posts `decision: true` once; the switch goes back to off; an unmarked message carries no `decision`.
import assert from 'node:assert/strict';
import { openPage } from './page_host.mjs';

const posts = [];
const state = { files: {}, tasks: [{ id: 't1', number: 1, label: 't1', title: 'Cache rollout', goal: 'pick a cache', kind: 'plan',
  run: 'running', tags: [], constraints: [], refs: [], files: [], events: [], runs: [], blocked: [], waiting_on_person: [],
  director: 'planner', overview_section: 'waiting', inbox_completion: [], items: [],
  turns: [{ entries: [{ id: 't1.1', seq: 1, timestamp: 100, kind: 'msg', action: 'CHECKPOINT', author: 'claude-planner',
    summary: { title: 'Ready', points: [] } }] }] }] };
const { $, click, type } = await openPage(state, posts);

await click($('#item-dock [data-recipient="dispatch"]'));
const decision = () => $('#item-dock [data-act="decision"]');
assert.ok(decision(), 'the planner dispatch has a decision switch');
assert.equal(decision().getAttribute('aria-pressed'), 'false', 'the switch starts off');

await click(decision());
assert.equal(decision().getAttribute('aria-pressed'), 'true', 'the switch is on after one click');
await type($('#item-dock textarea'), 'Pick A or B.');
await click($('#item-dock [data-act="send"]'));
const [marked] = posts.splice(-1);
assert.equal(marked[0], '/api/tasks/message');
assert.equal(marked[1].text, 'Pick A or B.');
assert.equal(marked[1].decision, true, 'the marked message is sent as a decision');
assert.equal(decision().getAttribute('aria-pressed'), 'false', 'the switch is off again after sending');

await type($('#item-dock textarea'), 'Plain note.');
await click($('#item-dock [data-act="send"]'));
const [plain] = posts.splice(-1);
assert.equal(plain[0], '/api/tasks/message');
assert.equal(plain[1].text, 'Plain note.');
assert.equal('decision' in plain[1], false, 'an unmarked message carries no decision flag');
console.log('DISPATCH OK');
process.exit(0);
