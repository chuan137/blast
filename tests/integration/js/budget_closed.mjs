// budget_closed.mjs — a task closed BUDGET_LIMITED: raise its cap from the title bar (#task-bar-actions).
// Verifies: +$5 posts max_cost_usd alone (no state); a custom cap posts alone; a cap <= 0 sends nothing;
// a second click while a request is in flight sends nothing; a typed cap survives a state refresh;
// RESOLVED and running tasks show no raise controls; Resume stays on a closed task.

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const TASK_ID = 't_budget_closed';

const closedTask = () => ({
  id: TASK_ID,
  number: 1,
  label: TASK_ID,
  title: 'Budget task',
  goal: 'finish it',
  kind: 'plan',
  run: 'closed',
  outcome: 'BUDGET_LIMITED',
  overview_section: 'closed',
  max_cost_usd: 5.0,
  tags: [],
  constraints: [],
  refs: [],
  files: [],
  events: [],
  runs: [{ started: 'r1', item: 'impl', role: 'implementer', active: false, outcome: 'ok', cost_usd: 6.0 }],
  blocked: [],
  waiting_on_person: [],
  director: 'planner',
  inbox_completion: [],
  buddy_findings: [],
  items: [{ key: 'impl', title: 'Implement', role: 'implementer', model: null, after: [], max_attempts: 3, final: false, group: null }],
  turns: [{ entries: [{ id: `${TASK_ID}.1`, seq: 1, timestamp: 1000, kind: 'msg', action: 'CHECKPOINT', author: 'agent', summary: { title: 'Started', points: [] } }] }],
});

const state = { files: {}, tasks: [closedTask()] };

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;

const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');

const budgetCalls = [];
const held = [];          // config responses held back while holdConfig is set
let holdConfig = false;
const sources = [];       // every EventSource the page opens; refresh() calls the latest one's onmessage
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
    w.EventSource = class {
      constructor(url) { this.url = url; sources.push(this); }
      close() {}
    };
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
        const sent = opts && opts.body ? JSON.parse(opts.body) : {};
        budgetCalls.push(sent);
        const reply = json({ status: 'ok' });
        if (holdConfig) return new Promise((r) => held.push(() => reply.then(r)));
        return reply;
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

const ctl = (act) => w.document.querySelector(`#task-bar-actions [data-act="${act}"]`);
const click = async (el) => { el.click(); await settle(); };
const setInput = (value) => {
  const input = ctl('raise-budget-input');
  input.value = value;
  input.dispatchEvent(new w.Event('input', { bubbles: true }));
};
const pressEnter = () => ctl('raise-budget-input').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
const refresh = async () => {
  assert.ok(sources.length > 0, 'the page should open a live connection');
  sources[sources.length - 1].onmessage({});
  await settle();
};
const noRaiseControls = (label) => {
  for (const act of ['raise-budget-5', 'raise-budget-input', 'raise-budget-set']) {
    assert.equal(ctl(act), null, `${label}: ${act} must not show`);
  }
};

// 1. A closed BUDGET_LIMITED task: the raise controls and Resume are on the title bar
await settle();
assert.ok(ctl('resume'), 'a closed BUDGET_LIMITED task keeps its Resume button');
assert.ok(ctl('raise-budget-5'), 'Missing +$5 on the title bar of a BUDGET_LIMITED task');
assert.ok(ctl('raise-budget-input'), 'Missing custom cap input on the title bar');
assert.ok(ctl('raise-budget-set'), 'Missing custom cap button on the title bar');

// 2. +$5 posts the current cap plus 5, and nothing else
await click(ctl('raise-budget-5'));
assert.equal(budgetCalls.length, 1, `+$5 should send one request, sent ${budgetCalls.length}`);
assert.equal(budgetCalls[0].max_cost_usd, 10, `Expected max_cost_usd=10, got ${budgetCalls[0].max_cost_usd}`);
assert.ok(!('state' in budgetCalls[0]), `+$5 must not send state: ${JSON.stringify(budgetCalls[0])}`);

// 3. A custom cap posts that value, and nothing else
budgetCalls.length = 0;
setInput('12');
await click(ctl('raise-budget-set'));
assert.equal(budgetCalls.length, 1, `custom cap should send one request, sent ${budgetCalls.length}`);
assert.equal(budgetCalls[0].max_cost_usd, 12, `Expected max_cost_usd=12, got ${budgetCalls[0].max_cost_usd}`);
assert.ok(!('state' in budgetCalls[0]), `custom cap must not send state: ${JSON.stringify(budgetCalls[0])}`);

// 4. A cap of 0 or less sends nothing, by the button or by Enter
for (const value of ['0', '-3']) {
  budgetCalls.length = 0;
  setInput(value);
  await click(ctl('raise-budget-set'));
  pressEnter();
  await settle();
  assert.equal(budgetCalls.length, 0, `cap "${value}" must send nothing, sent ${JSON.stringify(budgetCalls)}`);
}

// 5. A second click while the first request is in flight sends nothing
budgetCalls.length = 0;
holdConfig = true;
ctl('raise-budget-5').click();
ctl('raise-budget-5').click();
await settle();
assert.equal(budgetCalls.length, 1, `a click while in flight sent ${budgetCalls.length} requests`);
holdConfig = false;
held.splice(0).forEach((release) => release());
await settle();

// 6. A typed cap that was not submitted survives a refresh of the task state
setInput('12');
state.tasks[0].goal = 'finish it (refreshed)';
await refresh();
assert.ok(ctl('raise-budget-input'), 'the raise controls should still show after a refresh');
assert.equal(ctl('raise-budget-input').value, '12', 'a typed cap must survive a state refresh');

// 7. A RESOLVED task shows no raise controls
state.tasks[0].outcome = 'RESOLVED';
state.tasks[0].goal = 'finish it (resolved)';
await refresh();
noRaiseControls('RESOLVED task');

// 8. A running task shows no raise controls
Object.assign(state.tasks[0], { run: 'running', outcome: null, overview_section: 'running' });
state.tasks[0].goal = 'finish it (running)';
await refresh();
noRaiseControls('running task');

console.log('BUDGET CLOSED TESTS COMPLETE');
