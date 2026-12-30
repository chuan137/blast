// Right panel: 「对话」 Tab returns to the conversation the reader had open ("再点对话回到刚才那条").
//
// 验收契约（每条一个 step，失败先收集，最后统一抛出）：
// 行为1  打开 A，分别切到时间线/文件/改动，每次再点「对话」：回到 A；「对话」Tab is-active；
//        #thread-panel 可见且有内容；#right-timeline 隐藏
// 行为2  先开 A 再开 B，切走后点「对话」：显示 B
// 行为3  切走后刷新（renderActiveView）：仍停在所选 Tab；停在对话时刷新：仍显示该对话
// 行为4  点「×」后再点「对话」：不恢复 A；时间线可见且有内容
// 行为5  在对话内点文件行或改动行：切到对应 Tab，刷新后仍保持；再点「对话」回到 A
// 行为6  从 A 换到有同名 item key 的任务后：不自动打开任何对话，面板不空白，点「对话」后仍不空白
//
// 每个 step 使用新的页面（新 JSDOM），因此各行为相互独立。
// 每次点击前都重新查询元素并断言存在；不使用 if 守卫。
// 刷新 = 页面的实时连接收到一条消息（connectLive → loadLiveState → renderActiveView）。

import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;

const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');

const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });
const notFound = () => Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });

const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 2)); };

// Opens a fresh page on the task named by `hash` and returns its window plus a refresh() that
// runs one real page refresh (the live connection's message reloads the state and redraws).
async function openPage(hash) {
  const sources = [];
  const dom = new JSDOM(body, {
    url: 'http://localhost/?project=demo' + hash,
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(w) {
      globalThis.window = w;
      globalThis.document = w.document;
      for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.Element.prototype.scrollTo = function () {};
      w.Element.prototype.scrollIntoView = function () {};
      w.ResizeObserver = class { observe() {} disconnect() {} };
      w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.EventSource = class { constructor() { sources.push(this); } close() {} };
      w.fetch = (url) => {
        if (/api\/state/.test(url)) return json(state);
        if (/api\/projects/.test(url)) return json({ projects: [{ id: 'demo', name: 'demo' }] });
        if (/api\/tasks\/buddy/.test(url)) return json({ turns: [], running: null });
        return notFound();
      };
    },
  });
  const w = dom.window;
  w.blastUI = blastUI;
  Object.assign(w, blastUI.lib);
  globalThis.fetch = w.fetch;
  await settle();
  await settle();
  const refresh = async () => {
    assert.ok(sources.length > 0, 'the page must open a live connection (EventSource) to refresh through');
    sources[sources.length - 1].onmessage({ data: '' });
    await settle();
    await settle();
  };
  return { w, refresh };
}

// Every lookup and click queries the DOM again: the panel re-renders between steps.
const $ = (w, sel) => w.document.querySelector(sel);
const tabBtn = (w, key) => $(w, `#right-tabs [data-tab="${key}"]`);
const click = async (w, el) => { el.click(); await settle(); };

const clickTab = async (w, key) => {
  const btn = tabBtn(w, key);
  assert.ok(btn, `missing 右侧 Tab button [data-tab="${key}"] in #right-tabs`);
  await click(w, btn);
};

const clickMainCard = async (w, headline) => {
  const card = [...w.document.querySelectorAll('#view-thread .msg')].find((m) => m.textContent.includes(headline));
  assert.ok(card, `no main-thread card for "${headline}" (#view-thread .msg)`);
  await click(w, card);
};

const requireEl = (w, sel, where) => {
  const el = $(w, sel);
  assert.ok(el, `${where}: missing ${sel}`);
  return el;
};

const assertTabActive = (w, key, where) => {
  const btn = tabBtn(w, key);
  assert.ok(btn, `${where}: missing 右侧 Tab [data-tab="${key}"]`);
  assert.ok(btn.classList.contains('is-active'), `${where}: 「${btn.textContent.trim()}」 Tab [data-tab="${key}"] must carry is-active`);
};

const assertConversation = (w, headline, where) => {
  assertTabActive(w, 'conversation', where);
  const tp = requireEl(w, '#thread-panel', where);
  assert.ok(!tp.classList.contains('hidden'), `${where}: #thread-panel must be visible (conversation open)`);
  assert.ok(tp.textContent.trim().length > 0, `${where}: #thread-panel must render conversation content, not blank`);
  const title = requireEl(w, '#thread-panel .thread-panel-title', where).textContent.trim();
  assert.ok(title.includes(headline), `${where}: conversation shows "${title}", expected "${headline}"`);
  const rt = requireEl(w, '#right-timeline', where);
  assert.ok(rt.classList.contains('hidden'), `${where}: #right-timeline must be hidden while the conversation is open`);
};

const assertTimelineVisible = (w, where) => {
  const rt = requireEl(w, '#right-timeline', where);
  assert.ok(!rt.classList.contains('hidden'), `${where}: #right-timeline must be visible (no .hidden residue)`);
  assert.ok(rt.textContent.trim().length > 0, `${where}: #right-timeline must render content, not blank`);
  const tp = requireEl(w, '#thread-panel', where);
  assert.ok(tp.classList.contains('hidden'), `${where}: #thread-panel must be hidden when the timeline is shown`);
};

const failures = [];
const step = async (name, fn) => {
  try { await fn(); } catch (e) { failures.push(`[${name}] ${e.message}`); }
};

const TASK = '#t_restore';
const A = 'Alpha item';
const B = 'Beta item';

