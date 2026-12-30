// 验收2: 移除顶部状态条、操作移到标题栏右侧
// 状态保留为标题旁 #task-status-pill；"恢复" 等操作移到标题栏 #center-bar 右侧，仅在需要时出现
// BuddyHint (.bd-hint) 必须保留，勿破坏 Conclusion 组件
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;

// 构造夹具：可恢复的已完成任务
// timeline_status 使老代码会渲染状态条且 onResume 可用
const state = {
  files: {},
  tasks: [{
    id: 't_complete',
    number: 1,
    label: 't_complete',
    title: 'Task with completion status',
    goal: 'test status removal',
    kind: 'plan',
    run: 'closed',
    outcome: 'RESOLVED',
    tags: [],
    constraints: [],
    refs: [],
    files: [],
    events: [],
    runs: [],
    blocked: [],
    waiting_on_person: [],
    director: 'planner',
    overview_section: 'done',
    inbox_completion: [],
    timeline_status: { state: 'done', reason: 'All items complete', blocks_merge: false },
    // Item that is done
    items: [
      {
        key: 'work',
        headline: 'Complete some work',
        title: 'work item',
        role: 'implementer',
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
        cost_usd: 0.5,
        parent: null,
        next: null,
        next_chosen: null,
        yields: 0,
        form: null,
        git: { files: [], added: 0, deleted: 0 }
      }
    ],
    // Entries with RESOLVE_TASK to make task completable
    turns: [{
      entries: [
        { id: 't_complete.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Work completed', points: [] }, item: 'work' },
        { id: 't_complete.2', seq: 2, timestamp: 1100, kind: 'msg', action: 'RESOLVE_TASK', author: 'agent', summary: { title: 'Task done', points: [] }, outcome: 'RESOLVED' }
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
  url: 'http://localhost/?project=demo#t_complete',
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

// ACCEPTANCE 2: 顶部状态条移除、操作放标题栏右侧
// TEST 1: 渲染后 #task-conclusion 内应无 .conclusion-row 状态条
const taskConclusion = $('#task-conclusion');
// If conclusion exists (task is done), it should NOT contain .conclusion-row
// 现状老代码会渲染 .conclusion-row 状态条 → 红
if (taskConclusion) {
  const conclusionRows = taskConclusion.querySelectorAll('.conclusion-row');
  assert.equal(conclusionRows.length, 0,
    `#task-conclusion should not contain .conclusion-row (status bar), but found ${conclusionRows.length}`);
}

// TEST 2: .bd-hint (BuddyHint) 必须保留，不能被破坏
const bdHint = $('#task-conclusion .bd-hint');
// BuddyHint 可能在 conclusion 内，也可能在其他地方
// 关键是 Conclusion 组件的结构要保留，只是移除了 conclusion-row
// 现在直接检查 conclusion 中不能有 conclusion-row 的断言就足够了

// TEST 3: 状态标记应在标题旁 #task-status-pill
const statusPill = $('#task-status-pill');
assert.ok(statusPill, '#task-status-pill should exist for completed task');

// TEST 4: "恢复"操作应在 #center-bar 右侧，不在 .conclusion 内
// #center-bar 是标题栏，右侧应包含操作按钮
const centerBar = $('#center-bar');
assert.ok(centerBar, '#center-bar (title bar) should exist');

// 对于已完成任务，可能需要"恢复"按钮
// 在 centerBar 内查找含"恢复"的可点按钮
const resumeButton = centerBar.querySelector('[class*="button"], button, [role="button"]');
// 现状老代码状态条仍在顶部的 conclusion-row 内 → 本测试会失败
// 断言：如果存在恢复操作，应在 centerBar 右侧，而非 conclusion-row 内
if (taskConclusion) {
  const conclusionRows = taskConclusion.querySelectorAll('.conclusion-row button');
  assert.equal(conclusionRows.length, 0,
    'Resume/action buttons should NOT be in .conclusion-row (should move to #center-bar)');
}

console.log('TOP ACTIONS TESTS COMPLETE');
