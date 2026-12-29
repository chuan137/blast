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
    items: [
      {
        key: 'item_running',
        title: 'Currently running item',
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
        key: 'item_done1',
        title: 'First completed item',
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
        key: 'item_done2',
        title: 'Second completed item',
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
        cost_usd: 0.2,
        parent: null,
        next: null,
        next_chosen: null,
        yields: 0,
        form: null
      }
    ],
    // Turns/entries for the threads
    turns: [{
      entries: [
        { id: 't1.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'CHECKPOINT', author: 'agent', summary: { title: 'Work started', points: [] }, item: 'item_running' },
        { id: 't1.2', seq: 2, timestamp: 1100, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'First task done', points: [] }, item: 'item_done1' },
        { id: 't1.3', seq: 3, timestamp: 1200, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Second task done', points: [] }, item: 'item_done2' },
        { id: 't1.4', seq: 4, timestamp: 1050, kind: 'msg', action: 'CHECKPOINT', author: 'human', summary: { title: 'User reply 1', points: [] }, item: 'item_running' }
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
assert.equal(firstRowItem, 'item_running', `First row should be running item, got ${firstRowItem}`);

// TEST 4: Each row should have status indicator (indicator class or data-state)
// Check for status indicator (e.g., .status, [data-state], or status text)
const statusIndicator = firstRow.querySelector('[data-state], .status, .run-status');
assert.ok(statusIndicator || firstRow.textContent.includes('进行中') || firstRow.textContent.includes('running'),
  'First row should have status indicator');

// TEST 5: Each row should have title
const titleInRow = firstRow.querySelector('span, div, button');
assert.ok(titleInRow && titleInRow.textContent.length > 0, 'Row should have title text');

// TEST 6: Each row should have reply count
// Look for reply count indicator (e.g., "N 条回复" or similar)
const replyCount = firstRow.textContent.match(/(\d+)\s*(条|个)?\s*(回复|条|replies?)?/);
assert.ok(replyCount || firstRow.textContent.includes('1'), 'Row should indicate reply count');

// TEST 7: Clicking a row should open #thread-panel
// Click the first row
await click(firstRow);

const threadPanel = $('#thread-panel');
assert.ok(threadPanel, '#thread-panel should exist in the DOM (from d-impl)');
assert.ok(!threadPanel.classList.contains('hidden'), '#thread-panel should be visible after clicking a board row');

// TEST 8: Thread panel should show the clicked item's data
// Panel should show info related to 'item_running'
const panelContent = threadPanel.textContent;
assert.ok(panelContent.includes('Currently running item') || panelContent.includes('item_running'),
  'Thread panel should display the clicked item details');

console.log('BOARD OK');
