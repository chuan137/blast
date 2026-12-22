import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event', 'HTMLInputElement', 'HTMLTextAreaElement']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');
const ui = globalThis.window.blastUI;
const L = await import(S + '/app/lib/index.js');
const task = { id: 't1', run: 'running', items: [
  { key: 'planner@1', role: 'planner', state: 'done', headline: 'Check the plan', added_id: 'r1', added_at: 11,
    added_by: 'human', why: { kind: 'message' } },
  { key: 'planner@2', role: 'planner', state: 'waiting', queued: true, headline: 'Check the tests', added_id: 'r3', added_at: 13,
    added_by: 'Alex', why: { kind: 'message', via: 'Buddy', reply_to: 'r2' } },
], turns: [{ entries: [
  { id: 'r1', action: 'ITEM', key: 'planner@1', timestamp: 11 },
  { id: 'r2', action: 'REPORT', item: 'planner@1', timestamp: 12, summary: { title: 'Plan ready' } },
  { id: 'r3', action: 'ITEM', key: 'planner@2', timestamp: 13 },
] }] };
const c = document.getElementById('c');
const calls = [];
const ctx = { fileModel: f => f, openItem: (key, opts) => calls.push([key, opts]) };
const card = key => c.querySelector('[data-eid="item:' + key + '"]');
task.items[1].state = 'blocked';
task.items[1].queued = false;
task.turns[0].entries.push({ id: 'r4', action: 'BLOCKED', item: 'planner@2', timestamp: 14, summary: { title: 'Test failure' } });
const renderTopics = (item = null) => {
  const blocks = L.activityRows(task, L.storyItems(task).past).filter(x => x.it).map(x => ({ ts: x.ts, key: x.activityKey || x.it.key, ...L.renderStoryBlock(task, x) }));
  blocks.push({ ts: 12.5, kind: 'buddy', key: 'b1', model: { key: 'b1', turn: { id: 'b1', ts: 12.5, conversation_id: 'r1',
    question: 'What failed?', answer: 'The tests' } } });
  blocks.push({ ts: 12.7, kind: 'msg', key: 'middle', model: {
    eid: 'middle', speaker: { name: 'Explorer' }, title: { text: 'Audit complete' },
  } });
  blocks.sort((a, b) => a.ts - b.ts);
  const context = { ...ctx,
    topicContext: () => ({ task, project: 'demo', canDispatch: true }) };
  if (item) {
    context.topics = L.topicBlocks(blocks, task).filter(b => b.kind === 'topic').map(b => b.model);
    ui.renderItemView(c, { task, item, thread: L.itemThread(task, item.key), ctx: context });
  } else ui.renderStream(c, { taskId: task.id, task, blocks, emptyHtml: '', ctx: context });
};
renderTopics();
assert.equal(c.querySelectorAll('[data-topic=r1]').length, 5);
assert.equal(c.querySelector('.discussion-topic, .msg-replies, .topic-input'), null);
assert.equal(c.querySelector('[data-eid="activity:r1"] .msg-name').textContent, '你');
const request = c.querySelector('[data-eid="activity:r3"]');
assert.equal(request.querySelector('.msg-name').textContent, 'Alex');
assert.equal(request.querySelector('.msg-via').textContent, '经 Buddy');
assert.deepEqual([...c.querySelectorAll('.is-activity, [data-eid=middle]')].map(e => e.dataset.eid),
  ['activity:r1', 'decision:r1', 'request:buddy:b1', 'buddy:b1', 'middle', 'activity:r3', 'decision:r3']);
assert.ok(c.querySelector('#entry-r2'));
assert.match(c.textContent, /Plan ready.*Test failure/s);
assert.doesNotMatch(c.textContent, /planner@/);
assert.equal(c.querySelector('textarea, .is-item, [data-act=topic-reply], [data-act=open], [data-act=quote]'), null);
request.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
assert.deepEqual(calls, []);

