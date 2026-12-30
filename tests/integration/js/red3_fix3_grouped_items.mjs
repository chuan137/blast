// 验收fix3 红灯测试：分组项排序
// 测试 storyItems 函数，构造：
// - 一个分组/容器项（无 run，有子步骤）
// - 其子步骤已有 started run
// - 一个正在运行的 planner/director
// 断言：分组项进入 story.past（主线），按子步骤首个 run 的 started_at 排序
// 现状：storyItems:521 仅对 isThreadRoot 触发 threadStart，普通分组容器落入 future → 红

import assert from 'node:assert/strict';

// 直接从源文件导入 storyItems 函数
// 这是纯函数测试（不需要 DOM），直接传递数据结构
const { storyItems } = await import(process.env.STATIC + '/app/lib/board.js');

console.log('\n--- RED3 FIX3: Grouped item sorting in storyItems ---');

// 构造任务数据：
// 1. 一个分组容器项（group: null，自身无 run）
// 2. 其子步骤（group: 'grouped1'）
// 3. 子步骤有已启动的 run（started_at < 现在）
// 4. 一个 planner 任务（director item）正在运行

const task = {
  id: 't_group_fix3',
  number: 102,
  label: 't_group_fix3',
  title: 'Task with grouped items',
  kind: 'plan',
  run: 'running',
  items: [
    // 分组容器项（自身无 run，仅作为组织单位）
    {
      key: 'group_container',
      headline: 'Group Container - Planner organizing steps',
      title: '',
      role: 'planner',
      model: null,
      after: [],
      max_attempts: 1,
      final: false,
      group: null,
      state: 'running',
      stored: 'running',
      waits_for: null,
      ask: null,
      resolved: null,
      attempts: 1,
      turns: 0,
      cost_usd: 0,
      parent: null,
      next: null,
      next_chosen: null,
      yields: 0,
      form: null,
      git: { files: [], added: 0, deleted: 0 },
      added_at: 1000  // 容器项添加时间
    },
    // 子步骤 1（属于分组）
    {
      key: 'child1',
      headline: 'Child step 1 - Explorer',
      title: '',
      role: 'explorer',
      model: null,
      after: ['group_container'],
      max_attempts: 1,
      final: false,
      group: 'group_container',  // 指向分组容器
      state: 'done',
      stored: 'done',
      waits_for: null,
      ask: null,
      resolved: null,
      attempts: 1,
      turns: 1,
      cost_usd: 1.0,
      parent: null,
      next: null,
      next_chosen: null,
      yields: 0,
      form: null,
      git: { files: [], added: 0, deleted: 0 }
    },
    // 子步骤 2（属于分组）
    {
      key: 'child2',
      headline: 'Child step 2 - Implementer',
      title: '',
      role: 'implementer',
      model: null,
      after: ['child1'],
      max_attempts: 2,
      final: false,
      group: 'group_container',
      state: 'done',
      stored: 'done',
      waits_for: null,
      ask: null,
      resolved: null,
      attempts: 1,
      turns: 1,
      cost_usd: 2.0,
      parent: null,
      next: null,
      next_chosen: null,
      yields: 0,
      form: null,
      git: { files: [], added: 0, deleted: 0 }
    }
  ],
  runs: [
    // child1 的 run（已启动，已完成）
    {
      id: 'run_child1',
      role: 'explorer',
      model: 'claude-sonnet-5-5',
      item: 'child1',
      started_at: 2000,
      finished_at: 2500,
      active: false,
      status: 'finished'
    },
    // child2 的 run（已启动，已完成）
    {
      id: 'run_child2',
      role: 'implementer',
      model: 'claude-opus-5-5',
      item: 'child2',
      started_at: 2600,  // 注意：这个 run 在前面
      finished_at: 3000,
      active: false,
      status: 'finished'
    }
  ],
  events: [],
  turns: [{
    entries: [
      {
        id: 't_fix3.1',
        seq: 1,
        timestamp: 2100,
        kind: 'msg',
        action: 'REPORT',
        author: 'agent',
        summary: { title: 'Child 1 completed', points: [] },
        item: 'child1'
      },
      {
        id: 't_fix3.2',
        seq: 2,
        timestamp: 2650,
        kind: 'msg',
        action: 'REPORT',
        author: 'agent',
        summary: { title: 'Child 2 completed', points: [] },
        item: 'child2'
      }
    ]
  }],
  director: 'planner',
  timeline_status: { state: 'running', reason: 'Steps in progress', blocks_merge: false },
  tags: [],
  constraints: [],
  refs: [],
  files: [],
  blocked: [],
  waiting_on_person: [],
  overview_section: 'running',
  inbox_completion: []
};

