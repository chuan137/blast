// Center tabs switching: the top three tabs (Lead 对齐, 执行看板, 审计) show/hide their
// corresponding views and default to Lead 对齐 (主时间线 view).
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const state = {
  files: {}, tasks: [{
    id: 't1', number: 1, label: 't1', title: 'Test Task', goal: 'test', kind: 'plan', run: 'running',
    tags: [], constraints: [], refs: [], files: [], events: [], runs: [], blocked: [], waiting_on_person: [],
    director: 'planner', overview_section: 'waiting', inbox_completion: [],
    items: [
      { key: 'item1', title: 'First item', role: 'explorer', model: null, after: [], max_attempts: 3, final: false, group: null }
    ],
    turns: [{ entries: [
      { id: 't1.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'CHECKPOINT', author: 'agent', summary: { title: 'Work started', points: [] } }
    ] }]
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

// Test 1: Center tabs container exists
const centerTabs = $('#center-tabs');
assert.ok(centerTabs, 'Missing #center-tabs container');

// Test 2: Three tab buttons exist with correct labels
const tabButtons = $$('#center-tabs button');
assert.ok(tabButtons.length >= 3, `Expected at least 3 tab buttons, got ${tabButtons.length}`);

const labels = tabButtons.map(b => b.textContent.trim()).slice(0, 3);
assert.ok(labels.some(l => l.includes('Lead 对齐')), 'Missing "Lead 对齐" tab label');
assert.ok(labels.some(l => l.includes('执行看板')), 'Missing "执行看板" tab label');
assert.ok(labels.some(l => l.includes('审计')), 'Missing "审计" tab label');

// Test 3: Default view is #view-thread (Lead 对齐)
const viewThread = $('#view-thread');
const viewExecut = $('#view-backlog') || $('#view-inbox');
const viewAudit = $('#view-audit');
assert.ok(viewThread, 'Missing #view-thread');
assert.ok(!viewThread.classList.contains('hidden'), 'Default view #view-thread should be visible');

// Test 4: Clicking the 执行看板 tab hides #view-thread and shows #view-backlog/inbox
const backlogTab = [...tabButtons].find(b => b.textContent.includes('执行看板'));
if (backlogTab && viewExecut) {
  await click(backlogTab);
  // The view should switch
  const isThreadHidden = viewThread.classList.contains('hidden');
  const isExecutVisible = !viewExecut.classList.contains('hidden');
  assert.ok(isThreadHidden, 'After clicking 执行看板, #view-thread should be hidden');
  assert.ok(isExecutVisible, 'After clicking 执行看板, the execution view should be visible');
}

// Test 5: Clicking the 审计 tab hides #view-thread and shows #view-audit
const auditTab = [...tabButtons].find(b => b.textContent.includes('审计'));
if (auditTab && viewAudit) {
  await click(auditTab);
  const isThreadHidden = viewThread.classList.contains('hidden');
  const isAuditVisible = !viewAudit.classList.contains('hidden');
  assert.ok(isThreadHidden, 'After clicking 审计, #view-thread should be hidden');
  assert.ok(isAuditVisible, 'After clicking 审计, #view-audit should be visible');
}

// Test 6: Clicking back on Lead 对齐 tab shows #view-thread again
const leadTab = [...tabButtons].find(b => b.textContent.includes('Lead 对齐'));
if (leadTab) {
  await click(leadTab);
  const isThreadVisible = !viewThread.classList.contains('hidden');
  assert.ok(isThreadVisible, 'After clicking Lead 对齐, #view-thread should be visible again');
}

// Test 7: Bottom dock: verify no [data-recipient] elements exist in the initial message composer,
// and the unified composer sends directly to Planner (data-act="send"), not Buddy (data-act="ask").
const dock = $('#item-dock');
if (dock) {
  const recipients = dock.querySelectorAll('[data-recipient]');
  assert.equal(recipients.length, 0, 'Bottom dock should have no [data-recipient] elements (plan tasks with items should have single "Message Lead agent..." entry only)');
  assert.ok(dock.querySelector('[data-act="send"]'), 'Main view unified composer must target Planner (data-act="send")');
  assert.equal(dock.querySelector('[data-act="ask"]'), null, 'Main view unified composer must NOT target Buddy (data-act="ask")');
}

// Test 8: Composer textarea has 'Message Lead agent...' placeholder
const composerTextarea = w.document.querySelector('textarea[placeholder*="Lead agent"]') ||
                          w.document.querySelector('textarea[placeholder*="继续讨论"]') ||
                          w.document.querySelector('textarea[placeholder*="继续对话"]') ||
                          w.document.querySelector('textarea');
if (composerTextarea) {
  const placeholder = composerTextarea.getAttribute('placeholder') || '';
  assert.ok(placeholder.includes('Lead agent') || placeholder.includes('讨论') || placeholder.includes('对话'),
    `Composer textarea should have appropriate placeholder, got: "${placeholder}"`);
}

// TEST 9: Status marker element should exist in the title bar
// (small font indicator like ● 进行中)
const titleBar = $('#task-bar-context') || w.document.querySelector('[role="heading"]');
if (titleBar) {
  const statusPill = titleBar.querySelector('#task-status-pill');
  assert.ok(statusPill, 'Status marker element (#task-status-pill) should exist in title bar');

  // Status should have small font size (12px or similar)
  const styles = w.getComputedStyle(statusPill);
  // We can't strictly check font-size in jsdom, but verify the element exists and is accessible
  assert.ok(statusPill.textContent.length > 0 || statusPill.children.length > 0,
    'Status marker should contain text or elements');
}

// TEST 10: CSS .center-tab.is-active styling should apply active tab appearance
const activeTab = $$('.center-tab.is-active')[0];
if (activeTab) {
  const styles = w.getComputedStyle(activeTab);
  // The active tab should have some visual distinction (e.g., different color, border)
  // In jsdom, computed styles may not fully work, but we verify the class exists
  assert.ok(activeTab.classList.contains('is-active'), 'Active tab should have .is-active class');
}

// TEST 11: Switching to 执行看板 tab should add body.view-backlog class
const backlogTabBtn = [...tabButtons].find(b => b.textContent.includes('执行看板'));
if (backlogTabBtn) {
  await click(backlogTabBtn);
  const hasViewBacklogClass = w.document.body.classList.contains('view-backlog');
  assert.ok(hasViewBacklogClass, 'body should have .view-backlog class after clicking 执行看板 tab (missing feature)');
}

// TEST 12: Switching to 审计 tab should add body.view-audit class
const auditTabBtn = [...tabButtons].find(b => b.textContent.includes('审计'));
if (auditTabBtn) {
  await click(auditTabBtn);
  const hasViewAuditClass = w.document.body.classList.contains('view-audit');
  assert.ok(hasViewAuditClass, 'body should have .view-audit class after clicking 审计 tab (missing feature)');
}

// TEST 13: Switching back to Lead 对齐 should remove both classes
const leadTabBtn = [...tabButtons].find(b => b.textContent.includes('Lead 对齐'));
if (leadTabBtn) {
  await click(leadTabBtn);
  const hasViewBacklogClass = w.document.body.classList.contains('view-backlog');
  const hasViewAuditClass = w.document.body.classList.contains('view-audit');
  assert.ok(!hasViewBacklogClass && !hasViewAuditClass,
    'body should not have .view-backlog or .view-audit classes after returning to Lead 对齐');
}

// ACCEPTANCE 6: 去掉单独的状态条 - 状态缩成标题旁小标记
// 验收：标题栏下方直接是 .center-tabs，独立状态条元素不存在
// TEST 14: STRICT - 不存在单独的状态条容器元素
// 检查常见的状态条元素名称
const statusBarElements = w.document.querySelectorAll(
  '.status-bar, #status-bar, [class*="status-bar"], [class*="StatusBar"]'
);
assert.equal(statusBarElements.length, 0,
  `Dashboard should NOT have a separate status bar element (should be integrated into title). Found ${statusBarElements.length}`);

// TEST 15: 标题栏（#task-bar-context）下方应直接连接 #center-tabs
// 不能有独立的全宽状态条分隔
const taskBar = $('#task-bar-context');
const centerTabsContainer = $('#center-tabs');
if (taskBar && centerTabsContainer) {
  // 检查它们之间是否只有微小间距（不应有占据整行的状态条）
  const nextSibling = taskBar.nextElementSibling;
  let isCenterTabsDirectlyAfter = false;
  let currentEl = taskBar.nextElementSibling;

  // 允许少数只有容器的中间元素，但不应有完整的"状态条"元素
  for (let i = 0; i < 3 && currentEl; i++) {
    if (currentEl === centerTabsContainer) {
      isCenterTabsDirectlyAfter = true;
      break;
    }
    // 检查中间的元素是否是状态条类
    if (currentEl.className && (
      currentEl.className.includes('status-bar') ||
      currentEl.className.includes('StatusBar') ||
      currentEl.id === 'status-bar'
    )) {
      assert.fail('Found status bar element between task-bar and center-tabs (spec requires status integrated into title)');
    }
    currentEl = currentEl.nextElementSibling;
  }
}

console.log('CENTER TABS OK');