const entries = task.turns[0].entries;
function wake(n, why) {
  const key = 'planner@' + n;
  task.items.push({ key, role: 'planner', state: 'done', headline: 'Plan', added_id: 'p' + n, added_at: 20 + n, why });
  entries.push({ id: 'p' + n, action: 'ITEM', key, timestamp: 20 + n });
}
wake(3, { kind: 'drained' });
wake(4, { kind: 'guidance', guides: [{ key: 'wire-guide', parent: 'wire' }] });
wake(5, { kind: 'stuck', blocked: [{ key: 'wire' }] });
wake(6, { kind: 'message', reply_to: 'p5' });
entries.push({ id: 'r7', action: 'REPORT', item: 'wire', timestamp: 27 });
wake(7, { kind: 'stuck', blocked: [{ key: 'wire' }] });
wake(8, { kind: 'message', conversation_id: 'new' });
task.items.push({ key: 'wire', role: 'worker', state: 'done', headline: 'Wire it', added_id: 'worker' });
renderTopics();
assert.ok(c.querySelector('[data-topic=p3] .is-activity'));
assert.ok(c.querySelector('.stream > [data-topic=new]'));
assert.equal(c.querySelector('[data-topic=new] summary'), null);
assert.equal(c.querySelector('[data-topic=p4]'), null);
assert.equal(c.querySelector('[data-topic=p7]'), null);
renderTopics(L.itemByKey(task, 'wire'));
assert.equal(c.querySelector('[data-act=ask-buddy], .inline-discussion textarea'), null);
assert.equal(c.querySelectorAll('[data-about=wire][data-topic=p4] .is-activity').length, 4);
assert.equal(c.querySelector('[data-act=topic-reply]'), null);
assert.ok(c.querySelector('[data-about=wire][data-topic=p7]'));
// A next-day retry must not move yesterday's discussion after the running turn.
const wire = L.itemByKey(task, 'wire');
wire.state = 'running';
entries.forEach((e, i) => { e.seq = i + 1; });
Object.assign(entries.find(e => e.id === 'r7'), { summary: { title: 'Wire complete' } });
entries.push({ id: 'retry', action: 'RETRY', item: 'wire', author: 'human', seq: 29, timestamp: 86429, summary: 'Continue' });
task.events = [{ id: 'start', kind: 'event', action: 'AGENT_STARTED', item: 'wire', role: 'worker',
  author: 'worker', seq: 30, timestamp: 86430, work: { kind: 'item' } }];
renderTopics(wire);
const order = [...c.querySelectorAll('.th-convo [data-card], .th-convo [data-topic]')].map(e => e.dataset.card || e.dataset.topic);
assert.deepEqual(order.slice(-4), ['wire:r7', 'p7', 'wire:retry', 'wire:1']);
assert.equal(order.filter(id => id === 'p4').length, 4);
assert.ok(c.querySelector('.th-convo .topic-history [data-topic=p4]'));
assert.ok(c.querySelector('.th-convo .topic-history [data-topic=p7]'));
// Sidecar progress updates the owning work item without creating a conversation message.
const flow = { id: 't2', run: 'running', items: [
  { key: 'planner@9', role: 'planner', state: 'done', headline: 'Replan', added_id: 'p9', added_at: 1,
    added_by: 'codex', why: { kind: 'message' }, input_prompt: 'Replan\nLong instruction kept on the source only' },
  { key: 'audit', role: 'explorer', state: 'done', headline: 'Inspect', added_at: 2 },
], turns: [{ entries: [
  { id: 'p9', action: 'ITEM', key: 'planner@9', timestamp: 1, seq: 1 },
  { id: 's1', action: 'PROGRESS', item: 'audit', timestamp: 2, seq: 2, summary: { title: 'Reading code' } },
  { id: 'a1', action: 'REPORT', item: 'audit', timestamp: 3, seq: 3, summary: { title: 'Checked constraints' } },
  { id: 's2', action: 'PROGRESS', item: 'planner@9', timestamp: 4, seq: 4, summary: { title: 'Choosing scope' } },
  { id: 's3', action: 'REPORT', item: 'planner@9', timestamp: 5, seq: 5, summary: { title: 'Plan approved' } },
] }] };
const live = structuredClone(flow);
live.items[1].state = 'running';
live.turns[0].entries = live.turns[0].entries.filter(e => e.id !== 'a1');
const liveRows = L.activityRows(live, L.storyItems(live).past);
ui.renderStream(c, { taskId: live.id, task: live, ctx, blocks: liveRows.map(x => ({
  key: x.activityKey || x.it.key, ...L.renderStoryBlock(live, x),
})) });
assert.match(card('audit').textContent, /Reading code/);
assert.doesNotMatch(c.textContent, /Choosing scope/);
assert.equal(c.querySelectorAll('.activity-entry').length, 2);
const rows = L.activityRows(flow, L.storyItems(flow).past);
assert.deepEqual(rows.map(x => x.ts), [1, 3, 5]);
ui.renderStream(c, { taskId: flow.id, task: flow, ctx, blocks: rows.map(x => ({
  key: x.activityKey || x.it.key, ...L.renderStoryBlock(flow, x),
})) });
assert.deepEqual([...c.querySelectorAll('.msg-title')].map(e => e.textContent),
  ['Replan', 'Checked constraints', 'Plan approved']);
