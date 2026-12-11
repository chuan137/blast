// "Waiting for you" rules: row kinds, activity order and click targets.
import { test } from 'node:test';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const L = await import(S + '/app/lib/index.js');
const task = (over = {}) => ({
  id: 't1', number: 1, title: 'T', goal: '', tags: [], run: 'draft', worktree: false, merge: null,
  blocked: [], waiting_on_person: [], drained_waiting: false, items: [], turns: [], ...over,
});
const rep = (seq, ts, item = 'a') => ({ seq, action: 'REPORT', item, timestamp: ts });
const done = (key = 'a') => ({ key, title: key, state: 'done' });
const kinds = (rows) => rows.map((r) => r.kind);

test('an open question card is a row, waiting since the item was added; it targets that card', () => {
  const t = task({ waiting_on_person: ['q'], items: [{ key: 'q', title: 'Pick one', goal: 'Which?', state: 'open', added_at: 100 }] });
  const rows = L.inboxRows(t);
  assert.deepEqual(kinds(rows), ['ask']);
  assert.equal(rows[0].title, 'Pick one');
  assert.equal(rows[0].since, 100);
  assert.match(rows[0].target.selector, /data-card="q"/);
});

test('a blocked item is a row, waiting since its BLOCKED record', () => {
  const t = task({ blocked: ['b'], items: [{ key: 'b', title: 'Build', state: 'blocked', added_at: 10, result: 'no disk' }],
    turns: [{ entries: [{ seq: 1, action: 'BLOCKED', item: 'b', timestamp: 50 }] }] });
  const rows = L.inboxRows(t);
  assert.deepEqual(kinds(rows), ['blocked']);
  assert.equal(rows[0].since, 50);
  assert.equal(rows[0].note, 'no disk');
  assert.match(rows[0].target.selector, /"b"/);
});

test('a merge action opens Changes and uses the last report time', () => {
  const fin = { inbox_completion: ['merge'], turns: [{ entries: [rep(1, 70)] }] };
  const rows = L.inboxRows(task(fin));
  assert.deepEqual(kinds(rows), ['merge']);
  assert.equal(rows[0].since, 70);
  assert.equal(rows[0].target.tab, 'changes');
});

test('a design action opens Files', () => {
  const [row] = L.inboxRows(task({ inbox_completion: ['design'], items: [done()] }));
  assert.equal(row.kind, 'design');
  assert.equal(row.target.tab, 'files');
});

test('a task that fits several kinds gets one row per kind', () => {
  const t = task({ inbox_completion: ['merge', 'design'] });
  assert.deepEqual(kinds(L.inboxRows(t)).sort(), ['design', 'merge']);
  const u = task({ waiting_on_person: ['q'], blocked: ['b'], items: [{ key: 'q', state: 'open' }, { key: 'b', state: 'blocked' }] });
  assert.deepEqual(kinds(L.inboxRows(u)).sort(), ['ask', 'blocked']);
});

test('a closed or abandoned task gives no rows, even with a question card or a blocked item still open', () => {
  for (const outcome of ['ABANDONED', 'RESOLVED', 'BUDGET_LIMITED']) {
    const t = task({
      run: 'closed', outcome,
      waiting_on_person: ['q'], blocked: ['b'],
      items: [{ key: 'q', title: 'Pick one', state: 'open', added_at: 100 }, { key: 'b', title: 'Build', state: 'blocked', added_at: 10 }],
    });
    assert.deepEqual(L.inboxRows(t), [], outcome);
    assert.deepEqual(L.collectInbox([t]), [], outcome);
  }
});

test('an open Buddy finding is a row of its own; a closed task has only those', () => {
  const findings = [{ turn_id: 'b3', ts: 90, severity: 'problem', title: 'Spec drifts' }];
  const t = task({ buddy_findings: findings, blocked: ['b'], items: [{ key: 'b', state: 'blocked', added_at: 10 }] });
  assert.deepEqual(kinds(L.inboxRows(t)), ['blocked']);
  assert.deepEqual(L.inboxRows({ ...t, run: 'closed' }), []);
});

test('rows fall back to newest wait start first, rows without a time last', () => {
  const mk = (id, since) => ({ taskId: id, kind: 'ask', since });
  const out = L.sortInbox([mk('c', null), mk('a', 10), mk('b', 30), mk('d', null)]);
  assert.deepEqual(out.map((r) => r.taskId), ['b', 'a', 'c', 'd']);
});

test('a later board action moves an older wait to the front without resetting its wait time', () => {
  const a = task({ id: 'a', waiting_on_person: ['q'], items: [{ key: 'q', state: 'open', added_at: 200 }] });
  const b = task({ id: 'b', blocked: ['x'], items: [{ key: 'x', state: 'blocked', added_at: 100 }],
    turns: [{ entries: [{ seq: 1, action: 'HUMAN_REPLY', timestamp: 300 }] }] });
  assert.deepEqual(L.collectInbox([a, b]).map((r) => [r.taskId, r.since]), [['b', 100], ['a', 200]]);
  assert.deepEqual(L.collectInbox([task()]), []);
});

test('waitLabel shows minutes, hours, days; blank when the start is unknown', () => {
  assert.equal(L.waitLabel(null, 1000), '');
  assert.equal(L.waitLabel(990, 1000), 'just now');
  assert.equal(L.waitLabel(1000 - 600, 1000), '10m');
  assert.equal(L.waitLabel(1000 - 7300, 1000), '2h');
  assert.equal(L.waitLabel(1000 - 200000, 1000), '2d');
});

{
  const { inboxRows: rowsOf } = await import(process.env.STATIC + '/app/lib/inbox.js');
  const form = { fields: [{ name: 'a', type: 'boolean', label: 'A', fill: 'input', required: true },
    { name: 'tag', type: 'text', label: 'Tag', fill: 'input', required: true }], values: {} };
  const [row] = rowsOf({ id: 't9', waiting_on_person: ['h'], items: [{ key: 'h', role: 'human', state: 'waiting', stored: 'open', form }] });
  assert.deepEqual([row.item, row.todos.map((t) => t.name), row.missing], ['h', ['a'], ['Tag']]);
}
