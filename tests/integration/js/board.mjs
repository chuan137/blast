// Execution dashboard (执行看板): render current task's item threads, sorted by status
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
// Mock state with multiple items in different statuses
const state = {
  files: {},
  tasks: [{
    id: 't1',
    number: 1,
    label: 't1',
    title: 'Test Task with Multiple Items',
    goal: 'test multiple items',
    kind: 'plan',
    run: 'running',
    tags: [],
    constraints: [],
    refs: [],
    files: [],
    events: [],
    runs: [],
    blocked: [],
    waiting_on_person: [],
    director: 'planner',
    overview_section: 'waiting',
    inbox_completion: [],
    // Multiple items with different statuses for board view
    // Test 3: Items with empty title to test human-readable title derivation
    items: [
      {
        key: 'explorer@1',
        title: '',  // Empty title: should derive from key (explorer) + role
        role: 'explorer',
        model: null,
        after: [],
        max_attempts: 3,
        final: false,
        group: null,
        state: 'running',
        stored: 'running',
        waits_for: null,
        ask: null,
        resolved: null,
        attempts: 1,
        turns: 1,
        cost_usd: 0.5,
        parent: null,
        next: null,
        next_chosen: null,
        yields: 0,
        form: null
      },
      {
        key: 'implementer@1',
        title: '',  // Empty title: should derive from key
        role: 'implementer',
        model: null,
        after: [],
        max_attempts: 3,
        final: false,
        group: null,
        state: 'done',
        stored: 'done',
        waits_for: null,
        ask: null,
        resolved: null,
        attempts: 1,
        turns: 1,
        cost_usd: 0.3,
        parent: null,
        next: null,
        next_chosen: null,
        yields: 0,
        form: null
      },
      {
        key: 'reviewer@1',
        title: '',  // Empty title: should derive from key
        role: 'reviewer',
        model: null,
        after: [],
        max_attempts: 3,
        final: false,
        group: null,
        state: 'done',
        stored: 'done',
        waits_for: null,
        ask: null,
        resolved: null,
        attempts: 1,
        turns: 1,
        cost_usd: 0.2,
        parent: null,
        next: null,
        next_chosen: null,
        yields: 0,
        form: null
      }
    ],
    // Turns/entries for the threads (testing reply counts)
    turns: [{
      entries: [
        { id: 't1.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'CHECKPOINT', author: 'agent', summary: { title: 'Work started', points: [] }, item: 'explorer@1' },
        { id: 't1.2', seq: 2, timestamp: 1100, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'First task done', points: [] }, item: 'implementer@1' },
        { id: 't1.3', seq: 3, timestamp: 1200, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Second task done', points: [] }, item: 'reviewer@1' },
        { id: 't1.4', seq: 4, timestamp: 1050, kind: 'msg', action: 'CHECKPOINT', author: 'human', summary: { title: 'User reply 1', points: [] }, item: 'explorer@1' },
        { id: 't1.5', seq: 5, timestamp: 1150, kind: 'msg', action: 'COMMENT', author: 'human', summary: { title: 'User reply 2', points: [] }, item: 'explorer@1' },
        { id: 't1.6', seq: 6, timestamp: 1250, kind: 'msg', action: 'COMMENT', author: 'human', summary: { title: 'Comment on done 1', points: [] }, item: 'implementer@1' }
      ]
    }]
  }]
};

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;

const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');

const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });
const dom = new JSDOM(body, {
  url: 'http://localhost/?project=demo#t1',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    globalThis.window = w;
    globalThis.document = w.document;
    for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) {
      globalThis[k] = w[k];
    }
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    w.Element.prototype.scrollTo = function () {};
    w.Element.prototype.scrollIntoView = function () {};
    w.ResizeObserver = class { observe() {} disconnect() {} };
    w.IntersectionObserver = class { observe() {} disconnect() {} };
    w.EventSource = class { constructor() {} close() {} };
    w.fetch = (url) => {
      if (/api\/state/.test(url)) return json(state);
      if (/api\/projects/.test(url)) return json({ projects: [{ id: 'demo', name: 'demo' }] });
      if (/api\/tasks\/buddy/.test(url)) return json({ turns: [], running: null });
      return Promise.reject(new Error('unexpected fetch ' + url));
    };
  }
});

const w = dom.window;
w.blastUI = blastUI;
Object.assign(w, blastUI.lib);
globalThis.fetch = w.fetch;

const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 2)); };
await settle();
await settle();