assert.doesNotMatch(c.textContent, /Reading code|Choosing scope/);
assert.equal(c.querySelectorAll('#entry-s1').length, 1);
const codex = c.querySelector('[data-eid="activity:p9"]');
assert.ok(codex.matches('.activity-entry > .is-activity'));
assert.equal(codex.closest('[data-topic]').dataset.topic, c.querySelector('[data-eid="decision:p9"]').closest('[data-topic]').dataset.topic);
assert.equal(card('audit').classList.contains('is-activity'), false);
assert.doesNotMatch(c.textContent, /Long instruction/);
c.querySelector('[data-act=request-text]').click();
await new Promise(resolve => setTimeout(resolve, 20));
assert.match(c.textContent, /Long instruction/);
assert.doesNotMatch(c.querySelector('[data-eid="decision:p9"]').textContent, /Long instruction|Replan/);
assert.equal(c.querySelectorAll('.is-item').length, 1);
// The user answer belongs at submission time, even across intervening progress.
flow.items.push({ key: 'q', role: 'human', parent: 'planner@9', title: 'Choose scope', state: 'done',
  added_id: 'q1', added_at: 2.5, form: { fields: [{ name: 'scope', type: 'text', fill: 'output' }], values: { scope: 'all' } } });
flow.turns[0].entries.push({ id: 'q1', action: 'ITEM', key: 'q', timestamp: 2.5 },
  { id: 'q2', action: 'REPORT', item: 'q', timestamp: 4.5, summary: { title: 'Answered' } });
const timeline = L.activityRows(flow, L.storyItems(flow).past);
const blocks = timeline.map(x => ({ key: x.activityKey || x.it.key, ...L.renderStoryBlock(flow, x) }));
ui.buddy.buddy.pending = [{ id: 'pending-1', ts: 6, pending: true, conversation_id: 'p9', question: 'Next?' }];
blocks.push(...ui.buddy.buddyBlocks(flow.id));
ui.renderStream(c, { taskId: flow.id, task: flow, ctx, blocks });
assert.deepEqual(timeline.map(row => row.ts), [1, 2.5, 3, 4.5, 5]);
assert.equal(c.querySelector('[data-eid="activity:q1"] .msg-name').textContent, '规划');
assert.equal(c.querySelector('[data-eid="activity:q2"] .msg-name').textContent, '你');
assert.equal(c.querySelector('.planner-answers').open, false);
assert.equal(c.querySelectorAll('#entry-q1').length, 1);
const waiting = c.querySelector('.stream').lastElementChild;
assert.equal(waiting.dataset.topic, 'p9');
assert.equal(waiting.querySelector('.msg-title').textContent, 'Next?');
assert.equal(waiting.querySelector('.is-buddy [role=status]').textContent, '思考中…');
// Advancing work folds only older, settled exchanges. A staged card, new message
// or a pending question is never evidence that work progressed.
const chat = (id, pending = false) => ({ kind: 'buddy', key: id, model: { key: id,
  turn: { id, conversation_id: 'p9', question: id, answer: pending ? '' : 'Advice', pending } } });
const planned = { kind: 'story', key: 'future', model: { ...blocks.find(b => b.model.key === 'audit').model,
  key: 'future', eid: 'future', st: 'planned', staged: true } };
const old = chat('earlier'), latest = chat('latest'), pending = chat('pending', true);
const drawHistory = (rows, buddyOnly = false) => ui.renderStream(c, { taskId: flow.id, task: flow, ctx, blocks: rows, buddyOnly });
drawHistory([old, latest, planned]);
assert.equal(c.querySelector('.topic-history'), null);
const progress = blocks.find(b => b.model.key === 'audit');
const next = { ...progress, key: 'next', model: { ...progress.model, key: 'next', eid: 'next' } };
// Board events and hidden logic steps between Buddy and Planner turns aren't work cards.
const logic = { ...progress, key: 'logic', model: { ...progress.model, key: 'logic', eid: 'logic', logic: true } };
const planner = blocks.filter(b => b.model.key === 'planner@9');
drawHistory([old, L.renderQuietRow(flow, { action: 'DROP', keys: [] }), planner[0], logic, ...planner.slice(1),
  progress, chat('after audit'), next]);