// 行为1：打开 A，切走后再点「对话」回到 A（每个 Tab 各自一页，互不影响）
for (const tab of ['timeline', 'files', 'changes']) {
  await step(`行为1 从${tab}再点对话回到 A`, async () => {
    const { w } = await openPage(TASK);
    await clickMainCard(w, A);
    assertConversation(w, A, 'open A');
    await clickTab(w, tab);
    assertTabActive(w, tab, `after switching to ${tab}`);
    await clickTab(w, 'conversation');
    assertConversation(w, A, `after 对话 from ${tab}`);
  });
}

// 行为2：先开 A 再开 B，切走后点「对话」显示 B
await step('行为2 先开 A 再开 B，切走后对话显示 B', async () => {
  const { w } = await openPage(TASK);
  await clickMainCard(w, A);
  assertConversation(w, A, 'open A');
  await clickMainCard(w, B);
  assertConversation(w, B, 'open B');
  await clickTab(w, 'timeline');
  assertTabActive(w, 'timeline', 'after switching to timeline');
  await clickTab(w, 'conversation');
  assertConversation(w, B, 'after 对话');
});

// 行为3a：切走后刷新：仍停在所选 Tab，再点对话回到 A
await step('行为3a 切走后刷新仍停在所选 Tab', async () => {
  const { w, refresh } = await openPage(TASK);
  await clickMainCard(w, A);
  await clickTab(w, 'files');
  await refresh();
  assertTabActive(w, 'files', 'after refresh on Files');
  assert.ok(requireEl(w, '#thread-panel', 'after refresh on Files').classList.contains('hidden'),
    'after refresh on Files: #thread-panel must stay hidden');
  await clickTab(w, 'conversation');
  assertConversation(w, A, 'after 对话 following refresh');
});

// 行为3b：停在对话时刷新：仍显示该对话
await step('行为3b 停在对话时刷新仍显示该对话', async () => {
  const { w, refresh } = await openPage(TASK);
  await clickMainCard(w, A);
  assertConversation(w, A, 'open A');
  await refresh();
  assertConversation(w, A, 'after refresh on the conversation');
});

// 行为4：点「×」后再点「对话」：不恢复 A，时间线可见有内容
await step('行为4 × 后再点对话不恢复 A，时间线可见', async () => {
  const { w } = await openPage(TASK);
  await clickMainCard(w, A);
  assertConversation(w, A, 'open A');
  const closeBtn = requireEl(w, '#thread-panel .thread-panel-close', 'before ×');
  await click(w, closeBtn);
  assertTimelineVisible(w, 'after ×');
  await clickTab(w, 'conversation');
  const tp = requireEl(w, '#thread-panel', 'after 对话 following ×');
  assert.ok(tp.classList.contains('hidden') || !tp.textContent.includes(A),
    'after 对话 following ×: 对话 must not restore A');
  assertTimelineVisible(w, 'after 对话 following ×');
});

// 行为5a：对话内点文件行：切到「文件」，刷新后仍保持；再点「对话」回到 A
await step('行为5a 对话内点文件行切到文件并保持', async () => {
  const { w, refresh } = await openPage(TASK);
  await clickMainCard(w, A);
  const filesSub = requireEl(w, '#thread-panel [data-thread-tab="files"]', 'open A');
  await click(w, filesSub);
  const fileRow = $(w, '#thread-panel .thread-panel-files .files-list-row');
  assert.ok(fileRow, 'conversation of A must list a file row under 文件 (#thread-panel .thread-panel-files .files-list-row)');
  await click(w, fileRow);
  assertTabActive(w, 'files', 'after clicking a file row');
  await refresh();
  assertTabActive(w, 'files', 'after refresh following file row');
  await clickTab(w, 'conversation');
  assertConversation(w, A, 'after 对话 following file row');
});

// 行为5b：对话内点改动行：切到「改动」，刷新后仍保持；再点「对话」回到 A
await step('行为5b 对话内点改动行切到改动并保持', async () => {
  const { w, refresh } = await openPage(TASK);
  await clickMainCard(w, A);
  const diffSub = requireEl(w, '#thread-panel [data-thread-tab="diff"]', 'open A');
  await click(w, diffSub);
  const diffRow = $(w, '#thread-panel .thread-panel-diff .files-list-row');
  assert.ok(diffRow, 'conversation of A must list a changed file row under 改动 (#thread-panel .thread-panel-diff .files-list-row)');
  await click(w, diffRow);
  assertTabActive(w, 'changes', 'after clicking a changed-file row');
  await refresh();
  assertTabActive(w, 'changes', 'after refresh following changed-file row');
  await clickTab(w, 'conversation');
  assertConversation(w, A, 'after 对话 following changed-file row');
});

// 行为6：从 A 换到有同名 item key 的任务后：不自动打开任何对话，面板不空白
await step('行为6 换到同名 item key 的任务不自动打开对话', async () => {
  const { w } = await openPage(TASK);
  await clickMainCard(w, A);
  assertConversation(w, A, 'open A');
  const otherRow = [...w.document.querySelectorAll('.task-row')].find((r) => r.textContent.includes('Other task'));
  assert.ok(otherRow, 'the task list must show "Other task" (.task-row)');
  await click(w, otherRow);
  assert.ok(requireEl(w, '#thread-panel', 'after switching task').classList.contains('hidden'),
    'after switching to the task with the same item key: no conversation may open automatically (#thread-panel must be hidden)');
  assertTimelineVisible(w, 'after switching to the task with the same item key');
  await clickTab(w, 'conversation');
  assert.ok(requireEl(w, '#thread-panel', 'after 对话 in the other task').classList.contains('hidden'),
    'after 对话 in the other task: no conversation may open (#thread-panel must be hidden)');
  assertTimelineVisible(w, 'after 对话 in the other task');
});

if (failures.length) {
  throw new Error(`${failures.length} check(s) failed:\n- ` + failures.join('\n- '));
}

console.log('RIGHT TABS CONVERSATION RESTORE TESTS');
