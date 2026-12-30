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
        return new Promise((r) => setTimeout(r, 5)).then(() => json({ status: 'ok' }));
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

// Banner (checked first: opening the audit tab marks the finding read)
const banner = $('#lead-audit-banner');
assert.ok(banner && !banner.classList.contains('hidden'), 'Banner should show for an unread budget_high finding');
assert.ok(banner.textContent.includes('预算告警'), `Banner should say 预算告警, got "${banner.textContent}"`);
assert.ok(!banner.textContent.includes('Buddy Auditor'), 'Banner must NOT say Buddy Auditor');
assert.ok(!banner.querySelector('[data-act="banner-lead"]'), 'Banner must NOT offer 交给 Lead 处理');
const bannerBtn = banner.querySelector('[data-act="banner-budget"]');
assert.ok(bannerBtn, 'Banner should have a +$5 button');
await click(bannerBtn);
assert.equal(budgetCalls.length, 1);
assert.equal(budgetCalls[0].max_cost_usd, budgetFinding.max_cost_usd + 5);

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

// TEST 6: the card names itself a harness budget alert; 忽略 / 放行 stays
assert.ok(viewAudit.textContent.includes('预算告警 · harness'), 'Card should be labelled as a harness budget alert');
assert.ok(viewAudit.querySelector('[data-act="dismiss-finding"]'), '忽略 / 放行 must stay');

// TEST 7: a non-positive custom value sends nothing
budgetCalls.length = 0;
customInput.value = '0';
customInput.dispatchEvent(new w.Event('input', { bubbles: true }));
await settle();
assert.ok(viewAudit.querySelector('[data-act="budget-set"]').disabled, '确定 is disabled for 0');
customInput.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
await settle();
assert.equal(budgetCalls.length, 0);

// TEST 8: a second click while the request is in flight sends nothing
const addFive = viewAudit.querySelector('[data-act="budget-add5"]');
addFive.click();
await new Promise((r) => queueMicrotask(r));
await new Promise((r) => queueMicrotask(r));
addFive.click();
await settle();
assert.equal(budgetCalls.length, 1, `double click sent ${budgetCalls.length} requests`);

console.log('BUDGET FINDING TESTS COMPLETE');
