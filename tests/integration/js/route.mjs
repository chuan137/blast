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

const DIFF = { task: 't_plan', source: 'run', added: 4, deleted: 1, shared: false, items: [{ item: 'audit', title: 'Audit', files: 2, added: 4, deleted: 1 }],
  files: [{ path: 'calc.py', status: 'modified', binary: false, added: 3, deleted: 1, hunks: [{ header: '@@ -1 +1,3 @@', lines: [
    { type: 'del', text: 'a', old: 1, new: null }, { type: 'add', text: 'b', old: null, new: 1 }, { type: 'add', text: 'c', old: null, new: 2 }, { type: 'add', text: 'd', old: null, new: 3 }] }] },
  { path: 'docs/n.md', status: 'added', binary: false, added: 1, deleted: 0, hunks: [{ header: '@@ -0,0 +1 @@', lines: [{ type: 'add', text: 'n', old: null, new: 1 }] }] }] };
async function open(hash, width) {
  const dom = new JSDOM(body, { url: 'http://localhost/?project=demo' + hash, runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      globalThis.window = w; globalThis.document = w.document;
      for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
      w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.EventSource = class { close() {} };
      if (width) Object.defineProperty(w, 'innerWidth', { configurable: true, get: () => width });
      w.fetch = url => /api\/projects/.test(url) ? json({ projects: [{ id: 'demo', name: 'demo' }] })
        : /api\/state/.test(url) ? json(state)
        : /api\/diff/.test(url) ? json(/item=/.test(url) ? DIFF : { ...DIFF, source: 'none', files: [], added: 0, deleted: 0 }) : Promise.reject(new Error('unexpected fetch ' + url));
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
// openDiff: one route into the Changes tab. It opens a closed panel, widens it to a reading width, renders every
// file at once (no per-file click), focuses the named file and writes source + file into the URL; reload restores it.
w = await open('#t_plan', 1600);
if (w.eval('rightInspectorOpen')) { w.toggleRightInspector(); await settle(); }
assert.equal(w.eval('rightInspectorOpen'), false);
w.openDiff('audit', 'docs/n.md'); await settle(); await new Promise(r => setTimeout(r, 30)); await settle();
assert.equal(w.eval('rightInspectorOpen'), true, 'openDiff opens a closed panel');
assert.equal(w.eval('rightTab'), 'changes');
assert.ok(w.eval('panelPrefWidth') >= 640, 'the panel widens to a reading width');
assert.ok(parseInt(w.document.getElementById('right-inspector').style.width, 10) >= 640);
const rc = w.document.getElementById('right-changes');
assert.ok(!rc.classList.contains('hidden'));
assert.equal(rc.querySelectorAll('.dv-file').length, 2, 'all files render at once');
assert.equal(rc.querySelectorAll('.dv-jump-f').length, 2, 'with the file-jump strip');
assert.ok(rc.querySelector('.dv-fold-all') && rc.querySelector('.dv-wrap') && rc.querySelector('.dv-wide'), 'and the toggles');
assert.equal(w.location.hash, '#t_plan?tab=changes&diff=audit&file=docs%2Fn.md', 'the URL names the source and file');
// Wide reflects the panel's width: openDiff auto-widened it, so the button is on; a click returns to the
// standard width (and openDiff no longer widens it), another goes wide again
const wideBtn = () => w.document.querySelector('#right-changes .dv-wide');
assert.equal(wideBtn().getAttribute('aria-pressed'), 'true', 'auto-widened: Wide is on');
wideBtn().click(); await settle();
assert.equal(w.eval('panelPrefWidth'), 420, 'back to the standard width');
assert.equal(w.eval('diffWidth.wide'), false);
assert.equal(wideBtn().getAttribute('aria-pressed'), 'false', 'standard width: Wide is off');
w.openDiff('audit', 'calc.py'); await settle();
assert.equal(w.eval('panelPrefWidth'), 420, 'the chosen standard width sticks across openDiff');
wideBtn().click(); await settle();
assert.ok(w.eval('panelPrefWidth') >= 640 && w.eval('diffWidth.wide'), 'Wide again');
assert.equal(wideBtn().getAttribute('aria-pressed'), 'true');
wideBtn().click(); await settle();
assert.equal(w.eval('panelPrefWidth'), 420);
assert.equal(wideBtn().getAttribute('aria-pressed'), 'false');
// a reloaded URL restores the source and the tab
w = await open('#t_plan?tab=changes&diff=audit&file=calc.py', 1600); await new Promise(r => setTimeout(r, 30)); await settle();
assert.equal(w.eval('rightTab'), 'changes');
assert.equal(w.eval("CHANGES['t_plan'].source"), 'audit');
assert.equal(w.eval("CHANGES['t_plan'].focus.path"), 'calc.py');
assert.equal(w.document.querySelectorAll('#right-changes .dv-file').length, 2);
assert.ok(w.eval('panelPrefWidth') >= 640, 'a ?tab=changes URL widens the panel too');
// step navigation in the bar: on a step, "All changes" returns to the task total; ‹ › step through the sources
const q = s => w.document.querySelector('#right-changes ' + s);
assert.equal(q('.dv-src-next').title, 'Next diff: Task total', 'the last step cycles back to the total');
q('.dv-all').click(); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), '', 'All changes: the task total');
assert.equal(q('.dv-all'), null);
q('.dv-src-next').click(); await settle(); await new Promise(r => setTimeout(r, 30)); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), 'audit', '› goes to the first step');
assert.equal(w.location.hash, '#t_plan?tab=changes&diff=audit', 'and the URL follows (no file: the new source starts at its top)');
assert.equal(q('.dv-file-count').textContent, '1 / 2');
// entering the Changes tab from the tab row widens the panel; leaving it restores the earlier width
w = await open('#t_plan', 1600);
if (!w.eval('rightInspectorOpen')) { w.toggleRightInspector(); await settle(); }
const tabBtn = name => [...w.document.querySelectorAll('#right-tabs .rt-tab')].find(b => b.textContent.startsWith(name));
assert.equal(w.eval('rightTab'), 'timeline'); assert.equal(w.eval('panelPrefWidth'), 420);
tabBtn('Changes').click(); await settle();
assert.equal(w.eval('rightTab'), 'changes');
assert.ok(w.eval('panelPrefWidth') >= 640, 'the Changes tab widens the panel');
assert.ok(w.document.querySelector('#right-changes .dv-pick').options.length >= 2, 'the step picker is filled');
tabBtn('Timeline').click(); await settle();
assert.equal(w.eval('panelPrefWidth'), 420, 'leaving Changes restores the auto-widened panel');
tabBtn('Changes').click(); await settle();
assert.ok(w.eval('panelPrefWidth') >= 640);
// a width the reader chose (Wide, or the resizer) is kept when leaving the tab
w.document.querySelector('#right-changes .dv-wide').click(); await settle();
w.document.querySelector('#right-changes .dv-wide').click(); await settle();
const chosen = w.eval('panelPrefWidth');
assert.ok(chosen >= 640, 'Wide on again');
tabBtn('Files').click(); await settle();
assert.equal(w.eval('panelPrefWidth'), chosen, 'a chosen width survives leaving the tab');
console.log('ROUTE OK'); process.exit(0);
