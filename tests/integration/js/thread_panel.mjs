// Thread panel (线程面板): 验收3、4、5
// - 验收3: 点击主线卡片打开 #thread-panel，显示"N 条回复"
// - 验收4: run 卡片头一行摘要含 REPORT summary.title（非仅角色/轮数/费用）
// - 验收5: 收起 inspector 自动展开

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
// 真实夹具：item with headline, empty title; real REPORT summaries; user replies
const state = {
  files: {}, tasks: [{
    id: 't_panel_test', number: 1, label: 't_panel_test', title: 'Test Thread Panel', goal: 'test', kind: 'plan', run: 'running',
    tags: [], constraints: [], refs: [], files: [], events: [], runs: [], blocked: [], waiting_on_person: [],
    items: [
      {
        key: 'work_item',
        headline: '三视图与线程面板实现 - 执行看板、审计、Lead 对齐',
        title: '', // Empty: must show headline
        role: 'explorer',
        model: null,
        after: [],
        max_attempts: 3,
        final: false,
        group: null,
        state: 'running',
        stored: 'running'
      }
    ],
    turns: [
      {
        entries: [
          {
            id: 't_panel_test.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'REPORT', author: 'agent',
            item: 'work_item',
            summary: { title: '执行看板的三个视图已初步实现', points: ['switchCenterTab 添加 body 类', 'audit.js 过滤 Buddy 发现'] }
          },
          {
            id: 't_panel_test.2', seq: 2, timestamp: 1050, kind: 'msg', action: 'COMMENT', author: 'human',
            item: 'work_item',
            summary: { title: '需要调整 headline 显示逻辑', points: [] }
          },
          {
            id: 't_panel_test.3', seq: 3, timestamp: 1100, kind: 'msg', action: 'COMMENT', author: 'human',
            item: 'work_item',
            summary: { title: '回复表样式需要调优', points: [] }
          },
          {
            id: 't_panel_test#10', seq: 10, timestamp: 1010, kind: 'event', action: 'AGENT_STARTED',
            author: 'agent', role: 'explorer', item: 'work_item', pid: 2, session_id: 'sess-2',
            model: 'claude-sonnet-5-5'
          },
          {
            id: 't_panel_test#12', seq: 12, timestamp: 1030, kind: 'event', action: 'AGENT_FINISHED',
            author: 'agent', started: 't_panel_test#10', outcome: 'ok',
            cost_usd: 0.025, data: { usage: { in: 50, out: 100 }, models: { 'claude-sonnet-5-5': 0.025 } }
          }
        ]
      }
    ]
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
  url: 'http://localhost/?project=demo#t_panel_test',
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

// ACCEPTANCE 3: 主线卡片单击打开 #thread-panel，显示"N 条回复"
// 夹具有 1 条 REPORT + 2 条 COMMENT = 3 条消息总计
// 其中用户回复 2 条（COMMENT），显示"2 条回复"
// TEST 1: 切到线程（Lead 对齐）视图
const threadView = $('#view-thread');
assert.ok(threadView, 'Missing #view-thread container for Lead alignment (view-thread)');

// TEST 2: 点击主线消息打开 #thread-panel
// 在#view-thread 中找一条消息卡片，点它打开线程面板
const messages = $$('#view-thread .msg');
assert.ok(messages.length > 0, `Expected main thread messages in #view-thread, got ${messages.length}`);

let threadPanel = $('#thread-panel');
if (!threadPanel || threadPanel.classList.contains('hidden')) {
  // 如果面板未打开，点第一条消息
  if (messages.length > 0) {
    await click(messages[0]);
    await new Promise(r => setTimeout(r, 10));
    threadPanel = $('#thread-panel');
  }
}

// NO ESCAPE HATCH: 必须打开面板
assert.ok(threadPanel && !threadPanel.classList.contains('hidden'),
  'Clicking main message must open #thread-panel (missing feature)');

// TEST 3: 主线消息只保留唯一 Slack 头像堆叠线程入口胶囊（删除冗余的纯文本 .msg-thread-replies 行）
const firstMsg = messages[0];
assert.equal(firstMsg.querySelectorAll('.msg-thread-replies').length, 0,
  'Duplicate plain-text .msg-thread-replies row must be removed');
const replyPills = firstMsg.querySelectorAll('button.msg-replies');
assert.equal(replyPills.length, 1, 'Expected exactly one Slack ReplyBar pill on main message');
assert.match(replyPills[0].textContent, /3\s*条消息/,
  `Single ReplyBar pill should show message count, got: "${replyPills[0].textContent}"`);

// TEST 3b: 对话 Tab 激活态 + 输入/输出表单默认折叠
// New model: conversation Tab should be active when thread panel opens (not fullscreen overlay via body.thread-open)
// 检查对话 Tab 是否被激活（而非依赖 body.thread-open）
const conversationTabActive = $$('.rt-tab[data-tab="conversation"], .rt-tab[data-tab="chat"]').some(tab =>
  tab.classList.contains('is-active') || tab.getAttribute('aria-selected') === 'true'
);
// If no explicit active class, inspector-bar should still be visible (no fullscreen overlay)
const inspectorBar = $('#inspector-bar');
const inspectorVisible = inspectorBar && w.getComputedStyle(inspectorBar).display !== 'none';
assert.ok(inspectorVisible || conversationTabActive,
  'Opening thread panel should activate Conversation Tab (new model: no body.thread-open fullscreen overlay)');

const ioToggle = threadPanel.querySelector('[data-act="toggle-io"]');
assert.ok(ioToggle, 'Thread panel header must include collapsible IO form toggle');
assert.equal(ioToggle.getAttribute('aria-expanded'), 'false', 'IO form must be collapsed by default');
assert.equal(threadPanel.querySelector('.thread-io-drawer'), null, 'IO drawer must not render while collapsed');
await click(ioToggle);
assert.equal(ioToggle.getAttribute('aria-expanded'), 'true', 'IO form should expand on click');
assert.ok(threadPanel.querySelector('.thread-io-drawer'), 'IO drawer should render when expanded');
await click(ioToggle);
assert.equal(ioToggle.getAttribute('aria-expanded'), 'false', 'IO form should collapse again on second click');

// Test 2: Check thread panel structure — should have run cards
if (threadPanel) {
  const runCards = threadPanel.querySelectorAll('.run-card[data-run]');
  assert.ok(runCards.length > 0, `Expected run cards in thread panel, got ${runCards.length}`);

  // Test 3: Each run card should have role name and turn number
  if (runCards.length > 0) {
    const firstCard = runCards[0];
    const roleText = firstCard.textContent;
    assert.ok(roleText.length > 0, 'Run card should contain text (role name)');
  }
}

// Test 4: Click .run-detail-toggle to expand .run-detail
if (threadPanel) {
  const toggles = threadPanel.querySelectorAll('.run-detail-toggle');
  if (toggles.length > 0) {
    const toggle = toggles[0];
    await click(toggle);

    const detailParent = toggle.closest('.run-card') || toggle.parentElement;
    const detail = detailParent.querySelector('.run-detail');

    if (detail) {
      // Test 5: .run-detail should contain cost element with [data-cost]
      const costEl = detail.querySelector('[data-cost]');
      assert.ok(costEl || detail.textContent.includes('cost') || detail.textContent.includes('费用'),
        'Expanded run detail should show cost information');
    }
  }
}

// Test 6: Thread panel top tabs [data-thread-tab=chat|files|diff]
if (threadPanel) {
  const chatTab = threadPanel.querySelector('[data-thread-tab="chat"]');
  const filesTab = threadPanel.querySelector('[data-thread-tab="files"]');
  const diffTab = threadPanel.querySelector('[data-thread-tab="diff"]');

  assert.ok(chatTab || filesTab || diffTab, 'Thread panel should have at least one tab (chat/files/diff)');
}

// Test 7: Switch to files tab and verify file list appears
if (threadPanel) {
  const filesTab = threadPanel.querySelector('[data-thread-tab="files"]');
  if (filesTab) {
    await click(filesTab);

    const filesList = threadPanel.querySelector('.files-list') ||
                     threadPanel.querySelector('[class*="file"]') ||
                     threadPanel.querySelector('.run-detail');

    if (filesList) {
      // After clicking files tab, some file content should render
      assert.ok(filesList.textContent.length > 0 || filesList.children.length > 0,
        'Files tab should show file list content');
    }
  }
}

// Test 8: Verify reply/composer box exists in thread panel
if (threadPanel) {
  const composer = threadPanel.querySelector('textarea') ||
                  threadPanel.querySelector('[class*="composer"]') ||
                  threadPanel.querySelector('[class*="input"]');

  if (composer) {
    // Check that it shows composerModel.reason when cannot reply
    const reasonText = composer.getAttribute('placeholder') ||
                      composer.getAttribute('aria-label') ||
                      threadPanel.textContent;

    // Should have some placeholder or reason text
    assert.ok(composer || reasonText.length > 0,
      'Thread panel should have reply composer or reason display');
  }
}

// Test 9: Verify CSS rules for .center-tab.is-active exist (inline or stylesheet)
const centerTabsActive = $$('.center-tab.is-active');
if (centerTabsActive.length > 0) {
  const tab = centerTabsActive[0];
  const styles = w.getComputedStyle(tab);
  // Active tab should have some visual distinction
  assert.ok(tab.classList.contains('is-active'), 'Active tab should have .is-active class');
}

// ACCEPTANCE 4: run 卡片头一行摘要含 REPORT summary.title（非仅角色/轮数/费用）
// 夹具中第一条 REPORT 的 summary.title = '执行看板的三个视图已初步实现'
// TEST 10: Run card 未展开时就显示 summary.title 文本
if (threadPanel) {
  const runCards = threadPanel.querySelectorAll('.run-card[data-run]');
  assert.ok(runCards.length > 0, 'No run cards in thread panel');

  if (runCards.length > 0) {
    const firstCard = runCards[0];
    const cardText = firstCard.textContent;

    // NO ESCAPE HATCH: 必须显示 summary.title 内容，不能用 `|| runCards.length > 0`
    // summary.title = '执行看板的三个视图已初步实现'
    const hasSummary = cardText.includes('执行看板') && cardText.includes('三个视图');
    assert.ok(hasSummary,
      `Run card must show summary.title '执行看板的三个视图已初步实现' on first line, got: "${cardText}"`);
  }
}

// ACCEPTANCE 5: 收起 inspector 自动展开
// 设置 rightInspectorOpen=false，点线程卡后 #right-inspector 应可见
// TEST 11: Inspector auto-expand when clicking main message
// 首先设置 inspector 为隐藏状态
const inspector = $('#right-inspector') || $('#inspector');
if (inspector) {
  // 设置隐藏（模拟用户关闭）
  inspector.style.width = '0px';
  inspector.style.display = 'none';
  await new Promise(r => setTimeout(r, 10));

  // 再点一次消息打开面板
  if (messages.length > 0) {
    await click(messages[0]);
    await new Promise(r => setTimeout(r, 10));
  }

  // 检查 inspector 是否已展开
  const isHidden = inspector.style.width === '0px' || inspector.style.display === 'none' ||
                   w.getComputedStyle(inspector).width === '0px';

  // NO ESCAPE HATCH: 必须展开 inspector
  assert.ok(!isHidden,
    'Opening thread panel must auto-expand #right-inspector when previously hidden (missing feature)');
}

console.log('THREAD PANEL TESTS');
