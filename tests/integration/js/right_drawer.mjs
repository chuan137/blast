// Clicking a work item (StoryBlock) on THREAD view opens the right panel's 「对话」 tab, a sibling of
// Timeline/Files/Changes; the drill-down drawer stays hidden. Close button returns to the timeline.
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const S = process.env.STATIC;
const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;
const json = body => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); };

// Use the board state which has items
async function open(hash) {
  const dom = new JSDOM(body, { url: 'http://localhost/?project=demo' + hash, runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      globalThis.window = w; globalThis.document = w.document;
      for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
      w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.EventSource = class { close() {} };
      w.fetch = url => /api\/projects/.test(url) ? json({ projects: [{ id: 'demo', name: 'demo' }] })
        : /api\/state/.test(url) ? json(state)
        : Promise.reject(new Error('unexpected fetch ' + url));
    } });
  const w = dom.window;
  w.blastUI = blastUI; Object.assign(w, blastUI.lib);
  await settle(); await settle();
  return w;
}

const wait = async () => { await new Promise(r => setTimeout(r, 30)); await settle(); };
const click = async (w, el) => { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true })); await wait(); };

// Find a task with items to click on
const task = state.tasks.find(t => t.items && t.items.length > 0);
assert.ok(task, 'State must have a task with items');

// Find an item that is not blocked/dropped to click on
const clickableItem = task.items.find(i => i.state !== 'blocked' && i.state !== 'dropped' && i.role !== 'planner');
assert.ok(clickableItem, 'Must have a clickable work item in the task');

// 1. Test: Right-drawer container exists in HTML
const w = await open(`#${task.id}`);
const drawer = w.document.getElementById('right-drawer');
assert.ok(drawer !== null, 'Right-drawer container must exist in dashboard HTML');

// 2. Test: Right-drawer is initially hidden
assert.ok(drawer.classList.contains('hidden') || drawer.style.display === 'none' || !drawer.offsetParent,
  'Right-drawer must be hidden initially');

// 3. Test: Clicking a StoryBlock (work item) on THREAD view opens the Conversation tab
// First, navigate to the task thread (not an item thread)
const w2 = await open(`#${task.id}`);
await click(w2, w2.document.querySelector('a[href*="' + task.id + '"]') || w2.document.querySelector('.task-name'));
await wait();

const $ = s => w2.document.querySelector(s);
const hidden = s => $(s).classList.contains('hidden');

// Find a clickable story block for a work item
const storyBlock = $('.story .msg.is-item');
assert.ok(storyBlock, 'Task thread must render a work item card');
await click(w2, storyBlock);

assert.ok($('#right-tabs [data-tab="conversation"]').classList.contains('is-active'),
  '「对话」 tab should be active after clicking work item');
assert.ok(!hidden('#thread-panel'), '#thread-panel should be visible after clicking work item');
assert.ok(hidden('#right-drawer'), '#right-drawer should stay hidden behind the Conversation tab');
assert.ok(hidden('#right-timeline'), '#right-timeline should be hidden on the Conversation tab');
assert.ok(hidden('#right-changes'), '#right-changes should be hidden on the Conversation tab');

// 4. Test: Close button (×) returns to the timeline
const closeButton = $('#thread-panel .thread-panel-close');
assert.ok(closeButton, 'Conversation tab must have a close button');
await click(w2, closeButton);

assert.ok(hidden('#thread-panel'), '#thread-panel should be hidden after close');
assert.ok(hidden('#right-drawer'), '#right-drawer should stay hidden after close');
assert.ok(!hidden('#right-timeline'), '#right-timeline should be visible after close');

// 5. Test: opening the sub-thread from the Conversation tab leaves no ?tab=thread in the URL
// only a card that needs a person opens its sub-thread on double click
const card = $('.story .msg.st-you .msg-main');
assert.ok(card, 'Task thread must render a card that needs a person');
const key = card.closest('.msg').dataset.eid.replace('item:', '');
await click(w2, card);
assert.ok($('#right-tabs [data-tab="conversation"]').classList.contains('is-active'), 'the card opens the Conversation tab again');
card.dispatchEvent(new w2.MouseEvent('dblclick', { bubbles: true }));
await wait();
assert.equal(w2.location.hash, `#${task.id}/${key}`, 'the sub-thread opens with no tab=thread in the URL');

console.log('RIGHT DRAWER OK');
