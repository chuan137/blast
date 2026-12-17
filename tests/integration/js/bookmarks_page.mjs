// The bookmark flow from the page itself: the title-bar filter, the folded groups, the context jump and the branch
// buttons. It loads dashboard.html in jsdom, as a reader would reach these controls. Driven by
// tests/integration/test_conversations_js.py (test_the_bookmark_flow_works_from_the_page).
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';
const S = process.env.STATIC;
const state = JSON.parse(fs.readFileSync(process.env.STATE, 'utf8'));
const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;
let last = null;
const realStream = blastUI.renderStream;
blastUI.renderStream = (c, p) => { last = { c, p }; realStream(c, p); };
const json = body => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
// The server's answer: the set of bookmarked turns, changed by each POST as the server would.
const saved = new Set();
const posts = [];
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '')
  .replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const stub = (url, opts = {}) => {
    const u = String(url);
    if (/api\/tasks\/bookmarks/.test(u)) {
      if ((opts.method || 'GET') === 'POST') {
        const b = JSON.parse(opts.body);
        posts.push(b);
        if (b.on) saved.add(b.turn_id); else saved.delete(b.turn_id);
        return json({ status: 'ok', bookmarked: !!b.on, count: saved.size });
      }
      if (u.includes('scope=project')) return json({ bookmarks: [
        { task: 't_other', turn: 'answer:b9', answer: 'Only this reply' },
        ...[...saved].map(turn => ({ task: 't_bm', turn })),
      ] });
      return json({ turns: [...saved], count: saved.size });
    }
    return /api\/projects/.test(u) ? json({ projects: [{ id: 'demo', name: 'demo' }] })
      : /api\/state/.test(u) ? json(state) : Promise.reject(new Error('unexpected fetch ' + u));
  };
const dom = new JSDOM(body, { url: 'http://localhost/?project=demo#t_bm', runScripts: 'dangerously', pretendToBeVisual: true,
  beforeParse(w) {
    globalThis.window = w; globalThis.document = w.document;
    for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
    w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
    w.EventSource = class { constructor() {} close() {} };
    w.fetch = stub;
    globalThis.fetch = stub;   // app modules call the global fetch
    w.console.error = (...a) => { console.error('[page error]', ...a); };
  } });
const w = dom.window;
w.blastUI = blastUI; Object.assign(w, blastUI.lib);
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setTimeout(r, 0)); };
for (let i = 0; i < 100 && !last; i++) await new Promise(r => setTimeout(r, 20));
await settle();
for (const k of Object.getOwnPropertyNames(w)) if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];

const failures = [];
const check = async (name, fn) => {
  try { await fn(); } catch (e) { failures.push(`- ${name}: ${String(e.message).split('\n')[0]}`); }
};
const thread = () => w.document.getElementById('view-thread');
const filterBtn = () => w.document.getElementById('bookmark-filter');
const turnBtn = (scope, t) => scope.querySelector(`[data-turn="${t}"] [data-act="bookmark"]`);
const pause = (ms = 50) => new Promise(r => setTimeout(r, ms));

// Wait for the page to finish drawing task t_bm (the URL names it).
assert.ok(last, 'the thread was rendered');
await check('the title-bar filter stays visible at zero and opens an empty state', async () => {
  assert.equal(w.eval('currentTaskId'), 't_bm');
  assert.ok(!filterBtn().classList.contains('hidden'), 'the filter is shown with no bookmarks yet');
  assert.equal(filterBtn().dataset.count, '0');
  filterBtn().click(); await settle();
  assert.equal(filterBtn().getAttribute('aria-pressed'), 'true');
  assert.ok(thread().querySelector('[data-empty="bookmarks"]'), 'empty state shown in filter mode');
  filterBtn().click(); await settle();
  assert.equal(filterBtn().getAttribute('aria-pressed'), 'false');
});

await check('bookmarking two planner turns in two work cards counts both', async () => {
  const pre = posts.length;
  const turnsSeen = [...new Set([...thread().querySelectorAll('[data-turn]')].map(e => e.dataset.turn))].join(',');
  turnBtn(thread(), 'planner:planner@a').click(); await settle();
  turnBtn(thread(), 'planner:planner@b').click(); await settle();
  assert.deepEqual(posts.slice(pre).map(p => [p.turn_id, p.on]),
    [['planner:planner@a', true], ['planner:planner@b', true]], 'posts: ' + JSON.stringify(posts.slice(pre)) + ' turns: ' + turnsSeen);
  assert.equal(filterBtn().dataset.count, '2');
});

