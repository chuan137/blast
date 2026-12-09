// Backlog view, the pure part (lib/backlog.js, re-exported by lib/index.js): which column a task sits in,
// what its card shows, which tag change a drop sends, which drops and Start clicks are allowed, and the
// sidebar's tag filter. No DOM here, so this runs with plain Node (no jsdom needed).
//
// Contract the implementation must meet (names are the test's public interface):
//   BACKLOG_COLUMNS                      [{ key, title }] in order: idea, design, ready, running, waiting, done
//   maturityTag(task)                    'ready' | 'design' | 'idea' | null (the most mature tag the task carries)
//   backlogColumn(task)                  a column key
//   groupBacklog(tasks)                  { idea: [...], design, ready, running, waiting, done } (input order kept)
//   backlogCard(task)                    { id, number, title, goal, blockedBy, spent, cap, lastReport, startable }
//   canDropOn(columnKey)                 true for idea/design/ready only
//   moveChange(task, columnKey)          POST /api/tasks/config body for a tag move, or null (no request)
//   startChange(task)                    { state: 'start' } for a card that is not started yet, else null
//   tagFilterTasks(tasks, tag)           tasks carrying tag; '' means every task
import { test } from 'node:test';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const L = await import(S + '/app/lib/index.js');

const need = (name) => {
  assert.equal(typeof L[name], 'function', `lib must export ${name}()`);
  return L[name];
};
const task = (over = {}) => ({
  id: 't1', number: 1, title: 'Title', goal: '', tags: [], run: 'draft', outcome: null,
  blocked: [], waiting_on_person: [], blocked_by: [], max_cost_usd: null, runs: [], turns: [], events: [],
  items: [], ...over,
});
// a REPORT entry in the task's turns, as the board replay writes them
const report = (seq, title) => ({ seq, action: 'REPORT', summary: { title, points: [] }, timestamp: seq });
const withReports = (t, ...reports) => ({ ...t, turns: [{ entries: reports }] });

test('the six columns, in board order', () => {
  assert.ok(Array.isArray(L.BACKLOG_COLUMNS), 'BACKLOG_COLUMNS must be an array');
  assert.deepEqual(L.BACKLOG_COLUMNS.map((c) => c.key), ['idea', 'design', 'ready', 'running', 'waiting', 'done']);
});

test('maturityTag picks the most mature of the maturity tags, and ignores other tags', () => {
  const f = need('maturityTag');
  assert.equal(f(task({ tags: ['idea', 'design'] })), 'design');
  assert.equal(f(task({ tags: ['design', 'ready', 'idea'] })), 'ready');
  assert.equal(f(task({ tags: ['auto', 'backlog'] })), null);
  assert.equal(f(task({ tags: [] })), null);
});

test('an unstarted task goes by its maturity tag; no maturity tag means idea', () => {
  const col = need('backlogColumn');
  assert.equal(col(task()), 'idea');
  assert.equal(col(task({ tags: ['auto'] })), 'idea');
  assert.equal(col(task({ tags: ['idea'] })), 'idea');
  assert.equal(col(task({ tags: ['design'] })), 'design');
  assert.equal(col(task({ tags: ['ready'] })), 'ready');
  assert.equal(col(task({ tags: ['design', 'ready'] })), 'ready', 'the most mature tag wins');
});

test('a running task is in progress, whatever its tags say', () => {
  assert.equal(need('backlogColumn')(task({ run: 'running', tags: ['design'] })), 'running');
});

test('a task that waits for a person is in waiting: an open question or a blocked item', () => {
  const col = need('backlogColumn');
  assert.equal(col(task({ tags: ['ready'], waiting_on_person: ['ask'] })), 'waiting');
  assert.equal(col(task({ tags: ['ready'], blocked: ['impl'] })), 'waiting');
  assert.equal(col(task({ tags: ['ready'], run: 'paused' })), 'waiting', 'a paused task waits for a person to resume it');
});

test('a resolved or abandoned task is done', () => {
  const col = need('backlogColumn');
  assert.equal(col(task({ run: 'closed', outcome: 'RESOLVED', tags: ['ready'] })), 'done');
  assert.equal(col(task({ run: 'closed', outcome: 'ABANDONED' })), 'done');
});

test('state beats tags: running is checked before waiting (the order the item declares)', () => {
  assert.equal(need('backlogColumn')(task({ run: 'running', waiting_on_person: ['ask'] })), 'running');
});

test('groupBacklog puts every task in its column and keeps the input order', () => {
  const g = need('groupBacklog');
  const a = task({ id: 'a' }), b = task({ id: 'b', tags: ['ready'] }), c = task({ id: 'c', tags: ['ready'] });
  const r = task({ id: 'r', run: 'running' });
  const out = g([a, b, c, r]);
  assert.deepEqual(Object.keys(out).sort(), ['design', 'done', 'idea', 'ready', 'running', 'waiting']);
  assert.deepEqual(out.idea.map((t) => t.id), ['a']);
  assert.deepEqual(out.ready.map((t) => t.id), ['b', 'c']);
  assert.deepEqual(out.running.map((t) => t.id), ['r']);
  assert.deepEqual(out.design, []);
  assert.deepEqual(g([]).idea, [], 'no tasks: every column is empty, not missing');
});

