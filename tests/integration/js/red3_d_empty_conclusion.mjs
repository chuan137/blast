// 验收D 红灯测试：空状态条应不可见
// 构造：完成任务有 timeline_status，但无 buddy_hint
// 断言：#task-conclusion 为 :empty（无可见子节点）
// 现状：空的 section.conclusion 仍渲染，占用 22px 空间 → 红

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;

// 构造完成任务：有 timeline_status（会导致渲染 Conclusion），但无 buddy_hint
// 这样 Conclusion 应该是空的，测试检查其可见性
const stateEmptyConclusion = {
  files: {},
  tasks: [{
    id: 't_empty_conc_d',
    number: 101,
    label: 't_empty_conc_d',
    title: 'Task with empty conclusion - no visible gap',
    goal: 'test conclusion visibility when empty',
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
    // 有 timeline_status 会导致 renderConclusion 被调用
    // 但无 buddy_hint，所以 Conclusion 应渲染 null 或空
    timeline_status: { state: 'done', reason: 'All items complete', blocks_merge: false },
    items: [{
      key: 'work_d',
      headline: 'Complete work',
      title: 'done item',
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
        { id: 't_d_r.1', seq: 1, timestamp: 6000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Work completed', points: [] }, item: 'work_d' },
        { id: 't_d_r.2', seq: 2, timestamp: 6100, kind: 'msg', action: 'RESOLVE_TASK', author: 'agent', summary: { title: 'Task done', points: [] }, outcome: 'RESOLVED' }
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

console.log('\n--- RED3 TEST D: Empty conclusion - no visible section when no content ---');
{
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo#t_empty_conc_d',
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
        if (/api\/state/.test(url)) return json(stateEmptyConclusion);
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

  // 获取 #task-conclusion 和相邻容器
  const taskConclusion = $('#task-conclusion');
  const centerBar = $('#center-bar');
  const centerTabs = $('#center-tabs');

  assert.ok(taskConclusion, '#task-conclusion should exist');
  assert.ok(centerBar, '#center-bar should exist');
  assert.ok(centerTabs, '#center-tabs should exist');

  // 获取计算样式
  const conclusionStyle = w.getComputedStyle(taskConclusion);
  const conclusionDisplay = conclusionStyle.display;
  const conclusionHeight = conclusionStyle.height;

  // 检查 #task-conclusion 是否为 :empty（无子节点）
  const hasChildren = taskConclusion.children.length > 0;

  // 现状问题（来自 findings）：
  // - Conclusion 返回空的 section.conclusion
  // - 该 section 命中 #task-conclusion:not(:empty) 的 CSS 规则
  // - dashboard.html:1348 有边框/背景，1349 有 padding:11px 24px
  // - 导致 #center-bar 与 #center-tabs 间渲出约 22px 可见空条

  // 修复后：
  // - renderConclusion 应返回 null（无内容时）
  // - 或彻底移除空 section.conclusion
  // - 结果：#task-conclusion 为 :empty 或不可见

  const isEmpty = !hasChildren;
  const isHidden = conclusionDisplay === 'none';

  // 关键断言：当无内容时，#task-conclusion 应为 :empty 或隐藏
  // （不应占用可见空间）
  if (isEmpty) {
    console.log('  ✓ #task-conclusion is empty (no children)');
  } else if (isHidden) {
    console.log('  ✓ #task-conclusion is hidden (display:none)');
  } else {
    // 计算实际占用的高度（如果不是 none 和 0）
    const heightValue = parseFloat(conclusionHeight);
    console.log(`  #task-conclusion has ${taskConclusion.children.length} children, display=${conclusionDisplay}, height=${conclusionHeight}`);
  }

  // 断言不能同时为空且有高度（除非 display:none）
  // 现状：空 section 仍占用 ~22px 空间 → 红
  assert.ok(isEmpty || isHidden,
    `#task-conclusion should be empty (${taskConclusion.children.length} children) or hidden (display=${conclusionDisplay}). ` +
    `When no conclusion content (no buddy_hint, no other rows), it should not render visible space.`);

  // 额外验证：检查是否存在 .conclusion 子元素
  const conclusionSection = taskConclusion.querySelector('section.conclusion');
  if (conclusionSection) {
    // 如果有 section.conclusion，它应该不可见或为空
    const sectionStyle = w.getComputedStyle(conclusionSection);
    const sectionHeight = sectionStyle.height;
    const sectionDisplay = sectionStyle.display;

    console.log(`  section.conclusion found: display=${sectionDisplay}, height=${sectionHeight}`);

    // section 不应占用高度
    const sectionHeightValue = parseFloat(sectionHeight);
    assert.ok(sectionDisplay === 'none' || sectionHeightValue === 0 || !conclusionSection.children.length,
      `Empty section.conclusion should not render visible space (display=${sectionDisplay}, height=${sectionHeight})`);
  }

  console.log('  ✓ RED3 D: Empty conclusion visibility test passed');
}

console.log('\n✓ RED3 TEST D COMPLETE');
