// 验收C 红灯测试：合并按钮需依赖真实的 changesCardModel，而非 task.canMerge
// 构造：worktree + CHANGES[task.id].total，让 changesCardModel 产出 canMerge=true
// 断言：#center-bar 内应有可见合并按钮（[data-act="merge"] 或含"合并"文字）
// 现状：实现判 task.canMerge（不存在的属性）→ 红

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;

// 构造真实的可合并任务：worktree + CHANGES 数据
// 关键：NOT 直接设置 task.canMerge，而是提供 CHANGES 让 changesCardModel 计算出 canMerge
const stateMergeable = {
  files: {},
  tasks: [{
    id: 't_merge_red3c',
    number: 100,
    label: 't_merge_red3c',
    title: 'Task with real changes ready to merge',
    goal: 'test merge button computation via changesCardModel',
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
    // 关键：设置 worktree，使 changesCardModel 有资格产出 canMerge
    worktree: 'blast/t_merge_red3c',
    // 注意：这里 NOT 设置 task.canMerge，实现应从 CHANGES 读取状态
    items: [{
      key: 'work',
      headline: 'Complete work',
      title: 'merged item',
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
        { id: 't_c_r.1', seq: 1, timestamp: 5000, kind: 'msg', action: 'REPORT', author: 'agent', summary: { title: 'Work completed', points: [] }, item: 'work' },
        { id: 't_c_r.2', seq: 2, timestamp: 5100, kind: 'msg', action: 'RESOLVE_TASK', author: 'agent', summary: { title: 'Task done', points: [] }, outcome: 'RESOLVED' }
      ]
    }]
  }]
};

// CHANGES 数据应由服务端提供，用于计算 changesCardModel
// 在这个测试中，模拟服务端的 CHANGES 状态：worktree 有已提交改动可合并
const changesData = {
  't_merge_red3c': {
    total: {
      files: [{ path: 'src/main.js', added: 10, deleted: 2 }],
      added: 10,
      deleted: 2,
      branch: 'blast/t_merge_red3c',
      head: 'abc123def',
      base: 'main',
      ahead: 1,
      dirty: false,
      state: 'ready',
      diff_ref: 'refs/t_merge_red3c/total.diff'
    }
  }
};

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;

const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');

const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });

const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 2)); };

console.log('\n--- RED3 TEST C: Merge button via changesCardModel (not task.canMerge) ---');
{
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo#t_merge_red3c',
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
        if (/api\/state/.test(url)) return json(stateMergeable);
        if (/api\/projects/.test(url)) return json({ projects: [{ id: 'demo', name: 'demo' }] });
        if (/api\/tasks\/buddy/.test(url)) return json({ turns: [], running: null });
        if (/api\/changes/.test(url)) return json(changesData);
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

  // 验证夹具确实构造了可合并场景
  const task = stateMergeable.tasks[0];

  // 关键：在渲染后，检查 CHANGES 全局变量是否被设置
  // 如果 CHANGES 为空或不包含该任务，changesCardModel 会返回 canMerge=false
  // 这是现状问题的再现：即使有 worktree，如果 CHANGES 未被正确传入，按钮不会出现
  const globalChanges = w.CHANGES || {};
  console.log(`  CHANGES state: ${JSON.stringify(globalChanges)}`);
  if (!globalChanges[task.id]) {
    console.log(`  ✗ CHANGES[${task.id}] is not set - changesCardModel will not compute canMerge correctly`);
  }
  assert.ok(task.worktree, 'Task must have worktree');

  // 关键验证：task 对象本身不应有 canMerge 属性
  // （实现应从 CHANGES 读取，而非依赖 task.canMerge）
  assert.equal(task.canMerge, undefined,
    'Fixture must NOT contain task.canMerge (it is not in production server responses)');

  // 在 center-bar 内查找合并按钮
  const centerBar = $('#center-bar');
  assert.ok(centerBar, '#center-bar should exist');

  const mergeButtons = $$('#center-bar button[data-act="merge"]');
  const mergeByText = $$('#center-bar button').filter(b => b.textContent.includes('合并'));

  const hasMergeButton = mergeButtons.length > 0 || mergeByText.length > 0;

  // 现状：合并按钮实现依赖 task.canMerge（undefined）→ 红
  // 修复后：实现应调用 changesCardModel(task, CHANGES[task.id]?.total) 读取 canMerge
  assert.ok(hasMergeButton,
    `#center-bar should show merge button when CHANGES indicate mergeable state. ` +
    `Found ${mergeButtons.length} [data-act="merge"] buttons, ${mergeByText.length} buttons with "合并" text. ` +
    `Task worktree=${task.worktree}, CHANGES total exists: ${!!changesData[task.id]?.total}`);

  console.log('  ✓ RED3 C: Real data merge button test passed');
}

console.log('\n✓ RED3 TEST C COMPLETE');