console.log('Running storyItems with grouped item fixture...');
const story = storyItems(task);

console.log(`Story past: ${story.past.length} items`);
console.log(`Story future: ${story.future.length} items`);
story.past.forEach((item, i) => {
  if (item.it) {
    console.log(`  [${i}] past: ${item.it.key} (role=${item.it.role}, ts=${item.ts})`);
  } else if (item.e) {
    console.log(`  [${i}] past event: ${item.e.action}`);
  }
});
story.future.forEach((item, i) => {
  if (item.it) {
    console.log(`  [${i}] future: ${item.it.key} (role=${item.it.role}, ts=${item.ts})`);
  }
});

// 关键验证：
// 现状问题（来自输入）：
// - storyItems:521 仅对 isThreadRoot 触发 threadStart
// - 普通分组容器（group: null, role='planner', 无自身run但有子步骤run）
// - 落入 future（待执行区），导致正在运行的 planner 行不在最下
//
// 修复要求：
// - 分组项应进入 story.past（主线）
// - 按其子步骤首个 run 的 started_at 排序

const groupContainer = story.byKey['group_container'];
assert.ok(groupContainer, 'group_container should exist in story');

// 检查容器项是否在 past（主线）而非 future
const isInPast = story.past.some(item => item.it && item.it.key === 'group_container');
const isInFuture = story.future.some(item => item.it && item.it.key === 'group_container');

console.log(`\nGroup container 'group_container':`);
console.log(`  isInPast: ${isInPast}`);
console.log(`  isInFuture: ${isInFuture}`);

if (isInFuture && !isInPast) {
  console.log('  ✗ ERROR: group_container is in future (should be in past)');
  console.log('  Current behavior (RED): grouping containers without own run');
  console.log('  but with child runs remain in future section');
  console.log('  Expected behavior: should enter past, sorted by first child run start time');
}

// 现状应该红：分组容器落在 future
assert.ok(isInPast,
  `group_container (a grouping item with child runs) should be in story.past (main timeline). ` +
  `Currently it is ${isInFuture ? 'in future (planning section)' : 'missing'}. ` +
  `A group with started child steps should show in the past section by its first child's start_at.`);

// 如果进入 past，验证排序：应按其第一个子步骤的 started_at 排序
if (isInPast) {
  const containerItem = story.past.find(item => item.it && item.it.key === 'group_container');

  // 子步骤应该有 firstStart（来自其 run）
  const child1Item = story.byKey['child1'];
  const child2Item = story.byKey['child2'];

  console.log(`  Container ts: ${containerItem.ts}`);
  console.log(`  Child1 ts: ${child1Item?.ts}, firstStart: ${child1Item?.firstStart}`);
  console.log(`  Child2 ts: ${child2Item?.ts}, firstStart: ${child2Item?.firstStart}`);

  // 容器的时间应该是其第一个子步骤的 started_at
  const expectedTime = Math.min(
    child1Item?.firstStart || Infinity,
    child2Item?.firstStart || Infinity
  );

  if (containerItem.ts !== expectedTime) {
    console.log(`  ✗ Sorting issue: container.ts=${containerItem.ts}, expected=${expectedTime}`);
  }
}

console.log('\n✓ RED3 FIX3: Grouped item test completed');
console.log('  (should be RED if group_container remains in future)');