const mixed = c.querySelectorAll('.stream > .topic-history');
assert.equal(mixed.length, 2);
// Old Planner conversations are not folded: they are drawn quiet, outside the fold.
assert.doesNotMatch(mixed[0].querySelector('summary').textContent, /Planner/);
assert.equal(mixed[0].querySelectorAll('.activity-entry').length, 1);
assert.ok(c.querySelector('.stream > .stream-quiet .activity-entry'));
assert.match(mixed[1].textContent, /after audit/);
const advanced = [chat('before audit'), progress, old, pending, chat('also old'), next, latest, planned];
drawHistory(advanced);
const folds = c.querySelectorAll('.stream > .topic-history');
assert.equal(folds.length, 2);
const [before, history] = folds;
assert.match(before.textContent, /before audit/);
assert.equal(before.nextElementSibling.nextElementSibling, history);
assert.match(history.nextElementSibling.textContent, /思考中/);
assert.match(history.textContent, /also old/);
assert.equal(history.open, false);
assert.equal(history.querySelectorAll('.activity-entry').length, 2);
assert.match(history.textContent, /earlier/);
assert.doesNotMatch(history.textContent, /latest|思考中/);
history.querySelector('summary').click();
drawHistory(advanced);
assert.deepEqual([...c.querySelectorAll('.topic-history')].map(f => f.open), [false, true]);
drawHistory(advanced, true);
assert.equal(c.querySelector('.topic-history'), null);
assert.match(c.textContent, /earlier/);

// ---- Task bookmarks (red) --------------------------------------------------
// Contract under test (blast/static/app): the stream takes `bookmarks` (turn ids
// `buddy:b<N>` / `planner:<item key>`) and `bookmarkedOnly` (the title-bar filter).
// Each Topic root carries data-turn=<turn id> and one <button data-act="bookmark"
// aria-pressed>; the button toggles by POST /api/tasks/bookmarks {turn_id, on}.
// The folded group summary shows [data-bookmark-count] only when it is > 0.
// The bookmarked-only view with nothing bookmarked shows [data-empty="bookmarks"].
// Each use case runs as a check; failures are collected so one run lists every gap.
const bmFailures = [];
const bmCheck = async (name, fn) => {
  try { await fn(); } catch (e) { bmFailures.push(`- ${name}: ${String(e.message).split('\n')[0]}`); }
};
const tick = () => new Promise(resolve => setTimeout(resolve, 20));
const box = () => { const d = document.createElement('div'); document.body.append(d); return d; };
const turnsIn = el => [...new Set([...el.querySelectorAll('[data-turn]')].map(e => e.dataset.turn))];
const bookmarkBtn = (el, turn) => el.querySelector(`[data-turn="${turn}"] .msg-tools > [data-act="bookmark"]`);
const bmCalls = [];
const bmOpenCalls = [];
const realFetch = globalThis.fetch;
globalThis.fetch = async (url, opts = {}) => {
  const body = JSON.parse(opts.body || '{}');
  bmCalls.push({ url: String(url), method: opts.method, body });
  return new Response(JSON.stringify({ status: 'ok', bookmarked: body.on, count: 1 }),
    { status: 200, headers: { 'Content-Type': 'application/json' } });
};
const bmTask = { id: 'bm', run: 'running', items: [
  { key: 'planner@1', role: 'planner', state: 'done', headline: 'Plan the cache', added_id: 'pa', added_at: 11, added_by: 'human', why: { kind: 'message' } },
  { key: 'audit', role: 'explorer', state: 'done', headline: 'Inspect', added_at: 13 },
  { key: 'planner@2', role: 'planner', state: 'done', headline: 'Revise the plan', added_id: 'pb', added_at: 15, added_by: 'human', why: { kind: 'message' } },
], turns: [{ entries: [
  { id: 'pa', action: 'ITEM', key: 'planner@1', timestamp: 11, seq: 1 },
  { id: 'ra', action: 'REPORT', item: 'planner@1', timestamp: 12, seq: 2, summary: { title: 'Plan ready' } },
  { id: 'au', action: 'ITEM', key: 'audit', timestamp: 13, seq: 3 },
  { id: 'ar', action: 'REPORT', item: 'audit', timestamp: 13.5, seq: 4, summary: { title: 'Checked constraints' } },
  { id: 'pb', action: 'ITEM', key: 'planner@2', timestamp: 15, seq: 5 },
  { id: 'rb', action: 'REPORT', item: 'planner@2', timestamp: 16, seq: 6, summary: { title: 'Revised plan' } },
] }] };
const bmBuddy = [
  { id: 'b1', ts: 12.2, conversation_id: 'c1', question: 'What failed?', answer: 'The tests' },
  { id: 'b2', ts: 14.5, conversation_id: 'c1', question: 'Why again?', answer: 'The cache' },
];
const bmBlocks = () => {
  const rows = L.activityRows(bmTask, L.storyItems(bmTask).past).filter(x => x.it)
    .map(x => ({ ts: x.ts, key: x.activityKey || x.it.key, ...L.renderStoryBlock(bmTask, x) }));
  for (const t of bmBuddy) rows.push({ ts: t.ts, kind: 'buddy', key: t.id, model: { key: t.id, turn: { ...t } } });
  return rows.sort((a, b) => a.ts - b.ts);
};
const bmDraw = (el, extra = {}) => ui.renderStream(el, { taskId: bmTask.id, task: bmTask, blocks: bmBlocks(), emptyHtml: '',
  ctx: { fileModel: f => f, openItem: (key, opts) => bmOpenCalls.push([key, opts]),
    topicContext: () => ({ task: bmTask, project: 'demo', canDispatch: true }) }, ...extra });

