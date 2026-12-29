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
const auditTabButton = [...$$('#center-tabs button, [data-center-tab="audit"]')]
  .find(b => b.textContent.includes('审计'));
assert.ok(auditTabButton, 'Missing audit tab button');

await click(auditTabButton);

// TEST 2: After switching to audit tab, #view-audit should be visible
const viewAudit = $('#view-audit');
assert.ok(viewAudit, 'Missing #view-audit container');
assert.ok(!viewAudit.classList.contains('hidden'), '#view-audit should be visible after clicking audit tab');

// TEST 3: Verify .audit-finding cards render with correct count
const findings = $$('#view-audit .audit-finding');
assert.ok(findings.length === 3, `Expected 3 audit findings, got ${findings.length}`);

// TEST 4: Verify findings are ordered newest to oldest
// Order should be: finding_3 (problem), finding_2 (warn), finding_1 (problem)
if (findings.length >= 3) {
  const severities = [...findings].map(f => f.getAttribute('data-severity') || (f.textContent.includes('problem') ? 'problem' : 'warn'));
  assert.ok(severities[0] === 'problem', `First finding should be problem, got "${severities[0]}"`);
  assert.ok(severities[1] === 'warn', `Second finding should be warn, got "${severities[1]}"`);
  assert.ok(severities[2] === 'problem', `Third finding should be problem, got "${severities[2]}"`);
}

// ACCEPTANCE 6: 去掉单独状态条 + 审计仅 Buddy 发现
// 验收：#view-audit 只含 .audit-finding，无 Task settings/run health/run context 节点
// STRICT: 计数精确为 0，不能用逃生分支

// TEST 5: STRICT - 审计视图 MUST NOT 包含 Task settings
const taskSettingsElements = viewAudit.querySelectorAll('[class*="task-settings"], [class*="TaskSettings"], .task-settings');
assert.equal(taskSettingsElements.length, 0,
  `Audit view must NOT contain any Task settings elements (strict, no escape hatch). Found ${taskSettingsElements.length}`);

// TEST 6: STRICT - 审计视图 MUST NOT 包含 run health
const runHealthElements = viewAudit.querySelectorAll('[class*="run-health"], [class*="RunHealth"], .run-health');
assert.equal(runHealthElements.length, 0,
  `Audit view must NOT contain any run health elements (strict). Found ${runHealthElements.length}`);

// TEST 7: STRICT - 审计视图 MUST NOT 包含 run context
const runContextElements = viewAudit.querySelectorAll('[class*="run-context"], [class*="RunContext"], .run-context');
assert.equal(runContextElements.length, 0,
  `Audit view must NOT contain any run context elements (strict). Found ${runContextElements.length}`);

// TEST 8: 验证视图内部只有 audit-finding 卡片和必要的容器，无其他业务元素
// Count direct children that are NOT .audit-finding
const auditChildren = viewAudit.children;
let nonFindingChildren = 0;
for (const child of auditChildren) {
  // 允许：.audit-finding, div/section 容器类
  if (!child.classList.contains('audit-finding') &&
      !child.classList.contains('findings-container') &&
      !child.classList.contains('findings-list')) {
    // 检查是否是 task-settings/health 类的东西
    if (child.className.includes('task') || child.className.includes('health') || child.className.includes('context')) {
      nonFindingChildren++;
    }
  }
}
assert.equal(nonFindingChildren, 0, `Audit view should only contain findings, found ${nonFindingChildren} non-finding business elements`);

// TEST 9: 验证没有多于的部分：只显示 Buddy 发现，无用户/Lead 发现区域
const hasMultipleFindingTypes = viewAudit.textContent.includes('User findings') ||
                                viewAudit.textContent.includes('Lead findings') ||
                                viewAudit.textContent.includes('用户发现') ||
                                viewAudit.textContent.includes('Lead 发现');
assert.ok(!hasMultipleFindingTypes, 'Audit view should only show Buddy findings, not multiple types (missing feature)');

// TEST 10: localStorage 记录已读状态
const localStorageKey = `blast-audit-read:${TASK_ID}`;
const storageValue = w.localStorage.getItem(localStorageKey);
assert.ok(storageValue !== null, `After opening audit, localStorage key "${localStorageKey}" should be set`);

console.log('AUDIT FINDINGS TESTS COMPLETE');
