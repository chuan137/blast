// The URL names the view: #<task> and #<task>/<item> open on load and on Back; selecting writes the hash.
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
        : /api\/state/.test(url) ? json(state) : Promise.reject(new Error('unexpected fetch ' + url));
    } });
  const w = dom.window;
  w.blastUI = blastUI; Object.assign(w, blastUI.lib);
  await settle(); await settle();
  return w;
}

const ids = state.tasks.map(t => t.id);
const withItems = state.tasks.find(t => (t.items || []).length > 1);
const top = (await open('')).eval('currentTaskId');
const pick = ids.find(id => id !== top && id !== withItems.id) || ids.find(id => id !== top);

// a task in the hash opens on load, not the first of the list
let w = await open('#' + pick);
assert.equal(w.eval('currentTaskId'), pick, 'the hash task is selected on load');
assert.equal(w.eval('currentItemKey'), null);

// #<task>/<item> opens that item's thread
const it = withItems.items[0].key;
w = await open('#' + withItems.id + '/' + it);
assert.equal(w.eval('currentTaskId'), withItems.id);
assert.equal(w.eval('currentItemKey'), it, 'the item thread opens on load');

// an unknown task falls back to the first, and the URL says so
w = await open('#nope');
assert.equal(w.eval('currentTaskId'), top, 'unknown task: the first one');
assert.equal(w.location.hash, '#' + top);

// selecting writes the hash; Back returns to the earlier task
w = await open('');
assert.equal(w.location.hash, '#' + top, 'no hash: the shown task is written');
w.selectTask(pick); await settle();
assert.equal(w.location.hash, '#' + pick, 'selecting a task writes it');
w.history.back(); await new Promise(r => setTimeout(r, 50)); await settle();
assert.equal(w.eval('currentTaskId'), top, 'Back selects the earlier task');
w.history.forward(); await new Promise(r => setTimeout(r, 50)); await settle();
assert.equal(w.eval('currentTaskId'), pick, 'Forward selects it again');
w.location.hash = '#' + withItems.id + '/' + it; await settle();
assert.equal(w.eval('currentTaskId'), withItems.id, 'a hash change selects the task');
assert.equal(w.eval('currentItemKey'), it);
// the page and right-panel tab ride in the URL: reload restores them, switching tasks keeps them
w = await open('#' + pick + '?view=audit');
assert.equal(w.eval('currentViewMode'), 'AUDIT', 'view=audit opens the audit page');
assert.equal(w.location.hash, '#' + pick + '?view=audit');
w.selectTask(top); await settle();
assert.equal(w.location.hash, '#' + top + '?view=audit', 'switching tasks keeps the page');
w = await open('#' + pick + '?view=timeline&tab=files');
assert.equal(w.eval('currentViewMode'), 'TIMELINE');
assert.equal(w.eval('rightTab'), 'files', 'tab=files restores the right-panel tab');
w.switchViewMode('THREAD'); await settle();
assert.equal(w.location.hash, '#' + pick + '?tab=files', 'switching page rewrites the URL');
w.location.hash = '#' + pick + '?view=audit'; await settle();
assert.equal(w.eval('currentViewMode'), 'AUDIT', 'a hash change switches the page');
w = await open('#' + pick + '?view=settings');
assert.equal(w.eval('currentViewMode'), 'SETTINGS', 'view=settings opens the settings page');
assert.ok(!w.document.getElementById('view-settings').classList.contains('hidden'));
assert.ok(w.document.getElementById('view-audit').classList.contains('hidden'));
w = await open('#' + pick);
w.document.getElementById('settings-btn').click(); await settle();
assert.equal(w.location.hash, '#' + pick + '?view=settings', 'the gear opens the settings page and writes the URL');
console.log('ROUTE OK'); process.exit(0);
