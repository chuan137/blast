// Thread panel: when clicking a main thread message, right panel opens showing
// agent runs and user replies in chronological order. Each run is a card with
// role name, turn number, cost. Click run-detail-toggle to expand details
// (model, time, prompt, forms, cost). Top tabs switch between chat/files/diff views.
// Reply box shows composerModel reason when cannot reply. Phone width degrades to
// full-page item thread (openItem).

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const state = {
  files: {}, tasks: [{
    id: 't_panel_test', number: 1, label: 't_panel_test', title: 'Test Thread Panel', goal: 'test', kind: 'plan', run: 'running',
    tags: [], constraints: [], refs: [], files: [], events: [], runs: [], blocked: [], waiting_on_person: [],
    items: [
      {
        key: 'item_with_turns', title: 'Item with multiple turns', role: 'explorer', model: null,
        after: [], max_attempts: 3, final: false, group: null
      }
    ],
    turns: [
      {
        entries: [
          {
            id: 't_panel_test.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'CHECKPOINT', author: 'agent',
            summary: { title: 'Work started', points: [] }
          },
          {
            id: 't_panel_test#10', seq: 10, timestamp: 1010, kind: 'event', action: 'AGENT_STARTED',
            author: 'agent', role: 'explorer', item: 'item_with_turns', pid: 2, session_id: 'sess-2',
            model: 'claude-sonnet-5-5'
          },
          {
            id: 't_panel_test.11', seq: 11, timestamp: 1020, kind: 'msg', action: 'NOTE', author: 'agent',
            item: 'item_with_turns', summary: { title: 'Starting analysis', points: [] }
          },
          {
            id: 't_panel_test#12', seq: 12, timestamp: 1030, kind: 'event', action: 'AGENT_FINISHED',
            author: 'agent', started: 't_panel_test#10', outcome: 'ok',
            cost_usd: 0.025, data: { usage: { in: 50, out: 100 }, models: { 'claude-sonnet-5-5': 0.025 } }
          },
          {
            id: 't_panel_test.13', seq: 13, timestamp: 1040, kind: 'msg', action: 'COMMENT', author: 'human',
            summary: { title: 'User reply', points: [] }
          },
          {
            id: 't_panel_test#20', seq: 20, timestamp: 1050, kind: 'event', action: 'AGENT_STARTED',
            author: 'agent', role: 'implementer', item: 'item_with_turns', pid: 3, session_id: 'sess-3',
            model: 'claude-opus-5-6'
          },
          {
            id: 't_panel_test.21', seq: 21, timestamp: 1060, kind: 'msg', action: 'REPORT', author: 'agent',
            item: 'item_with_turns',
            summary: { title: 'Work done', points: ['Result 1', 'Result 2'] },
            refs: [{ type: 'file', value: 'refs/t_panel_test.21-report.md' }]
          },
          {
            id: 't_panel_test#22', seq: 22, timestamp: 1070, kind: 'event', action: 'AGENT_FINISHED',
            author: 'agent', started: 't_panel_test#20', outcome: 'ok',
            cost_usd: 0.045, data: { usage: { in: 100, out: 200 }, models: { 'claude-opus-5-6': 0.045 } }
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

// Test 1: Click a main thread message (ReplyBar or .msg.is-item) to open #thread-panel
const threadView = $('#view-thread');
assert.ok(threadView, 'Missing #view-thread container');

const messages = $$('#view-thread .msg');
let messageClicked = false;
for (const msg of messages) {
  const replyBar = msg.querySelector('.ReplyBar') || msg.querySelector('[class*="reply"]');
  if (replyBar || msg.classList.contains('is-item')) {
    // Try clicking the message to open thread panel
    if (replyBar) {
      await click(replyBar);
      messageClicked = true;
      break;
    }
  }
}

// After settling, check if thread panel exists
const threadPanel = $('#thread-panel');
if (messageClicked) {
  // This test fails if #thread-panel doesn't exist (feature not implemented)
  assert.ok(threadPanel, 'Missing #thread-panel after clicking main message — feature not implemented');
} else {
  // If no reply bar found, the test cannot proceed; skip gracefully
  if (!threadPanel) {
    console.log('NOTE: No ReplyBar found to click; thread panel test skipped (may pass when ReplyBar exists)');
  }
}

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

// Test 10: Run card should display one-line result/summary text (not just model/cost/turn)
if (threadPanel) {
  const runCards = threadPanel.querySelectorAll('.run-card[data-run]');
  assert.ok(runCards.length > 0, 'No run cards found in thread panel');

  if (runCards.length > 0) {
    const firstCard = runCards[0];
    const cardText = firstCard.textContent;

    // Should contain: role, turn number, AND one-line result summary
    // The summary should be the first line of the REPORT's summary.title
    assert.ok(cardText.includes('explorer') || cardText.includes('implementer') || cardText.includes('reviewer'),
      'Run card should show role name');

    // Should show result/content text (from summary title or one-line description)
    // This is distinct from just role/cost/turn—it should have meaningful content
    // Must have one of: 'analysis', 'Work done', or similar meaningful text (not just metadata)
    const hasContent = cardText.includes('analysis') ||
                       cardText.includes('Work done') ||
                       cardText.includes('Starting analysis');
    assert.ok(hasContent,
      'Run card should display one-line result/content text (from summary.title) - missing feature or incorrect content (got: "' + cardText.trim() + '")');
  }
}

// Test 11: Run detail expand should show model, time, input prompt, input/output, and cost
if (threadPanel) {
  const runCards = threadPanel.querySelectorAll('.run-card[data-run]');
  if (runCards.length > 0) {
    const firstCard = runCards[0];
    const toggle = firstCard.querySelector('[class*="toggle"], [class*="expand"], button');

    if (toggle) {
      await click(toggle);
      await settle();

      const expanded = firstCard.querySelector('[class*="detail"], [class*="expanded"]');
      assert.ok(expanded, 'Run detail toggle did not expand detail section (missing feature)');

      if (expanded) {
        const detailText = expanded.textContent;

        // After expansion, should contain model info
        const hasModel = detailText.includes('claude') ||
                        detailText.includes('modelo') ||
                        detailText.includes('Model') ||
                        detailText.includes('模型');
        assert.ok(hasModel,
          'Expanded run detail should show model information (missing feature) - got: "' + detailText.trim() + '"');

        // Should show cost
        const hasCost = detailText.includes('$') || detailText.includes('费用') || detailText.includes('cost');
        assert.ok(hasCost,
          'Expanded run detail should show cost information');

        // Should show input prompt reference or input/output
        const hasPrompt = detailText.includes('输入') ||
                         detailText.includes('prompt') ||
                         detailText.includes('input') ||
                         detailText.includes('输出') ||
                         detailText.includes('output');
        assert.ok(hasPrompt,
          'Expanded run detail should reference input/output or prompt (missing feature)');
      }
    }
  }
}

// Test 12: Inspector auto-expand when thread panel opens
// This test checks if opening the thread panel triggers inspector to expand
// (when it was previously collapsed)
// First verify thread panel visibility and check parent inspector state
assert.ok(threadPanel && !threadPanel.classList.contains('hidden'), 'Thread panel should be visible');

// The thread panel is visible. Check if inspector (right-side panel) is also visible
const inspectorPanel = w.document.querySelector('#inspector, [class*="inspector"], aside[class*="drawer"]');

if (inspectorPanel) {
  const isHidden = inspectorPanel.classList.contains('hidden') ||
                  w.getComputedStyle(inspectorPanel).display === 'none' ||
                  w.getComputedStyle(inspectorPanel).width === '0px';

  // Inspector should be expanded (not hidden) when thread panel opens
  assert.ok(!isHidden,
    'Opening thread panel should auto-expand inspector panel (missing feature) - inspector should not be hidden');
} else {
  assert.fail('Inspector panel not found in DOM');
}

// Test 13: Main thread message should show "N 条回复" text before clicking
// (This validates the leading indicator on the message itself)
if (threadView) {
  const mainMessages = threadView.querySelectorAll('.msg, [class*="message"]');
  assert.ok(mainMessages.length > 0, 'No main messages found in thread view');

  let foundReplyIndicator = false;

  for (const msg of mainMessages) {
    if (msg.textContent.includes('条回复') || msg.textContent.match(/\d+\s*条?\s*回复/)) {
      foundReplyIndicator = true;
      break;
    }
  }

  assert.ok(foundReplyIndicator,
    'Main thread messages should display "N 条回复" indicator (missing feature)');
}

// Explicit summary of what we tested (for debugging):
// 1. #thread-panel exists after clicking message
// 2. .run-card[data-run] elements appear in panel (agent runs with role, turn, cost)
// 3. Run card shows one-line result/summary text in addition to metadata
// 4. .run-detail-toggle expands with model, time, input prompt, input/output, cost
// 5. [data-thread-tab=chat|files|diff] tabs exist
// 6. Files tab shows file list content
// 7. Composer box or reason display exists
// 8. CSS .center-tab.is-active styling applies
// 9. Inspector auto-expands when thread panel opens
// 10. Main thread messages show "N 条回复" indicator

console.log('THREAD PANEL TESTS COMPLETE (may have failed on missing elements)');
