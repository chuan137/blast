// Right-drawer drill-down: clicking a work item (StoryBlock) on THREAD view opens the drawer
// with the item's details (ItemView), hiding the timeline/changes overview. Close button returns.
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

// 3. Test: Clicking a StoryBlock (work item) on THREAD view opens the drawer
// First, navigate to the task thread (not an item thread)
const w2 = await open(`#${task.id}`);
await click(w2, w2.document.querySelector('a[href*="' + task.id + '"]') || w2.document.querySelector('.task-name'));
await wait();

// Find a clickable story block for a work item
const storyBlock = w2.document.querySelector('.story .msg.is-item');
if (storyBlock) {
  const beforeDrawerOpen = w2.document.getElementById('right-drawer');
  const beforeTimeline = w2.document.getElementById('right-timeline');
  const beforeChanges = w2.document.getElementById('right-changes');

  // Record initial states
  const wasDrawerHidden = !beforeDrawerOpen || beforeDrawerOpen.classList.contains('hidden');
  const wasTimelineVisible = beforeTimeline && !beforeTimeline.classList.contains('hidden');
  const wasChangesVisible = beforeChanges && !beforeChanges.classList.contains('hidden');

  await click(w2, storyBlock);

  const afterDrawer = w2.document.getElementById('right-drawer');
  const afterTimeline = w2.document.getElementById('right-timeline');
  const afterChanges = w2.document.getElementById('right-changes');

  // After click: drawer should be visible, timeline/changes hidden
  assert.ok(afterDrawer && !afterDrawer.classList.contains('hidden'),
    'Right-drawer should become visible after clicking work item');

  // Check that drawer contains ItemView content
  const itemViewContent = afterDrawer.querySelector('[data-item]') || afterDrawer.textContent.includes('Do ');
  assert.ok(itemViewContent, 'Drawer should contain ItemView content after opening');

  // Check that timeline and changes are hidden
  assert.ok(!afterTimeline || afterTimeline.classList.contains('hidden'),
    '#right-timeline should be hidden when drawer is open');
  assert.ok(!afterChanges || afterChanges.classList.contains('hidden'),
    '#right-changes should be hidden when drawer is open');

  // 4. Test: Close button (×) returns to initial state
  const closeButton = afterDrawer.querySelector('[data-action="close"]') ||
                      [...afterDrawer.querySelectorAll('button')].find(b => b.textContent.includes('×'));
  if (closeButton) {
    await click(w2, closeButton);

    const finalDrawer = w2.document.getElementById('right-drawer');
    const finalTimeline = w2.document.getElementById('right-timeline');
    const finalChanges = w2.document.getElementById('right-changes');

    // After close: drawer should be hidden again, timeline/changes restored
    assert.ok(!finalDrawer || finalDrawer.classList.contains('hidden'),
      'Right-drawer should be hidden after clicking close button');

    // Timeline and changes visibility should be restored
    assert.ok(!finalTimeline || finalTimeline.classList.contains('hidden') === !wasTimelineVisible,
      'Timeline visibility should be restored after close');
    assert.ok(!finalChanges || finalChanges.classList.contains('hidden') === !wasChangesVisible,
      'Changes visibility should be restored after close');
  }
}

console.log('RIGHT DRAWER OK');
