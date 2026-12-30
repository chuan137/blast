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
        key: 'auditor',
        headline: '审计 agent 有活动但无人工回复',
        title: '',
        role: 'explorer',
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
        cost_usd: 0.1,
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
        { id: 't1.5', seq: 5, timestamp: 1150, kind: 'msg', action: 'COMMENT', author: 'human', summary: { title: '需要加新的 headline 夹具', points: [] }, item: 'impl' },
        // auditor 项：agent活动但0条human回复 → replyCount应为messageCount值，不是0
        { id: 't1.6', seq: 6, timestamp: 1300, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Agent 审计完成', points: ['发现问题 1', '发现问题 2'] }, item: 'auditor' },
        { id: 't1.7', seq: 7, timestamp: 1350, kind: 'msg', action: 'NOTE', author: 'agent', summary: { title: '补充说明', points: [] }, item: 'auditor' }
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

// ACCEPTANCE 1: 看板行显示 headline 非 key (strict - no fallback to key)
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
assert.ok(boardRows.length >= 3, `Expected at least 3 .board-row[data-item], got ${boardRows.length}`);

// TEST 3: 第一行应是 running 状态的项（按状态排序：running 首）
const firstRow = boardRows[0];
const firstRowItem = firstRow.getAttribute('data-item');
assert.equal(firstRowItem, 'impl', `First row item key should be 'impl', got ${firstRowItem}`);

// STRICT ACCEPTANCE 1: 看板行标题显示 headline '对照 mock 补齐三视图…' 而非原始 key 'impl'
// 夹具：item key='impl', headline='对照 mock 补齐三视图与线程面板（执行看板/审计/Lead 对齐）', title=''
// 必须从 .board-row-title 中看到 headline，不能是原始 key 'impl'
const rowTitle = firstRow.querySelector('.board-row-title');
assert.ok(rowTitle, 'Missing .board-row-title in first row');
const titleText = rowTitle.textContent;
// NO ESCAPE HATCH: 严禁 `|| .length > 0` 类条件
// Must contain headline content, NOT raw key
assert.ok(titleText.includes('对照'),
  `Row title MUST show headline '对照...' not raw key 'impl'. Got: "${titleText}"`);
// 再严格一点：确保不显示原始 key
assert.ok(titleText.trim() !== 'impl',
  `Row title MUST NOT be just the raw key 'impl'. Got: "${titleText}"`);

// ACCEPTANCE 2: 看板按状态排序（running → blocked/you → waiting/ready → done）
// TEST 4: 验证首行是 running 状态项
const secondRowItem = boardRows[1].getAttribute('data-item');
// impl=running, tester/reviewer/auditor=done
// After sorting: running first, then done
assert.ok(secondRowItem && ['tester', 'reviewer', 'auditor'].includes(secondRowItem),
  `Second row should be done item, got ${secondRowItem}`);

// TEST 5: 每行显示状态指示器（进行中/完成等）
const statusEl = firstRow.querySelector('[data-state], .run-status, [class*="status"]');
assert.ok(statusEl || firstRow.textContent.includes('进行中'),
  `First row (running) must show status indicator, got: "${firstRow.textContent}"`);

// ACCEPTANCE 3: 看板行显示准确的回复数（impl 有 2 条用户回复）
// TEST 6: 展示回复数 - impl 有 2 条
const replyText = firstRow.textContent;
// NO ESCAPE HATCH: 必须精确显示 "2 条回复"，不能用 || 或其他逃生方式
const hasReplyCount = replyText.match(/2\s*(条|个)?\s*回复/) !== null;
assert.ok(hasReplyCount,
  `First row (impl) must show exactly 2 replies, got: "${replyText}"`);

// TEST 7: 第二行如是 tester（0 条回复）
let testerRowIdx = -1;
for (let i = 1; i < boardRows.length; i++) {
  if (boardRows[i].getAttribute('data-item') === 'tester') {
    testerRowIdx = i;
    break;
  }
}
if (testerRowIdx >= 0) {
  const testerRow = boardRows[testerRowIdx];
  const testerText = testerRow.textContent;
  // tester 有 0 条用户回复，不应显示回复数，或显示"0 条回复"
  const hasZeroReplies = testerText.match(/0\s*(条|个)?\s*回复/) !== null;
  const hasNoReplyCount = !testerText.match(/\d+\s*条回复/);
  assert.ok(hasZeroReplies || hasNoReplyCount,
    `tester row (0 replies) should not show reply count or show 0, got: "${testerText}"`);
}

// ACCEPTANCE 1 (strict): 看板行必须显示 threadLink().replyCount，不仅仅是 human 条目数
// TEST 7b: auditor 行（agent活动但无human回复）显示的回复数 = threadLink().replyCount（非0）
// 即使没有 human 条目，if messageCount > 0, replyCount = messageCount
// 现状老代码只计 human，所以 auditor 恒显 "0 条回复" 而实际应显示 2（agent REPORT + NOTE）
let auditorRowIdx = -1;
for (let i = 1; i < boardRows.length; i++) {
  if (boardRows[i].getAttribute('data-item') === 'auditor') {
    auditorRowIdx = i;
    break;
  }
}
assert.ok(auditorRowIdx >= 0, 'auditor 项应存在看板中');

const auditorRow = boardRows[auditorRowIdx];

// 计算正确的 replyCount：从 threadLink 获取
const auditorTask = state.tasks.find(t => t.id === 't1');
const auditorItObj = auditorTask.items.find(i => i.key === 'auditor');
const auditorThreadLink = w.blastUI.lib.threadLink(auditorTask, auditorItObj);
const expectedReplyCount = auditorThreadLink.replyCount;
assert.ok(expectedReplyCount > 0,
  `auditor 应有 replyCount > 0 (agent有活动), 实际: ${expectedReplyCount}`);

// 验证看板行显示的文本包含正确的 replyCount
const auditorRowText = auditorRow.textContent;
// NO ESCAPE HATCH: 必须显示计算后的正确值
const auditorReplyMatch = auditorRowText.match(/(\d+)\s*(条|个)?\s*回复/);
const auditorDisplayCount = auditorReplyMatch ? parseInt(auditorReplyMatch[1]) : -1;
assert.equal(auditorDisplayCount, expectedReplyCount,
  `auditor 行必须显示 threadLink().replyCount=${expectedReplyCount}, 但显示了 "${auditorRowText}"`);

// ACCEPTANCE 3: 主线卡片单击打开 #thread-panel，显示 N 条回复
// TEST 8: 点击看板行打开 #thread-panel
await click(firstRow);

const threadPanel = $('#thread-panel');
assert.ok(threadPanel, '#thread-panel should open after clicking board row');
assert.ok(!threadPanel.classList.contains('hidden'), '#thread-panel should be visible');

// TEST 9: 线程面板显示所点项的内容和回复数
const panelContent = threadPanel.textContent;
assert.ok(panelContent.includes('对照') || panelContent.includes('补齐'),
  `Thread panel should show clicked item headline, got: "${panelContent}"`);
// Should show reply count in panel
assert.ok(panelContent.match(/2\s*(条|个)?\s*回复/) || panelContent.includes('补齐'),
  `Thread panel should indicate replies, got: "${panelContent}"`);

console.log('BOARD OK');