await bmCheck('1 every topic has one bookmark button, unbookmarked by default', () => {
  const v = box(); bmDraw(v, { bookmarks: [] });
  const turns = turnsIn(v).sort();
  assert.deepEqual(turns, ['buddy:b1', 'buddy:b2', 'planner:planner@1', 'planner:planner@2']);
  assert.equal(v.querySelectorAll('[data-act="bookmark"]').length, turns.length);
  for (const t of turns) {
    const btn = bookmarkBtn(v, t);
    assert.ok(btn, `button in ${t}`);
    assert.equal(btn.getAttribute('aria-pressed'), 'false', t);
    assert.equal(btn.classList.contains('is-bookmarked'), false, t);
  }
});

await bmCheck('save just the last Buddy answer without its question', async () => {
  const v = box(); bmDraw(v, { bookmarks: [] });
  const button = v.querySelector('[data-answer="answer:b2"] .msg-tools > [data-act="bookmark-answer"]');
  button.click(); await tick();
  assert.equal(bmCalls.at(-1).body.turn_id, 'answer:b2');
  assert.equal(bookmarkBtn(v, 'buddy:b2').getAttribute('aria-pressed'), 'false');
  bmDraw(v, { bookmarks: ['answer:b2'], bookmarkedOnly: true });
  assert.match(v.textContent, /The cache/);
  assert.doesNotMatch(v.textContent, /Why again|The tests/);
  assert.ok(v.querySelector('[data-answer="answer:b2"] [data-act="bookmark-context"]'));
});

await bmCheck('1b a bookmarked topic shows aria-pressed and .is-bookmarked', () => {
  const v = box(); bmDraw(v, { bookmarks: ['buddy:b1'] });
  const btn = bookmarkBtn(v, 'buddy:b1');
  assert.equal(btn.getAttribute('aria-pressed'), 'true');
  assert.equal(btn.classList.contains('is-bookmarked'), true);
  assert.equal(bookmarkBtn(v, 'buddy:b2').getAttribute('aria-pressed'), 'false');
});

await bmCheck('2 click POSTs {turn_id,on} and switches the state', async () => {
  bmCalls.length = 0;
  const v = box(); bmDraw(v, { bookmarks: [] });
  bookmarkBtn(v, 'planner:planner@1').click(); await tick();
  assert.equal(bmCalls.length, 1, 'one POST');
  assert.match(bmCalls[0].url, /\/api\/tasks\/bookmarks$/);
  assert.equal(bmCalls[0].method, 'POST');
  assert.equal(bmCalls[0].body.turn_id, 'planner:planner@1');
  assert.equal(bmCalls[0].body.on, true);
  assert.equal(bookmarkBtn(v, 'planner:planner@1').getAttribute('aria-pressed'), 'true');
  bookmarkBtn(v, 'planner:planner@1').click(); await tick();
  assert.equal(bmCalls[1].body.on, false);
  assert.equal(bookmarkBtn(v, 'planner:planner@1').getAttribute('aria-pressed'), 'false');
});

