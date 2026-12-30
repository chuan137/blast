// budget_finding.mjs — Integration tests for budget_high finding UI
// Verifies: +$5/+$10 buttons render, 「交给 Lead 处理」absent,
// onBudget called correctly, banner shows 预算告警 label.

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const TASK_ID = 't_budget_test';

const budgetFinding = {
  id: `budget_high:${TASK_ID}:5`,
  turn_id: `budget_high:${TASK_ID}:5`,
  kind: 'budget_high',
  severity: 'warn',
  title: '预算已用 85.0%：$4.25 / $5.00',
  body: '已花费 $4.25，上限 $5.00，尚有 1 个步骤未完成。',
  spent_usd: 4.25,
  max_cost_usd: 5.0,
};

const state = {
  files: {},
  tasks: [{
    id: TASK_ID,
    number: 1,
    label: TASK_ID,
    title: 'Budget task',
    goal: 'finish it',
    kind: 'plan',
    run: 'running',
    tags: [],
    constraints: [],
    refs: [],
    files: [],
    events: [],
    runs: [{ started: 'r1', item: 'impl', role: 'implementer', active: false, outcome: 'ok', cost_usd: 4.25 }],
    blocked: [],
    waiting_on_person: [],
    director: 'planner',
    overview_section: 'running',
    inbox_completion: [],
    buddy_findings: [budgetFinding],
    items: [{ key: 'impl', title: 'Implement', role: 'implementer', model: null, after: [], max_attempts: 3, final: false, group: null }],
    turns: [{ entries: [{ id: `${TASK_ID}.1`, seq: 1, timestamp: 1000, kind: 'msg', action: 'CHECKPOINT', author: 'agent', summary: { title: 'Started', points: [] } }] }],
  }],
};

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;

const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');

const budgetCalls = [];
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
      constructor() { this.data = {}; }
      getItem(key) { return this.data[key] || null; }
      setItem(key, value) { this.data[key] = String(value); }
      removeItem(key) { delete this.data[key]; }
      clear() { this.data = {}; }
    })();
    w.fetch = (url, opts) => {
      if (/api\/state/.test(url)) return json(state);
      if (/api\/projects/.test(url)) return json({ projects: [{ id: 'demo', name: 'demo' }] });
      if (/api\/tasks\/buddy/.test(url)) return json({ turns: [], running: null });
      if (/api\/tasks\/config/.test(url)) {
        const body = opts && opts.body ? JSON.parse(opts.body) : {};
        budgetCalls.push(body);
        return json({ status: 'ok' });
      }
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

// Switch to audit tab
const auditTab = [...$$('#center-tabs button, [data-center-tab="audit"]')]
  .find(b => b.textContent.includes('审计'));
assert.ok(auditTab, 'Missing audit tab button');
await click(auditTab);

const viewAudit = $('#view-audit');
assert.ok(viewAudit, 'Missing #view-audit');

// TEST 1: budget_high finding renders +$5 button
const addFiveBtn = viewAudit.querySelector('[data-act="budget-add5"]');
assert.ok(addFiveBtn, 'Missing +$5 button for budget_high finding');
assert.ok(addFiveBtn.textContent.includes('+$5'), `Expected +$5, got "${addFiveBtn.textContent}"`);

// TEST 2: budget_high finding renders +$10 button
const addTenBtn = viewAudit.querySelector('[data-act="budget-add10"]');
assert.ok(addTenBtn, 'Missing +$10 button for budget_high finding');
assert.ok(addTenBtn.textContent.includes('+$10'), `Expected +$10, got "${addTenBtn.textContent}"`);

// TEST 3: 「交给 Lead 处理」button must NOT appear
const sendToLeadBtns = [...$$('#view-audit [data-act="send-to-lead"]')];
assert.equal(sendToLeadBtns.length, 0,
  `budget_high finding must NOT show 交给 Lead 处理 (strict, no escape). Found ${sendToLeadBtns.length}`);

// TEST 4: clicking +$5 calls onBudget with max_cost_usd + 5
budgetCalls.length = 0;
await click(addFiveBtn);
assert.ok(budgetCalls.length > 0, '+$5 click should trigger configTask call');
assert.equal(budgetCalls[0].max_cost_usd, budgetFinding.max_cost_usd + 5,
  `Expected max_cost_usd=${budgetFinding.max_cost_usd + 5}, got ${budgetCalls[0].max_cost_usd}`);

// TEST 5: custom input box exists, enter key triggers onBudget with the entered value
const customInput = viewAudit.querySelector('.audit-budget-input');
assert.ok(customInput, 'Missing custom budget input field');

budgetCalls.length = 0;
customInput.value = '15';
customInput.dispatchEvent(new w.Event('input', { bubbles: true }));
await settle();
customInput.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
await settle();
assert.ok(budgetCalls.length > 0, 'Enter key on custom input should trigger onBudget');
assert.equal(budgetCalls[0].max_cost_usd, 15,
  `Expected max_cost_usd=15, got ${budgetCalls[0].max_cost_usd}`);

// TEST 6: banner shows 预算告警 label (not Buddy Auditor) for budget_high
// Switch away from audit tab to trigger banner rendering
const threadTab = [...$$('#center-tabs button, [data-center-tab]')]
  .find(b => b.textContent.includes('Thread') || b.textContent.includes('thread') || b.dataset.centerTab === 'thread');
if (threadTab) {
  await click(threadTab);
}
const leadBanner = $('#lead-audit-banner');
if (leadBanner && !leadBanner.classList.contains('hidden')) {
  assert.ok(leadBanner.textContent.includes('预算告警'),
    `Banner should say 预算告警 for budget_high, got: "${leadBanner.textContent.substring(0, 100)}"`);
  assert.ok(!leadBanner.textContent.includes('Buddy Auditor'),
    `Banner must NOT say Buddy Auditor for budget_high`);
  const bannerBudgetBtn = leadBanner.querySelector('[data-act="banner-budget"]');
  assert.ok(bannerBudgetBtn, 'Banner should have a +$5 button for budget_high');
  const bannerLeadBtn = leadBanner.querySelector('[data-act="banner-lead"]');
  assert.ok(!bannerLeadBtn, 'Banner must NOT have 交给 Lead 处理 for budget_high');
}

console.log('BUDGET FINDING TESTS COMPLETE');