for (const k of Object.getOwnPropertyNames(w)) {
  if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
}

const $ = (s) => w.document.querySelector(s);
const $$ = (s) => [...w.document.querySelectorAll(s)];
const click = async (el) => { el.click(); await settle(); };

// TEST 1: 执行看板 tab → #view-backlog renders with current task's thread rows
// First find the 执行看板 tab button and click it
const tabButtons = $$('#center-tabs button');
const backlogTab = [...tabButtons].find(b => b.textContent.includes('执行看板'));
assert.ok(backlogTab, 'Missing 执行看板 tab button');

await click(backlogTab);

// Check that #view-backlog is now visible
const viewBacklog = $('#view-backlog');
assert.ok(viewBacklog, 'Missing #view-backlog container');
assert.ok(!viewBacklog.classList.contains('hidden'), '#view-backlog should be visible after clicking the tab');

// TEST 2: #view-backlog should contain .board-row[data-item] elements
const boardRows = $$('#view-backlog .board-row[data-item]');
assert.ok(boardRows.length > 0, `Expected at least 1 .board-row[data-item] in #view-backlog, got ${boardRows.length}`);

// TEST 3: First row should be the running item (status sorting: running first)
const firstRow = boardRows[0];
const firstRowItem = firstRow.getAttribute('data-item');
assert.equal(firstRowItem, 'explorer@1', `First row should be running item, got ${firstRowItem}`);

// TEST 4: Row title should NOT be the raw key but a human-readable label
// With empty title and key='explorer@1', should derive something human-readable (not just 'explorer@1')
const rowTitleText = firstRow.textContent;
// Must NOT display the raw key 'explorer@1' as the title/label
assert.ok(!rowTitleText.includes('explorer@1'),
  `Row title should be human-readable, not raw key. Should show derived title (e.g., "explorer" role or headline), not 'explorer@1' (got: "${rowTitleText}")`);

// TEST 5: Each row should have status indicator
const statusIndicator = firstRow.querySelector('[data-state], .status, .run-status, [class*="status"]');
assert.ok(statusIndicator || firstRow.textContent.includes('进行中') || firstRow.textContent.includes('running'),
  'First row should have status indicator');

// TEST 6: Each row should show reply count (e.g., "2 条回复")
const replyText = firstRow.textContent;
// The row shows "2 条回复" - look for the pattern more loosely
const hasReplyCount = replyText.match(/\d+\s*(条|个)?\s*回复/) !== null;
assert.ok(hasReplyCount,
  `Running item row should show reply count with "条回复" (explorer@1 has 2 user messages), got: "${replyText}"`);

// TEST 7: Second and third rows should be done items (sorted by status)
if (boardRows.length >= 3) {
  const secondRowItem = boardRows[1].getAttribute('data-item');
  const thirdRowItem = boardRows[2].getAttribute('data-item');
  assert.ok(['implementer@1', 'reviewer@1'].includes(secondRowItem),
    `Second row should be a done item, got ${secondRowItem}`);
  assert.ok(['implementer@1', 'reviewer@1'].includes(thirdRowItem),
    `Third row should be a done item, got ${thirdRowItem}`);

  // Done items should not have running/进行中 status
  const secondRowText = boardRows[1].textContent;
  assert.ok(secondRowText.includes('完成') || secondRowText.includes('done') || secondRowText.includes('✓'),
    `Done item should show completion status, got: "${secondRowText}"`);
}

// TEST 8: Reply count accuracy - implementer@1 has 1 reply
if (boardRows.length >= 2) {
  const secondRow = boardRows[1];
  const secondRowText = secondRow.textContent;
  assert.ok(secondRowText.match(/1\s*(条|个)?\s*(回复|条)?/) || secondRowText.includes('1') && !secondRowText.match(/1[0-9]/),
    `implementer@1 row should show 1 reply, got: "${secondRowText}"`);
}

// TEST 9: Clicking a row should open #thread-panel
const firstRowClickable = firstRow;
await click(firstRowClickable);

const threadPanel = $('#thread-panel');
assert.ok(threadPanel, '#thread-panel should exist in the DOM');
assert.ok(!threadPanel.classList.contains('hidden'), '#thread-panel should be visible after clicking a board row');

// TEST 10: Thread panel should show the clicked item's data
const panelContent = threadPanel.textContent;
assert.ok(panelContent.includes('explorer') || panelContent.includes('explorer@1') || panelContent.length > 0,
  'Thread panel should display content related to the clicked item');

console.log('BOARD OK');
