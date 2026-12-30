// Right panel restructuring: Conversation as sibling Tab (not fullscreen overlay)
// and blank space fix when closing or switching tabs.
//
// 验收契约：
// 1. #right-tabs 内含「对话」平级 Tab，与「时间线/文件/改动」并列（存在对应 .rt-tab 按钮）
// 2. 切到「对话」Tab 时 #inspector-bar 与 #right-tabs 仍可见（无 display:none 全屏遮盖）
// 3. 复现并锁定空白 bug：打开对话后点「×」关闭或切到「时间线」，#right-timeline 无 .hidden 残留且渲染出内容
// 4. thread-panel.js 内不再有「← 返回时间线」返回按钮
// 5. 对话内点击文件行→切到「文件」Tab；点击改动行→切到「改动」Tab
// 6. 点击主线卡片 → 右面板打开并切到「对话」Tab 渲染线程
// 7. 不改写原生 querySelectorAll（移除 static/dashboard.html 中的 :contains() 全局补丁）
//
// 检查失败会先收集，最后统一抛出，因此每条验收都会被执行。

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;

// Real fixture: item with REPORT and COMMENTs, files and changes
const state = {
  files: {
    'src/index.js': { type: 'text', value: 'export function hello() {}' },
    'docs/README.md': { type: 'text', value: '# My Project\nThis is a test.' }
  },
  tasks: [{
    id: 't_conversation_tab', number: 1, label: 't_conversation_tab', title: 'Test Conversation Tab Sibling', goal: 'test', kind: 'plan',
    run: 'running', tags: [], constraints: [], refs: [], files: ['src/index.js', 'docs/README.md'], events: [], runs: [], blocked: [], waiting_on_person: [],
    items: [
      {
        key: 'work_item',
        headline: 'Restructure right panel: conversation as Tab',
        title: '',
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
            id: 't_conversation_tab.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'REPORT', author: 'agent',
            item: 'work_item',
            summary: { title: 'Conversation tab implemented as sibling', points: ['Now visible in right panel', 'No fullscreen overlay'] }
          },
          {
            id: 't_conversation_tab.2', seq: 2, timestamp: 1050, kind: 'msg', action: 'COMMENT', author: 'human',
            item: 'work_item',
            summary: { title: 'Good progress', points: [] }
          }
        ]
      }
    ],
    changes: {
      'src/index.js': {
        type: 'diff',
        status: 'modified',
        additions: 2,
        deletions: 1,
        patch: '--- a/src/index.js\n+++ b/src/index.js\n@@ -1 +1,3 @@\n export function hello() {}\n+export function goodbye() {}\n'
      }
    }
  }]
};

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;

const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');

const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });

// 验收7：页面脚本执行前保存原生 querySelectorAll，执行后应仍是同一个函数
let nativeDocQSA = null;
let nativeElQSA = null;

