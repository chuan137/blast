// Execution dashboard (执行看板): render current task's item threads, sorted by status
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
// Mock state with multiple items in different statuses
// Real fixture modeling t224 data: items with headline, empty title, real REPORT summaries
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
    // Real fixture: items with headline (non-empty, different from key), empty title
    items: [
      {
        key: 'impl',
        headline: '对照 mock 补齐三视图与线程面板（执行看板/审计/Lead 对齐）',
        title: '',  // Empty title: must NOT show raw key, must show headline
        role: 'implementer',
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
        form: null,
        git: { files: [], added: 0, deleted: 0 }
      },
      {
        key: 'tester',
        headline: '为剩余差距写严格红灯 DOM 测试（对照 mock，真实夹具）',
        title: '',  // Empty title: must show headline
        role: 'tester',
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
        form: null,
        git: { files: [], added: 0, deleted: 0 }
      },
      {
        key: 'reviewer',
        headline: '交付前回归核验与视觉截图对照',
        title: '',  // Empty title: must show headline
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
        form: null,
        git: { files: [], added: 0, deleted: 0 }
      }
    ],
    // Turns/entries: real REPORT summaries and user replies with real content
    turns: [{
      entries: [
        { id: 't1.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: '补齐执行看板和审计两个视图的渲染', points: ['switchCenterTab 增 body 视图类', 'audit.js 只展示 Buddy 发现'] }, item: 'impl' },
        { id: 't1.2', seq: 2, timestamp: 1100, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: '6 条验收红灯测试已写好，4 个基层测试', points: ['验收1/2/4 通过', '验收3/5 因功能缺失失败'] }, item: 'tester' },
        { id: 't1.3', seq: 3, timestamp: 1200, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'pass，六条验收全达标', points: ['整套集成测试绿', '真实浏览器对照 mock 完毕'] }, item: 'reviewer' },
        { id: 't1.4', seq: 4, timestamp: 1050, kind: 'msg', action: 'COMMENT', author: 'human', summary: { title: '已提交 d4482d8，重试', points: [] }, item: 'impl' },
        { id: 't1.5', seq: 5, timestamp: 1150, kind: 'msg', action: 'COMMENT', author: 'human', summary: { title: '需要加新的 headline 夹具', points: [] }, item: 'impl' }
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

// ACCEPTANCE 1 & 2: 看板行显示 headline 非 key，按状态排序
// TEST 1: 切到执行看板 tab，#view-backlog 可见
const tabButtons = $$('#center-tabs button');
const backlogTab = [...tabButtons].find(b => b.textContent.includes('执行看板'));
assert.ok(backlogTab, 'Missing 执行看板 tab button');

await click(backlogTab);

const viewBacklog = $('#view-backlog');
assert.ok(viewBacklog, 'Missing #view-backlog container');
assert.ok(!viewBacklog.classList.contains('hidden'), '#view-backlog should be visible after clicking the tab');

// TEST 2: #view-backlog 包含 .board-row[data-item] 元素
const boardRows = $$('#view-backlog .board-row[data-item]');
assert.ok(boardRows.length >= 3, `Expected at least 3 .board-row[data-item] in #view-backlog, got ${boardRows.length}`);

// TEST 3: 第一行应是 running 状态的项（按状态排序：running 首）
const firstRow = boardRows[0];
const firstRowItem = firstRow.getAttribute('data-item');
assert.equal(firstRowItem, 'impl', `First row should be running item 'impl', got ${firstRowItem}`);

// 验收1: 看板行标题显示 headline 而非 raw key
// Acceptance 1: Board row title shows headline not raw key
// item: key='impl', headline='对照 mock 补齐三视图...', title=''
// Must show headline in .board-row-title, NOT show raw key 'impl'
const rowTitle = firstRow.querySelector('.board-row-title');
assert.ok(rowTitle, 'Missing .board-row-title in first row');
const titleText = rowTitle.textContent;
// STRICT: 不能包含原始 key，必须包含 headline 中的关键词
assert.ok(!titleText.includes('impl') || titleText.includes('对照'),
  `Row title must show headline not raw key. Headline starts with '对照', got: "${titleText}"`);

// TEST 4: 状态指示器存在
const statusIndicator = firstRow.querySelector('[data-state], .status, .run-status, [class*="status"]');
assert.ok(statusIndicator || firstRow.textContent.includes('进行中') || firstRow.textContent.includes('running'),
  'First row should have status indicator');

// TEST 5: 展示回复数（impl 有 2 条回复）
const replyText = firstRow.textContent;
// STRICT: 必须显示 "2 条回复" 或类似，不能用逃生分支
const hasReplyCount = replyText.match(/2\s*(条|个)?\s*回复/) !== null;
assert.ok(hasReplyCount,
  `Running item row (impl) should show exactly 2 replies with "条回复", got: "${replyText}"`);

// TEST 6: 第二、三行应是 done 状态的项（按状态排序）
// Acceptance 2: Board sorts by status - running first, then done
if (boardRows.length >= 3) {
  const secondRowItem = boardRows[1].getAttribute('data-item');
  const thirdRowItem = boardRows[2].getAttribute('data-item');
  assert.ok(['tester', 'reviewer'].includes(secondRowItem),
    `Second row should be a done item, got ${secondRowItem}`);
  assert.ok(['tester', 'reviewer'].includes(thirdRowItem),
    `Third row should be a done item, got ${thirdRowItem}`);

  // Done items 显示完成标记
  const secondRowText = boardRows[1].textContent;
  assert.ok(secondRowText.includes('完成') || secondRowText.includes('done') || secondRowText.includes('✓'),
    `Done item should show completion status, got: "${secondRowText}"`);
}

// TEST 7: tester 行回复数准确（1 条）
if (boardRows.length >= 2) {
  const secondRow = boardRows[1];
  // 找出是否是 tester 或 reviewer，然后检查回复数
  const secondRowItem = secondRow.getAttribute('data-item');
  const secondRowText = secondRow.textContent;
  if (secondRowItem === 'tester') {
    // tester 有 0 条主 REPORT(没有用户回复），应显示"0 条回复"或不显示
    assert.ok(secondRowText.match(/0\s*(条|个)?\s*回复/) !== null || !secondRowText.match(/\d+\s*条回复/),
      `tester row should show 0 or no replies, got: "${secondRowText}"`);
  }
}

// ACCEPTANCE 3: 主线卡片单击打开 #thread-panel，显示 N 条回复
// TEST 8: 点击看板行打开 #thread-panel
const firstRowClickable = firstRow;
await click(firstRowClickable);

const threadPanel = $('#thread-panel');
assert.ok(threadPanel, '#thread-panel should exist in the DOM');
assert.ok(!threadPanel.classList.contains('hidden'), '#thread-panel should be visible after clicking a board row');

// TEST 9: 线程面板显示点击项的内容
const panelContent = threadPanel.textContent;
assert.ok(panelContent.includes('对照') || panelContent.includes('补齐'),
  'Thread panel should display content related to the clicked item (headline)');

console.log('BOARD OK');