test('a card carries the one-line goal, the blockers, spend against cap and the newest report title', () => {
  const card = need('backlogCard');
  const t = withReports(
    task({
      id: 't118', number: 118, title: 'CLI Feature Map', goal: 'argparse 导出命令树\n\nlonger text',
      blocked_by: ['t112'], max_cost_usd: 3,
      runs: [{ cost_usd: 1.25 }, { cost_usd: 0.5 }],
    }),
    report(2, 'older report'), report(5, 'newest report'),
  );
  const c = card(t);
  assert.equal(c.id, 't118');
  assert.equal(c.number, 118);
  assert.equal(c.title, 'CLI Feature Map');
  assert.equal(c.goal, 'argparse 导出命令树', 'only the first paragraph of the goal');
  assert.deepEqual(c.blockedBy, ['t112']);
  assert.equal(c.spent, 1.75);
  assert.equal(c.cap, 3);
  assert.equal(c.lastReport, 'newest report');
});

test('a card with no cap and no report shows null cap and an empty report title', () => {
  const c = need('backlogCard')(task());
  assert.equal(c.cap, null);
  assert.equal(c.lastReport, '');
  assert.equal(c.spent, 0);
  assert.deepEqual(c.blockedBy, []);
});

test('only an unstarted card can be started', () => {
  const card = need('backlogCard');
  assert.equal(card(task()).startable, true);
  assert.equal(card(task({ tags: ['ready'] })).startable, true);
  assert.equal(card(task({ run: 'running' })).startable, false);
  assert.equal(card(task({ run: 'closed', outcome: 'RESOLVED' })).startable, false);
});

test('startChange is the state=start body for an unstarted task, and nothing for a started one', () => {
  const f = need('startChange');
  assert.deepEqual(f(task()), { state: 'start' });
  assert.equal(f(task({ run: 'running' })), null);
});

test('only idea, design and ready accept a drop', () => {
  const ok = need('canDropOn');
  assert.equal(ok('idea'), true);
  assert.equal(ok('design'), true);
  assert.equal(ok('ready'), true);
  assert.equal(ok('running'), false);
  assert.equal(ok('waiting'), false);
  assert.equal(ok('done'), false);
});

test('a move to another maturity column adds its tag and removes the old maturity tags only', () => {
  const move = need('moveChange');
  assert.deepEqual(move(task(), 'ready').add_tags, ['ready']);
  assert.deepEqual(move(task(), 'ready').remove_tags || [], []);
  assert.deepEqual(move(task({ tags: ['ready'] }), 'design'), { add_tags: ['design'], remove_tags: ['ready'] });
  const back = move(task({ tags: ['design', 'ready', 'auto'] }), 'idea');
  assert.deepEqual(back.add_tags, ['idea']);
  assert.deepEqual([...back.remove_tags].sort(), ['design', 'ready'], 'other tags stay');
});

test('a drop on the same column, or on a column that is not a maturity column, sends nothing', () => {
  const move = need('moveChange');
  assert.equal(move(task(), 'idea'), null, 'idea onto idea');
  assert.equal(move(task({ tags: ['design'] }), 'design'), null, 'design onto design');
  assert.equal(move(task({ run: 'running' }), 'running'), null);
  for (const col of ['running', 'waiting', 'done']) assert.equal(move(task(), col), null, col);
});

test('tagFilterTasks keeps only the tasks that carry the tag, in order; empty means all', () => {
  const f = need('tagFilterTasks');
  const ts = [task({ id: 'a', tags: ['ready'] }), task({ id: 'b' }), task({ id: 'c', tags: ['ready', 'auto'] })];
  assert.deepEqual(f(ts, 'ready').map((t) => t.id), ['a', 'c']);
  assert.deepEqual(f(ts, 'auto').map((t) => t.id), ['c']);
  assert.deepEqual(f(ts, '').map((t) => t.id), ['a', 'b', 'c']);
  assert.deepEqual(f(ts, 'nope'), []);
});

test('idea and design cards drop the prefix that repeats their column; other columns keep it', () => {
  const card = need('backlogCard');
  assert.equal(card(task({ title: '想法：防抖' })).title, '防抖');
  assert.equal(card(task({ title: '设计: 档案', tags: ['design'] })).title, '档案');
  assert.equal(card(task({ title: '设计：档案', run: 'running' })).title, '设计：档案');
});

test('a card is failed when its newest report says so and the task is still open', () => {
  const card = need('backlogCard');
  const t = withReports(task({ run: 'running' }), report(1, 'Fail: tests'));
  assert.equal(card(t).failed, true);
  assert.equal(card({ ...t, run: 'closed' }).failed, false);
  assert.equal(card(task()).failed, false);
});

test('the sidebar beside the board leaves out unstarted tasks, except the open one', () => {
  const f = need('sidebarBesideBoard');
  const ts = [task({ id: 'a' }), task({ id: 'b', tags: ['ready'] }), task({ id: 'r', run: 'running' })];
  assert.deepEqual(f(ts, 'b').map((t) => t.id), ['b', 'r']);
});
