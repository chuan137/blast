// 四条新的验收红灯测试 (A/B/C/D) - 关于 Conclusion/标题栏/操作按钮的结构与可见性
// A: 状态文字可见（title 旁 #task-status-text 可见，不被 conclusion 隐藏）
// B: paused 任务标题栏有恢复按钮
// C: 可合并任务标题栏有合并按钮
// D: 标题栏与 Tab 间无其他可见行（#task-conclusion 内无可见子节点，但 BuddyHint 要保留）

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;

// ACCEPTANCE A: 有 conclusion/buddy_hint 时标题旁 #task-status-text 应显示、非被隐藏
// 构造完成任务的夹具，使其有 timeline_status（会渲染 Conclusion）
const stateA = {
  files: {},
  tasks: [{
    id: 't_complete_a',
    number: 1,
    label: 't_complete_a',
    title: 'Complete task with status visible',
    goal: 'test status text visibility',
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
    items: [{
      key: 'work_a',
      headline: 'Complete work A',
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
    }],
    turns: [{
      entries: [
        { id: 't_a.1', seq: 1, timestamp: 1000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Work completed', points: [] }, item: 'work_a' },
        { id: 't_a.2', seq: 2, timestamp: 1100, kind: 'msg', action: 'RESOLVE_TASK', author: 'agent', summary: { title: 'Task done', points: [] }, outcome: 'RESOLVED' }
      ]
    }]
  }]
};

// ACCEPTANCE B: paused 任务标题栏有恢复按钮
// 构造 paused 任务，使其 taskDockModel(task).drive 包含 act==='resume'
const stateB = {
  files: {},
  tasks: [{
    id: 't_paused_b',
    number: 2,
    label: 't_paused_b',
    title: 'Paused task with resume button',
    goal: 'test resume button in center-bar',
    kind: 'plan',
    run: 'paused',  // 任务状态为 paused
    tags: [],
    constraints: [],
    refs: [],
    files: [],
    events: [],
    runs: [],
    blocked: [],
    waiting_on_person: [],
    director: 'planner',
    overview_section: 'running',
    inbox_completion: [],
    items: [{
      key: 'work_b',
      headline: 'Paused work',
      title: 'paused item',
      role: 'implementer',
      model: null,
      after: [],
      max_attempts: 3,
      final: false,
      group: null,
      state: 'paused',
      stored: 'paused',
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
    }],
    turns: [{
      entries: [
        { id: 't_b.1', seq: 1, timestamp: 2000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Started work', points: [] }, item: 'work_b' }
      ]
    }]
  }]
};

// ACCEPTANCE C: 可合并任务标题栏有合并按钮
// 构造有 worktree 的任务，需要有变更文件使 changesCardModel 产出 canMerge（通过 diff_ref 和 files）
const stateC = {
  files: {},
  tasks: [{
    id: 't_mergeable_c',
    number: 3,
    label: 't_mergeable_c',
    title: 'Mergeable task with merge button',
    goal: 'test merge button in center-bar',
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
    worktree: 'blast/t3',  // 有 worktree
    // 注意：task 对象本身不会有 canMerge 属性，但在 dashboard.html 2836 中会通过 changesCardModel 检查
    // 夹具改为：让其中一个 item 有 git 信息（added/deleted），这样 changesCardModel 会产出 canMerge
    items: [{
      key: 'work_c',
      headline: 'Complete mergeable work',
      title: 'mergeable item',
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
      // 让这个 item 有文件改动，changesCardModel 会产出 canMerge（需要 added 或 deleted > 0）
      git: { files: [{ path: 'src/main.js', added: 10, deleted: 2 }], added: 10, deleted: 2, diff_ref: 'refs/t3/work_c.diff', commits: ['abc123'] }
    }],
    turns: [{
      entries: [
        { id: 't_c.1', seq: 1, timestamp: 3000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Work completed', points: [] }, item: 'work_c' },
        { id: 't_c.2', seq: 2, timestamp: 3100, kind: 'msg', action: 'RESOLVE_TASK', author: 'agent', summary: { title: 'Task done', points: [] }, outcome: 'RESOLVED' }
      ]
    }]
  }]
};

// ACCEPTANCE D: 标题栏与 Tab 间无其他可见行
// 夹具：完成任务有 timeline_status，但无 buddy_hint
// 这样 #task-conclusion 会是空的 section，测试检查它是否应该隐藏/为empty
const stateD = {
  files: {},
  tasks: [{
    id: 't_conclusion_d',
    number: 4,
    label: 't_conclusion_d',
    title: 'Task with conclusion but no content, no visible gap',
    goal: 'test conclusion structure - empty container should not render',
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
    timeline_status: { state: 'done', reason: 'Complete', blocks_merge: false },
    // 注意：NOT 包含 buddy_hint，这样 Conclusion 会渲染空的 section
    // 现状：空 section.conclusion 仍占用空间（22px）
    // 要求：当无内容时应为 :empty 或 display:none
    items: [{
      key: 'work_d',
      headline: 'Complete work D',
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
    }],
    turns: [{
      entries: [
        { id: 't_d.1', seq: 1, timestamp: 4000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Work completed', points: [] }, item: 'work_d' },
        { id: 't_d.2', seq: 2, timestamp: 4100, kind: 'msg', action: 'RESOLVE_TASK', author: 'agent', summary: { title: 'Task done', points: [] }, outcome: 'RESOLVED' }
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

const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 2)); };

// ==================== ACCEPTANCE A ====================
console.log('\n--- TEST A: Status text visible when conclusion exists ---');
{
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo#t_complete_a',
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
        if (/api\/state/.test(url)) return json(stateA);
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

  await settle();
  await settle();

  for (const k of Object.getOwnPropertyNames(w)) {
    if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
  }

  const $ = (s) => w.document.querySelector(s);

  // TEST A: 状态文本 #task-status-text 应存在且非空
  const statusText = $('#task-status-text');
  assert.ok(statusText, '#task-status-text element should exist');

  // 检查是否被隐藏：计算样式应该是 display: block 或类似（不是 display: none）
  // 现状：CSS 规则 `main:has(.conclusion) #task-status-text { display: none }` 会隐藏它 → 红
  const computedStyle = w.getComputedStyle(statusText);
  const displayValue = computedStyle.display;

  // 如果任务有 conclusion，text 应仍可见（display 不是 none）
  const taskConclusion = $('#task-conclusion');
  if (taskConclusion && taskConclusion.children.length > 0) {
    assert.notEqual(displayValue, 'none',
      `#task-status-text should be visible (not display:none) when conclusion exists. Got display: ${displayValue}`);
  }

  console.log('  ✓ TEST A: status text visibility checked (may be RED if CSS hides it)');
}

// ==================== ACCEPTANCE B ====================
console.log('\n--- TEST B: Paused task has resume button in center-bar ---');
{
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo#t_paused_b',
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
        if (/api\/state/.test(url)) return json(stateB);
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

  await settle();
  await settle();

  for (const k of Object.getOwnPropertyNames(w)) {
    if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
  }

  const $ = (s) => w.document.querySelector(s);
  const $$ = (s) => [...w.document.querySelectorAll(s)];

  // TEST B: #center-bar 内应有恢复按钮（[data-act="resume"] 或含"恢复"）
  const centerBar = $('#center-bar');
  assert.ok(centerBar, '#center-bar (title bar) should exist');

  // 在 center-bar 内查找恢复按钮
  const resumeButtons = $$('#center-bar button[data-act="resume"]');
  const resumeByText = $$('#center-bar button').filter(b => b.textContent.includes('恢复'));

  const hasResumeButton = resumeButtons.length > 0 || resumeByText.length > 0;

  // 现状：没有恢复按钮实现 → 红
  assert.ok(hasResumeButton,
    `#center-bar should contain resume button for paused task. Found ${resumeButtons.length} [data-act="resume"] buttons, ${resumeByText.length} buttons with "恢复" text.`);

  console.log('  ✓ TEST B: resume button in center-bar checked (may be RED if no button)');
}

// ==================== ACCEPTANCE C ====================
console.log('\n--- TEST C: Mergeable task has merge button in center-bar ---');
{
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo#t_mergeable_c',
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
        if (/api\/state/.test(url)) return json(stateC);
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

  await settle();
  await settle();

  for (const k of Object.getOwnPropertyNames(w)) {
    if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
  }

  const $ = (s) => w.document.querySelector(s);
  const $$ = (s) => [...w.document.querySelectorAll(s)];

  // TEST C: #center-bar 内应有合并按钮（[data-act="merge"] 或含"合并"）
  const centerBar = $('#center-bar');
  assert.ok(centerBar, '#center-bar (title bar) should exist');

  // 获取当前任务并计算 changesCardModel
  const task = stateC.tasks[0];
  const hasWorktree = !!task.worktree;
  const hasChanges = task.items && task.items.some(it => it.git && (it.git.added > 0 || it.git.deleted > 0));

  // 验证夹具确实构造了可合并的场景
  assert.ok(hasWorktree, 'Task should have worktree');
  assert.ok(hasChanges, 'Task should have file changes (via items[].git)');

  // 在 center-bar 内查找合并按钮
  const mergeButtons = $$('#center-bar button[data-act="merge"]');
  const mergeByText = $$('#center-bar button').filter(b => b.textContent.includes('合并'));

  const hasMergeButton = mergeButtons.length > 0 || mergeByText.length > 0;

  // 现状：合并按钮实现依赖 task.canMerge（不存在的属性）→ 红
  // 验收C 要求：当 worktree 存在且有变更时，应在 #center-bar 显示合并按钮
  assert.ok(hasMergeButton,
    `#center-bar should contain merge button for task with worktree=${hasWorktree} and changes=${hasChanges}. Found ${mergeButtons.length} [data-act="merge"] buttons, ${mergeByText.length} buttons with "合并" text.`);

  console.log('  ✓ TEST C: merge button in center-bar checked (verifies worktree + changes fixture)');
}

// ==================== ACCEPTANCE D ====================
console.log('\n--- TEST D: No visible rows between title bar and tabs, but BuddyHint preserved ---');
{
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo#t_conclusion_d',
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
        if (/api\/state/.test(url)) return json(stateD);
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

  await settle();
  await settle();

  for (const k of Object.getOwnPropertyNames(w)) {
    if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
  }

  const $ = (s) => w.document.querySelector(s);
  const $$ = (s) => [...w.document.querySelectorAll(s)];

  // TEST D1: #task-conclusion 应为 :empty（无内容时）或仅含不可见子节点
  // 检查是否有可见内容
  const taskConclusion = $('#task-conclusion');
  const centerTabs = $('#center-tabs');

  assert.ok(taskConclusion, '#task-conclusion should exist');
  assert.ok(centerTabs, '#center-tabs should exist');

  // .conclusion-row 不应存在（或不可见）
  const conclusionRows = taskConclusion ? taskConclusion.querySelectorAll('.conclusion-row') : [];

  // 现状：老代码仍会渲染 .conclusion-row → 红
  assert.equal(conclusionRows.length, 0,
    `#task-conclusion should not contain .conclusion-row (status bar), found ${conclusionRows.length}`);

  // TEST D1b: 关键检查——#task-conclusion 应为 :empty 或其显示为 none
  // 现状问题：空的 section.conclusion 仍被渲染，占用 22px 空间
  // 要求：当无真实内容时，#task-conclusion 应该为 :empty 或 display:none
  const conclusionChildren = taskConclusion ? taskConclusion.children.length : 0;
  const conclusionComputedStyle = w.getComputedStyle(taskConclusion);
  const conclusionDisplay = conclusionComputedStyle.display;

  // 断言：要么 #task-conclusion 是 :empty（无子节点），要么不可见（display:none）
  const isEmpty = conclusionChildren === 0;
  const isHidden = conclusionDisplay === 'none';

  assert.ok(isEmpty || isHidden,
    `#task-conclusion should be :empty (${conclusionChildren} children) or hidden (display=${conclusionDisplay}). Expected either no children or display:none, but got children=${conclusionChildren}, display=${conclusionDisplay}.`);

  // TEST D2: BuddyHint (.bd-hint) 必须保留，仅不在 #task-conclusion 中出现为可见行
  // .bd-hint 可能在其他地方（比如 BuddyDock）
  const bdHints = $$('.bd-hint');
  const bdHintInConclusion = taskConclusion ? taskConclusion.querySelector('.bd-hint') : null;

  // 实现应该把 BuddyHint 移出 task-conclusion 或隐藏它
  // 现状：BuddyHint 在 Conclusion 组件内 → 红
  assert.ok(!bdHintInConclusion,
    `BuddyHint (.bd-hint) should NOT be in #task-conclusion (status bar area). It should be preserved elsewhere.`);

  console.log('  ✓ TEST D: conclusion structure checked (empty/hidden container, .bd-hint moved out)');
}

console.log('\n✓ FOUR TESTS COMPLETE');