const dom = new JSDOM(body, {
  url: 'http://localhost/?project=demo#t_conversation_tab',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    nativeDocQSA = w.Document.prototype.querySelectorAll;
    nativeElQSA = w.Element.prototype.querySelectorAll;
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

// 每次查询都重新取 DOM：Tab 按钮和消息可能重渲染
const $ = (s) => w.document.querySelector(s);
const $$ = (s) => [...w.document.querySelectorAll(s)];
const rtButtons = () => $$('.rt-tab');
const tabBtn = (key) => $(`#right-tabs [data-tab="${key}"]`);
const click = async (el) => { el.click(); await settle(); };

const failures = [];
const step = async (name, fn) => {
  try { await fn(); } catch (e) { failures.push(`[${name}] ${e.message}`); }
};

const assertConversationOpen = (where) => {
  const tp = $('#thread-panel');
  assert.ok(tp, `${where}: missing #thread-panel`);
  assert.ok(!tp.classList.contains('hidden'), `${where}: #thread-panel must not have .hidden (conversation must be open)`);
  assert.ok(tp.textContent.trim().length > 0, `${where}: #thread-panel must render conversation content`);
};

const assertTimelineShown = (where) => {
  const rt = $('#right-timeline');
  assert.ok(rt, `${where}: missing #right-timeline`);
  assert.ok(!rt.classList.contains('hidden'), `${where}: #right-timeline must not have .hidden residue`);
  assert.ok(rt.textContent.trim().length > 0, `${where}: #right-timeline must render content, not blank`);
};

// 点击主线卡片打开对话，并断言对话已打开
const openConversation = async (where) => {
  const cards = $$('#view-thread .msg');
  assert.ok(cards.length > 0, `${where}: no main-thread card rendered (#view-thread .msg); fixture must produce one`);
  await click(cards[0]);
  assertConversationOpen(where);
};

// TEST 1: 验收1 - #right-tabs 内含「对话」平级 Tab，与「时间线/文件/改动」并列
const rightTabs = $('#right-tabs');
assert.ok(rightTabs, 'Missing #right-tabs element (expected right panel tabs bar)');

const rtTabButtons = rtButtons();
assert.ok(rtTabButtons.length >= 3,
  `Expected at least 3 sibling tabs (Timeline/Files/Changes + Conversation), got ${rtTabButtons.length}`);

const hasConversationTab = rtTabButtons.some(tab => {
  const text = tab.textContent || '';
  return text.includes('对话') || text.includes('chat') || tab.dataset.tab === 'conversation' || tab.dataset.tab === 'chat';
});
assert.ok(hasConversationTab,
  'No .rt-tab button found for Conversation (对话) - must be sibling tab, not nested in Timeline');

// TEST 2: 验收2 - 切到「对话」Tab 时 #right-tabs 与 #inspector-bar 仍可见，无全屏遮盖
await step('TEST 2 对话 Tab 不遮盖面板', async () => {
  const conversationTab = rtButtons().find(tab => {
    const text = tab.textContent || '';
    return text.includes('对话') || text.includes('chat') || tab.dataset.tab === 'conversation' || tab.dataset.tab === 'chat';
  });
  assert.ok(conversationTab, 'No .rt-tab button found for Conversation (对话)');
  await click(conversationTab);

  const tabsEl = $('#right-tabs');
  assert.ok(tabsEl && !tabsEl.classList.contains('hidden'),
    '#right-tabs must stay visible when conversation tab is active');

  const inspectorBar = $('#inspector-bar');
  assert.ok(inspectorBar, 'Missing #inspector-bar element');

  const inspectorStyle = w.getComputedStyle(inspectorBar);
  assert.notEqual(inspectorStyle.display, 'none',
    '#inspector-bar must remain visible when conversation tab is active (no fullscreen overlay with body.thread-open)');

  const hasThreadOpenClass = w.document.body.classList.contains('thread-open');
  assert.ok(!hasThreadOpenClass,
    'Opening Conversation tab must NOT add body.thread-open (old fullscreen overlay model is removed)');
});

// TEST 3: 验收3 - 复现并锁定空白 bug：关闭「×」或切到「时间线」后，#right-timeline 无 .hidden 残留且渲染出内容
await step('TEST 3 关闭与切换后时间线不空白', async () => {
  await openConversation('TEST 3 open');

  const closeBtn = $('#thread-panel .thread-panel-close');
  assert.ok(closeBtn, 'Missing #thread-panel .thread-panel-close (×) button');
  await click(closeBtn);
  assertTimelineShown('after × closes the conversation');
  assert.ok($('#thread-panel').classList.contains('hidden'),
    '#thread-panel must have .hidden after × closes the conversation');

  await openConversation('TEST 3 reopen');

  const timelineTab = tabBtn('timeline');
  assert.ok(timelineTab, 'Missing 时间线 .rt-tab button (data-tab="timeline")');
  await click(timelineTab);
  assertTimelineShown('after switching to 时间线 tab from conversation');
  assert.ok($('#thread-panel').classList.contains('hidden'),
    '#thread-panel must have .hidden after switching to 时间线 tab');
});

// TEST 4: 验收4 - 对话打开时，#thread-panel 内不再有「← 返回时间线」按钮
await step('TEST 4 对话内无返回时间线按钮', async () => {
  await openConversation('TEST 4');

  const backButtons = $$('#thread-panel button').filter(b => {
    const text = b.textContent || '';
    const label = b.getAttribute('aria-label') || '';
    return text.includes('←') || text.includes('返回') || label.includes('返回') || b.classList.contains('thread-panel-back');
  });
  assert.equal(backButtons.length, 0,
    `#thread-panel must NOT have a "← 返回时间线" button - found ${backButtons.length}`);
});

// TEST 5: 验收5a - 对话内点击文件行→切到「文件」Tab（此处只检查 Tab 存在，夹具无文件引用）
await step('TEST 5a 文件 Tab 存在', () => {
  const filesTab = rtButtons().find(tab => {
    const text = tab.textContent || '';
    return text.includes('文件') || text.includes('files') || tab.dataset.tab === 'files';
  });
  assert.ok(filesTab, 'No .rt-tab button found for Files tab (must exist for file click switching)');
});

// TEST 5b: 验收5b - 点击改动行→切到「改动」Tab（此处只检查 Tab 存在）
await step('TEST 5b 改动 Tab 存在', () => {
  const changesTab = rtButtons().find(tab => {
    const text = tab.textContent || '';
    return text.includes('改动') || text.includes('changes') || text.includes('diff') || tab.dataset.tab === 'changes' || tab.dataset.tab === 'diff';
  });
  assert.ok(changesTab, 'No .rt-tab button found for Changes tab (must exist for diff switching)');
});

// TEST 6: 验收6 - 点击主线卡片 → 右面板打开并切到「对话」Tab 渲染线程
await step('TEST 6 点击主线卡片切到对话 Tab', async () => {
  await openConversation('TEST 6');

  const convTab = tabBtn('conversation');
  assert.ok(convTab, 'Missing 对话 .rt-tab button (data-tab="conversation")');
  assert.ok(convTab.classList.contains('is-active'),
    '「对话」Tab must carry is-active after clicking a main-thread card');
});

// 验收1（放在末尾，让 2-4 先执行）：不改写原生 querySelectorAll
// static/dashboard.html:2875-2900 的 :contains() 补丁包装了两者，应移除
await step('标准1 原生 querySelectorAll 未被改写', () => {
  assert.equal(w.Document.prototype.querySelectorAll, nativeDocQSA,
    'Document.prototype.querySelectorAll was replaced by the page script (:contains() wrapper at static/dashboard.html:2875-2900); it must stay native');
  assert.equal(w.Element.prototype.querySelectorAll, nativeElQSA,
    'Element.prototype.querySelectorAll was replaced by the page script (:contains() wrapper at static/dashboard.html:2875-2900); it must stay native');
});

if (failures.length) {
  throw new Error(`${failures.length} check(s) failed:\n- ` + failures.join('\n- '));
}

console.log('RIGHT TABS CONVERSATION SIBLING TESTS');