await bmCheck('2b unbookmarking in filter mode removes the turn', async () => {
  const v = box(); bmDraw(v, { bookmarks: ['planner:planner@1', 'buddy:b1'], bookmarkedOnly: true });
  assert.deepEqual(turnsIn(v).sort(), ['buddy:b1', 'planner:planner@1']);
  bookmarkBtn(v, 'planner:planner@1').click(); await tick();
  assert.equal(v.querySelector('[data-turn="planner:planner@1"]'), null, 'turn gone');
  assert.ok(v.querySelector('[data-turn="buddy:b1"]'), 'other bookmark stays');
});

await bmCheck('3 filter shows only bookmarked turns in original time order', () => {
  const v = box(); bmDraw(v, { bookmarks: ['planner:planner@2', 'buddy:b2', 'buddy:b1'], bookmarkedOnly: true });
  assert.deepEqual(turnsIn(v), ['buddy:b1', 'buddy:b2', 'planner:planner@2']);
});

await bmCheck('3b title bar has a bookmark filter button with a count', () => {
  const markup = readFileSync(join(process.env.STATIC, 'dashboard.html'), 'utf8');
  assert.match(markup, /data-act="bookmark-filter"[^>]*data-count|id="bookmark-filter"[^>]*data-count/);
});

await bmCheck('4 folded group summary shows its bookmark count, none when zero', () => {
  const none = box(); bmDraw(none, { bookmarks: [] });
  const folds = none.querySelectorAll('.stream > .topic-history');
  assert.equal(folds.length, 1, 'precondition: buddy b1 folds before the audit card');
  assert.deepEqual(turnsIn(folds[0]), ['buddy:b1']);   // an unbookmarked Planner turn is hidden, not folded
  assert.equal(folds[0].querySelector('[data-bookmark-count]'), null);
  const two = box(); bmDraw(two, { bookmarks: ['buddy:b1', 'planner:planner@1'] });
  const count = two.querySelector('.stream > .topic-history [data-bookmark-count]');
  assert.ok(count, 'count element in the group summary');
  assert.equal(count.textContent.trim(), '2');
});

await bmCheck('5 filter with no bookmarks shows an empty state', () => {
  const v = box(); bmDraw(v, { bookmarks: [], bookmarkedOnly: true });
  assert.equal(v.querySelector('[data-turn]'), null);
  const empty = v.querySelector('[data-empty="bookmarks"]');
  assert.ok(empty, 'empty state element');
  assert.ok(empty.textContent.trim().length > 0, 'empty state has text');
});

await bmCheck('6 context from the filter opens the branch at that turn', async () => {
  bmOpenCalls.length = 0;
  const v = box(); bmDraw(v, { bookmarks: ['planner:planner@1'], bookmarkedOnly: true });
  const btn = v.querySelector('[data-turn="planner:planner@1"] [data-act="bookmark-context"]');
  assert.ok(btn, 'context button on the bookmarked turn');
  btn.click(); await tick();
  assert.equal(bmOpenCalls.length, 1);
  assert.equal(bmOpenCalls[0][0], 'planner@1');
  assert.equal(bmOpenCalls[0][1]?.turn, 'planner:planner@1');
});

await bmCheck('7 two turns of one conversation bookmark independently', async () => {
  bmCalls.length = 0;
  const v = box(); bmDraw(v, { bookmarks: ['buddy:b1'] });
  assert.equal(bookmarkBtn(v, 'buddy:b1').getAttribute('aria-pressed'), 'true');
  assert.equal(bookmarkBtn(v, 'buddy:b2').getAttribute('aria-pressed'), 'false');
  bookmarkBtn(v, 'buddy:b2').click(); await tick();
  assert.equal(bmCalls[0].body.turn_id, 'buddy:b2');
  assert.equal(bookmarkBtn(v, 'buddy:b1').getAttribute('aria-pressed'), 'true');
  assert.equal(bookmarkBtn(v, 'buddy:b2').getAttribute('aria-pressed'), 'true');
});

globalThis.fetch = realFetch;
if (bmFailures.length) {
  console.error('BOOKMARK UI RED (missing behavior):\n' + bmFailures.join('\n'));
  process.exitCode = 1;
} else console.log('CONVERSATION OK');
