// Audit findings: when switching to audit tab, render current task's buddy_findings,
// display unread badge on the tab, and clear badge on tab open.
// Buddy findings are sorted newest first (descending by timestamp or position).

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const TASK_ID = 't_audit_test';

// Mock state with buddy_findings: array of finding objects
// Each finding has: id, severity (warn/problem), title, timestamp
const state = {
  files: {},
  tasks: [{
    id: TASK_ID,
    number: 1,
    label: TASK_ID,
    title: 'Task with Audit Findings',
    goal: 'test audit findings',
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
    // Backend returns buddy_findings in task state
    buddy_findings: [
      {
        id: 'finding_3',
        severity: 'problem',
        title: 'Newest problem finding',
        timestamp: 3000,
        read: false
      },
      {
        id: 'finding_2',
        severity: 'warn',
        title: 'Warning in the middle',
        timestamp: 2000,
        read: false
      },
      {
        id: 'finding_1',
        severity: 'problem',
        title: 'Oldest problem finding',
        timestamp: 1000,
        read: false
      }
    ],
    items: [
      {
        key: 'item1',
        title: 'Test item',
        role: 'explorer',
        model: null,
        after: [],
        max_attempts: 3,
        final: false,
        group: null
      }
    ],
    turns: [{
      entries: [
        {
          id: `${TASK_ID}.1`,
          seq: 1,
          timestamp: 1000,
          kind: 'msg',
          action: 'CHECKPOINT',
          author: 'agent',
          summary: { title: 'Work started', points: [] }
        }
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
  url: `http://localhost/?project=demo#${TASK_ID}`,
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
    w.localStorage = new (class {
      constructor() {
        this.data = {};
      }
      getItem(key) {
        return this.data[key] || null;
      }
      setItem(key, value) {
        this.data[key] = String(value);
      }
      removeItem(key) {
        delete this.data[key];
      }
      clear() {
        this.data = {};
      }
    })();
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

// TEST 1: Audit tab badge shows unread count
// Before switching to audit tab, the badge should display the number of unread findings (3)
const auditTabButton = [...$$('#center-tabs button, [data-center-tab="audit"]')]
  .find(b => b.textContent.includes('审计'));
assert.ok(auditTabButton, 'Missing audit tab button');

const auditBadge = auditTabButton.querySelector('#center-tab-audit[data-unread]') ||
                  auditTabButton.querySelector('[data-unread]') ||
                  auditTabButton.querySelector('span[class*="badge"]') ||
                  auditTabButton.querySelector('span:last-child');

if (auditBadge && auditBadge.getAttribute && auditBadge.getAttribute('data-unread')) {
  const unreadCount = parseInt(auditBadge.getAttribute('data-unread'), 10);
  assert.equal(unreadCount, 3, `Initial unread badge should show 3, got ${unreadCount}`);
} else {
  // Fallback: check text content if badge element exists and contains unread count
  if (auditBadge && auditBadge.textContent) {
    const match = auditBadge.textContent.match(/\d+/);
    if (match) {
      const unreadCount = parseInt(match[0], 10);
      assert.equal(unreadCount, 3, `Initial unread badge should show 3, got ${unreadCount}`);
    }
  }
}

// TEST 2: Switch to audit tab
const viewAudit = $('#view-audit');
await click(auditTabButton);

// TEST 3: After switching to audit tab, #view-audit should be visible (not hidden)
assert.ok(viewAudit, 'Missing #view-audit container');
const isAuditVisible = !viewAudit.classList.contains('hidden');
assert.ok(isAuditVisible, 'After clicking audit tab, #view-audit should be visible (not hidden)');

// TEST 4: Verify .audit-finding cards render with correct count and severity
// Should show 3 findings: problem, warn, problem
const findings = $$('#view-audit .audit-finding[data-severity]');
assert.equal(findings.length, 3, `Expected 3 audit findings, got ${findings.length}`);

// TEST 5: Verify findings are ordered newest to oldest (index 0 = newest)
// Order should be: finding_3 (problem), finding_2 (warn), finding_1 (problem)
if (findings.length >= 3) {
  // Check severity values match expected order (newest first: problem, warn, problem)
  const severities = [...findings].map(f => f.getAttribute('data-severity'));
  assert.ok(severities[0] === 'problem', `First (newest) finding should have severity "problem", got "${severities[0]}"`);
  assert.ok(severities[1] === 'warn', `Second finding should have severity "warn", got "${severities[1]}"`);
  assert.ok(severities[2] === 'problem', `Third (oldest) finding should have severity "problem", got "${severities[2]}"`);

  // Check that each finding has a title
  findings.forEach((finding, idx) => {
    const title = finding.querySelector('[class*="title"]') || finding.querySelector('div:nth-child(2)');
    const hasText = finding.textContent.length > 0;
    assert.ok(hasText || title, `Finding ${idx} should have text content or title element`);
  });
}

// TEST 6: After opening audit tab, the unread badge should clear (data-unread=0 or not present)
const auditBadgeAfter = auditTabButton.querySelector('#center-tab-audit[data-unread]') ||
                       auditTabButton.querySelector('[data-unread]') ||
                       auditTabButton.querySelector('span:last-child');

if (auditBadgeAfter && auditBadgeAfter.getAttribute && auditBadgeAfter.getAttribute('data-unread') !== null) {
  const unreadCountAfter = parseInt(auditBadgeAfter.getAttribute('data-unread'), 10);
  assert.equal(unreadCountAfter, 0, `After opening audit tab, unread badge should clear to 0, got ${unreadCountAfter}`);
} else if (auditBadgeAfter && auditBadgeAfter.textContent) {
  // If badge element exists but has no data-unread attribute, check if its display was removed or is 0
  const textContent = auditBadgeAfter.textContent.trim();
  assert.ok(textContent === '' || textContent === '0' || parseInt(textContent, 10) === 0,
    `After opening audit tab, badge should be empty or 0, got "${textContent}"`);
}

// TEST 7: Verify localStorage key is written with read status
// localStorage key should be `blast-audit-read:<taskId>`
const localStorageKey = `blast-audit-read:${TASK_ID}`;
const storageValue = w.localStorage.getItem(localStorageKey);
assert.ok(storageValue !== null, `After opening audit tab, localStorage key "${localStorageKey}" should be set`);

// Storage value should indicate that findings have been read (e.g., timestamp or JSON array)
// We just verify it's not empty
assert.ok(typeof storageValue === 'string' && storageValue.length > 0,
  `localStorage value should be a non-empty string, got "${storageValue}"`);

// TEST 8: Verify audit view does NOT contain "Task settings" or task settings elements
const auditView = $('#view-audit');
const hasTaskSettings = auditView && (auditView.textContent.includes('Task settings') ||
                       auditView.textContent.includes('任务设置') ||
                       (auditView.querySelector && auditView.querySelector('[class*="task-settings"], [class*="settings"]')));
// This test fails if the feature is not implemented (Task settings still shows in audit view)
if (auditView && auditView.children.length > 0) {
  assert.ok(!hasTaskSettings, 'Audit view should NOT contain Task settings section (missing feature)');
}

// TEST 9: Verify audit view does NOT contain run health or run-level context
const hasRunHealth = auditView && (auditView.textContent.includes('Run health') ||
                    auditView.textContent.includes('run health') ||
                    (auditView.querySelector && auditView.querySelector('[class*="run-health"], [class*="run-context"]')));
if (auditView && auditView.children.length > 0) {
  assert.ok(!hasRunHealth, 'Audit view should NOT contain run health or run context section (missing feature)');
}

// TEST 10: Audit tab unread badge should be visible before opening
const auditTabBtnBefore = [...$$('#center-tabs button, [data-center-tab="audit"]')]
  .find(b => b.textContent.includes('审计'));
if (auditTabBtnBefore) {
  const badge = auditTabBtnBefore.querySelector('.center-tab-unread, [class*="badge"]');
  assert.ok(badge || auditTabBtnBefore.textContent.match(/\d+/),
    'Audit tab should show unread badge before opening');
}

console.log('AUDIT FINDINGS TESTS COMPLETE');