await check('the filter keeps the work card between two bookmarked turns', async () => {
  filterBtn().click(); await settle();
  const seq = [...thread().querySelectorAll('[data-turn], [data-eid^="item:"]')]
    .map(e => e.dataset.turn ?? e.dataset.eid);
  const a = seq.indexOf('planner:planner@a'), b = seq.indexOf('planner:planner@b');
  assert.ok(a >= 0 && b > a, 'both turns, in order: ' + seq.join(' | '));
  assert.ok(seq.slice(a + 1, b).some(x => x.startsWith('item:')), 'a work card between them: ' + seq.join(' | '));
});

// Wait until a condition holds (routes and filter changes apply asynchronously).
const waitFor = async (pred, ms = 1500) => {
  for (let t = 0; t < ms; t += 20) { if (pred()) return true; await pause(20); }
  return pred();
};
const branchView = () => w.document.getElementById('view-item');
const branchTurn = () => branchView().querySelector('[data-turn="planner:planner@c"]');
const branchFold = () => branchTurn()?.closest('details.topic-history');

await check('a bookmarked branch turn is in the filter results, and its context opens the branch group', async () => {
  // bookmark the branch turn inside its branch, then go back to the main line
  w.location.hash = '#t_bm/audit';
  assert.ok(await waitFor(() => branchTurn()), 'the audit branch shows its turn');
  let mark = branchTurn().querySelector('[data-act="bookmark"]');
  if (mark.getAttribute('aria-pressed') !== 'true') { mark.click(); await settle(); }
  assert.ok(branchFold(), 'the branch turn sits in a folded group');
  assert.equal(branchFold().open, false, 'precondition: the group starts closed');
  w.location.hash = '#t_bm'; await settle();
  assert.ok(await waitFor(() => thread().querySelector('[data-turn]')), 'the main line is drawn');
  if (filterBtn().getAttribute('aria-pressed') !== 'true') { filterBtn().click(); await settle(); }
  const btn = thread().querySelector('[data-turn="planner:planner@c"] [data-act="bookmark-context"]');
  assert.ok(btn, 'the bookmarked branch turn is in the filter results, with its context button');

  const scrolled = [];
  const origScroll = w.Element.prototype.scrollIntoView;
  w.Element.prototype.scrollIntoView = function () { scrolled.push(this); };
  try {
    btn.click();
    assert.ok(await waitFor(() => w.location.hash === '#t_bm/audit'), 'the route opens the audit branch: ' + w.location.hash);
    await settle(); await pause();
    assert.equal(filterBtn().getAttribute('aria-pressed'), 'false', 'the filter is exited');
    assert.ok(branchTurn(), 'the branch turn is in the opened branch');
    assert.equal(branchFold().open, true, 'its group is opened');
    assert.ok(scrolled.some(el => el === branchTurn() || branchTurn().contains(el)), 'the turn is scrolled into view');
    assert.ok(scrolled.every(el => branchView().contains(el)), 'the scroll target is inside the branch view');
  } finally {
    w.Element.prototype.scrollIntoView = origScroll;
  }
});

await check('an opened group stays open after leaving the branch and coming back', async () => {
  w.location.hash = '#t_bm'; await settle(); await pause();
  w.location.hash = '#t_bm/audit';
  assert.ok(await waitFor(() => branchTurn()), 'the branch is drawn again');
  assert.equal(branchFold().open, true, 'the group is still open');
});

await check('a branch turn bookmark toggles at once and each click posts the reverse', async () => {
  const mark = () => branchTurn().querySelector('[data-act="bookmark"]');
  const pre = posts.length;
  mark().click(); await settle();
  assert.equal(mark().getAttribute('aria-pressed'), 'false', 'off at once');
  mark().click(); await settle();
  assert.equal(mark().getAttribute('aria-pressed'), 'true', 'on again at once');
  assert.deepEqual(posts.slice(pre).map(p => [p.turn_id, p.on]),
    [['planner:planner@c', false], ['planner:planner@c', true]], 'each click posts the new state');
});

await check('project page lists multiple tasks and opens the original branch', async () => {
  w.document.getElementById('bookmarks-btn').click();
  const entries = () => w.document.querySelectorAll('#view-bookmarks .saved-entry');
  assert.ok(await waitFor(() => entries().length === 4));
  assert.equal(w.location.hash, '#?view=bookmarks');
  assert.match(entries()[0].textContent, /Only this reply/);
  entries()[0].querySelectorAll('button')[1].click(); await settle();
  assert.equal(entries().length, 3);
  assert.equal(posts.at(-1).task, 't_other');
  entries()[2].querySelector('button').click();
  assert.ok(await waitFor(() => w.location.hash === '#t_bm/audit'));
});

if (failures.length) {
  console.error('BOOKMARK PAGE RED (missing behavior):\n' + failures.join('\n'));
  process.exitCode = 1;
} else console.log('BOOKMARKS PAGE OK');
process.exit(process.exitCode ?? 0);
