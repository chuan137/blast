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
const director = withItems.items.find(item => item.role === 'planner');
w = await open('#' + withItems.id + '/' + director.key);
assert.equal(w.eval('currentItemKey'), null);
assert.equal(w.location.hash, '#' + withItems.id);
const it = withItems.items.find(item => item.role !== 'planner' && !item.parent).key;
w = await open('#' + withItems.id + '/' + it);
assert.equal(w.eval('currentTaskId'), withItems.id);
assert.equal(w.eval('currentItemKey'), it, 'the item thread opens on load');

// an unknown task falls back to the first, and the URL says so
w = await open('#nope');
assert.equal(w.eval('currentTaskId'), top, 'unknown task: the first one');
assert.equal(w.location.hash, '#' + top);

// Inbox is the bare desktop URL. Planning has its own reloadable route.
w = await open('');
const columns = view => [...w.document.querySelectorAll(`#${view} [data-col]`)].map(el => el.dataset.col);
const shortcut = key => w.document.body.dispatchEvent(new w.KeyboardEvent('keydown', { key, bubbles: true }));
assert.equal(w.location.hash, '');
assert.equal(w.eval('currentViewMode'), 'INBOX');
assert.deepEqual(columns('view-inbox'), ['running', 'waiting', 'done']);
w.document.getElementById('backlog-btn').click();
assert.equal(w.location.hash, '#?view=backlog');
assert.deepEqual(columns('view-backlog'), ['idea', 'design', 'ready']);
w = await open(w.location.hash);
assert.equal(w.eval('currentViewMode'), 'BACKLOG');
shortcut('m');
assert.equal(w.eval('currentViewMode'), 'INBOX');
w.selectTask(pick); await settle();
assert.equal(w.location.hash, '#' + pick, 'selecting a task from Inbox opens its thread');
w.history.back(); await new Promise(r => setTimeout(r, 50)); await settle();
assert.equal(w.eval('currentViewMode'), 'INBOX', 'Back returns to Inbox');
w.history.forward(); await new Promise(r => setTimeout(r, 50)); await settle();
assert.equal(w.eval('currentViewMode'), 'THREAD');
assert.equal(w.eval('currentTaskId'), pick, 'Forward selects the task again');
shortcut('p');
assert.equal(w.eval('currentViewMode'), 'THREAD', 'p no longer opens Plan / Design');
w = await open('#?view=inbox');
assert.equal(w.eval('currentViewMode'), 'INBOX', 'old Inbox links open the board');
w.location.hash = '#' + withItems.id + '/' + it; await settle();
assert.equal(w.eval('currentTaskId'), withItems.id, 'a hash change selects the task');
assert.equal(w.eval('currentItemKey'), it);
// The phone list uses the same Inbox sections and Back returns there from Plan / Design.
w = await open('', 390);
assert.deepEqual(columns('phone-inbox'), ['running', 'waiting', 'done']);
w.document.getElementById('backlog-btn').click();
assert.deepEqual(columns('view-backlog'), ['ready', 'design', 'idea']);
w.phoneBack(); await new Promise(r => setTimeout(r, 50)); await settle();
assert.equal(w.location.hash, '');
assert.ok(w.document.body.classList.contains('phone-list'));
const search = w.document.getElementById('search-input');
search.value = 'query';
w.handleSearch();
shortcut('m');
assert.deepEqual(columns('phone-inbox'), ['running', 'waiting', 'done'], 'm returns from phone search to Inbox');

// Timeline selection inspects a main-view item without changing its route; subviews still switch threads.
w = await open('#' + withItems.id);
const timelineRows = () => [...w.document.querySelectorAll('#right-timeline .rt-row[data-key]')];
const inspectable = timelineRows().filter(row => w.document.querySelector('#view-thread [data-eid="item:' + row.dataset.key + '"]'));
assert.ok(inspectable.length >= 2);
const inspectKey = inspectable[0].dataset.key, nextKey = inspectable[1].dataset.key;
w.Element.prototype.scrollIntoView = function () { w.scrolledItem = this.dataset.eid; };
inspectable[0].click(); await settle();
assert.equal(w.location.hash, '#' + withItems.id, 'inspecting keeps the main-view URL');
assert.equal(w.eval('currentItemKey'), null, 'inspection never opens a subthread');
assert.equal(w.eval('inspectedItemKey'), inspectKey);
assert.equal(w.document.querySelector('#view-thread .msg.is-inspected').dataset.eid, 'item:' + inspectKey);
assert.equal(w.scrolledItem, 'item:' + inspectKey);
w.document.body.classList.add('hide-logic');
assert.notEqual(w.getComputedStyle(w.document.querySelector('#view-thread .msg.is-inspected')).display, 'none', 'inspecting a worker shows its item');
assert.equal(w.document.querySelector('#right-timeline .rt-row.is-open').dataset.key, inspectKey);
w.renderActiveView(); await settle();
assert.equal(w.document.querySelector('#view-thread .msg.is-inspected').dataset.eid, 'item:' + inspectKey, 'refresh keeps the highlight');
timelineRows().find(row => row.dataset.key === nextKey).click(); await settle();
assert.equal(w.document.querySelectorAll('#view-thread .msg.is-inspected').length, 1);
assert.equal(w.document.querySelector('#view-thread .msg.is-inspected').dataset.eid, 'item:' + nextKey);
assert.notEqual(w.getComputedStyle(w.document.querySelector('#view-thread [data-eid="item:' + inspectKey + '"]')).display, 'none', 'worker items stay visible after inspecting another item');
w.openItem(inspectKey); await settle();
assert.equal(w.eval('currentItemKey'), inspectKey, 'the explicit title/thread action still opens the subview');
timelineRows().find(row => row.dataset.key === nextKey).click(); await settle();
assert.equal(w.eval('currentItemKey'), nextKey, 'a Timeline click in a subview switches subthreads');
w.closeItem(); await settle();
assert.equal(w.location.hash, '#' + withItems.id);
assert.equal(w.document.querySelector('#view-thread .msg.is-inspected').dataset.eid, 'item:' + nextKey);
const nested = w.eval('itemByKey(TASKS_DATA.find(t => t.id === currentTaskId), inspectedItemKey)');
const nestedParent = w.eval('itemByKey(TASKS_DATA.find(t => t.id === currentTaskId), ' + JSON.stringify(inspectKey) + ')');
const savedParent = nested.parent, savedForm = nested.output_form;
const savedParentRole = nestedParent.role;
nested.parent = inspectKey;
nestedParent.role = 'implementer';
nested.output_form = { fields: [{ name: 'tests', type: 'text', fill: 'agent' }, { name: 'test_stats', type: 'text', fill: 'agent', summary_of: 'tests' }], values: { tests: 'Nested tests are visible.' } };
w.renderActiveView(); await settle();
timelineRows().find(row => row.dataset.key === nextKey).click(); await settle();
assert.equal(w.eval('currentItemKey'), null);
assert.equal(w.document.querySelector('#view-thread .msg.is-inspected').dataset.eid, 'item:' + inspectKey, 'a nested item highlights its visible parent');
assert.equal(w.document.querySelector('#right-timeline .rt-field[data-field="tests"]').dataset.item, nextKey, 'the inspector still belongs to the selected child');
assert.match(w.document.querySelector('#right-timeline .rt-field[data-field="tests"] .rt-field-preview').textContent, /Nested tests are visible/);
assert.equal(w.scrolledItem, 'item:' + inspectKey);
nested.parent = savedParent; nested.output_form = savedForm;
nestedParent.role = savedParentRole;
w.selectTask(pick); await settle();
assert.equal(w.eval('inspectedItemKey'), null, 'task selection clears the inspected item');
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
assert.equal(w.document.querySelector('#center-bar #settings-title:not(.hidden)').textContent, 'Settings');
assert.ok(w.document.querySelector('#center-bar #task-bar-context.hidden'));
assert.equal(w.document.querySelector('#center-bar [aria-label="Close settings"]'), null);
w.document.body.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await settle();
assert.equal(w.eval('currentViewMode'), 'THREAD');
assert.ok(w.document.querySelector('#center-bar #settings-title.hidden'));
assert.ok(w.document.querySelector('#center-bar #task-bar-context:not(.hidden)'));
w = await open('#' + pick);
const inspector = w.document.getElementById('right-inspector');
if (inspector.classList.contains('hidden')) w.toggleRightInspector();
assert.ok(!inspector.classList.contains('hidden'));
w.document.getElementById('settings-btn').click(); await settle();
assert.equal(w.location.hash, '#' + pick + '?view=settings', 'the gear opens the settings page and writes the URL');
assert.ok(inspector.classList.contains('hidden'), 'Settings uses the file panel space');
w.document.body.dispatchEvent(new w.KeyboardEvent('keydown', { key: ']', bubbles: true }));
assert.ok(inspector.classList.contains('hidden'));
w.document.getElementById('settings-btn').click(); await settle();
assert.equal(w.location.hash, '#' + pick, 'clicking the gear again closes settings');
assert.ok(!inspector.classList.contains('hidden'), 'closing Settings restores the file panel');
w.document.getElementById('settings-btn').click(); await settle();
w.document.querySelector('#nav-view-tasks .task-row.is-active').click(); await settle();
assert.equal(w.eval('currentViewMode'), 'THREAD', 'selecting a task leaves Settings');
assert.equal(w.eval('currentTaskId'), pick);
assert.equal(w.location.hash, '#' + pick);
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
const tier2 = w.document.getElementById('inspector-sub-changes');
assert.equal(tier2.parentElement.id, 'inspector-sub', 'the diff nav row lives in Tier 2');
assert.equal(tier2.querySelector('.sub-count').textContent, '2 / 2', 'with the file counter on the focused file');
assert.equal(rc.querySelector('.sub-pick, .sub-count, .sub-more'), null, 'and not inside the diff view');
assert.ok(w.document.body.classList.contains('rt-on-changes'));
assert.equal(w.location.hash, '#t_plan?tab=changes&diff=audit&file=docs%2Fn.md', 'the URL names the source and file');
// Wide reflects the panel's width: openDiff auto-widened it, so the button is on; a click returns to the
// standard width (and openDiff no longer widens it), another goes wide again
const wideBtn = () => w.document.querySelector('#inspector-bar #inspector-wide-btn.icon-btn');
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
const q = s => w.document.querySelector('#inspector-sub-changes ' + s);
assert.equal(q('.sub-src-next').title, 'Next diff: Task total (.)', 'the last step cycles back to the total');
const q2 = s => w.document.querySelector('#inspector-sub-changes ' + s);
q2('.sub-all').click(); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), '', 'All changes: the task total');
assert.equal(q('.sub-all'), null);
q('.sub-src-next').click(); await settle(); await new Promise(r => setTimeout(r, 30)); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), 'audit', '› goes to the first step');
assert.equal(w.location.hash, '#t_plan?tab=changes&diff=audit', 'and the URL follows (no file: the new source starts at its top)');
assert.equal(q('.sub-count').textContent, '1 / 2');
// keys on the page: j k files, , . steps, Esc closes the diff's popover first; [ ] stay the panel toggles
const key = (k, target) => (target || w.document.body).dispatchEvent(new w.KeyboardEvent('keydown', { key: k, bubbles: true }));
key('j'); await settle();
assert.equal(q('.sub-count').textContent, '2 / 2', 'j: next file');
key('k'); await settle();
assert.equal(q('.sub-count').textContent, '1 / 2', 'k: previous file');
key('.'); await settle(); await new Promise(r => setTimeout(r, 30)); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), '', '.: next step (cycles to the total)');
key(','); await settle(); await new Promise(r => setTimeout(r, 30)); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), 'audit', ',: previous step');
q('.sub-pick select').focus(); key('j', q('.sub-pick select')); await settle();
assert.equal(q('.sub-count').textContent, '1 / 2', 'keys typed in a field are not the diff\'s');
q('.sub-count').click(); await settle();
assert.ok(q('.sub-jump'), 'n / N opens the file-jump popover');
key('Escape'); await settle();
assert.equal(q('.sub-jump'), null, 'Esc closes it');
assert.equal(w.eval('rightInspectorOpen'), true, 'and nothing else');
const sideOpen = w.eval('leftSidebarOpen');
key('['); await settle();
assert.equal(w.eval('leftSidebarOpen'), !sideOpen, '[ still toggles the sidebar');
key('['); await settle();
assert.equal(w.eval("CHANGES['t_plan'].source"), 'audit', '[ is no step key');
// entering the Changes tab from the tab row widens the panel; leaving it restores the earlier width
w = await open('#t_plan', 1600);
if (!w.eval('rightInspectorOpen')) { w.toggleRightInspector(); await settle(); }
const tabBtn = name => [...w.document.querySelectorAll('#right-tabs .rt-tab')].find(b => b.textContent.startsWith(name));
assert.equal(w.eval('rightTab'), 'timeline'); assert.equal(w.eval('panelPrefWidth'), 420);
// one state class per tab; Tier 1 is the same in every tab, Tier 2 holds the Files chrome (CSS hides it on Timeline)
const B = w.document.body.classList, rtClasses = () => ['rt-on-timeline', 'rt-on-files', 'rt-on-changes'].filter(c => B.contains(c));
const bar = w.document.getElementById('inspector-bar'), sub = w.document.getElementById('inspector-sub');
const barShape = () => [...bar.children].map(c => c.id || c.className).join(' ');
assert.deepEqual(rtClasses(), ['rt-on-timeline']);
assert.equal(w.document.getElementById('file-tabs').closest('#inspector-sub').id, 'inspector-sub', '#file-tabs is in Tier 2');
assert.equal(bar.querySelector('#file-tabs, #inspector-picker, #inspector-copy-btn, .sub-pick'), null, 'Tier 1 has no mode controls');
assert.ok(sub.querySelector('#inspector-sub-files #inspector-picker.icon-btn') && sub.querySelector('#inspector-sub-files #inspector-copy-btn.icon-btn'));
assert.equal(w.document.getElementById('inspector-sub-changes').childNodes.length, 0, 'no diff row on Timeline');
const shape = barShape();
assert.equal(shape, 'right-tabs inspector-wide-btn window-controls', 'Tier 1: tabs, Wide, window controls');
key('j'); assert.equal(w.eval('rightTab'), 'timeline', 'j outside Changes does nothing');
tabBtn('Changes').click(); await settle();
assert.equal(w.eval('rightTab'), 'changes');
assert.ok(w.eval('panelPrefWidth') >= 640, 'the Changes tab widens the panel');
assert.ok(w.document.querySelector('#inspector-sub-changes .sub-pick select').options.length >= 2, 'the step picker is filled');
assert.deepEqual(rtClasses(), ['rt-on-changes']); assert.equal(barShape(), shape, 'Tier 1 unchanged on Changes');
tabBtn('Files').click(); await settle();
assert.deepEqual(rtClasses(), ['rt-on-files']); assert.equal(barShape(), shape, 'and on Files');
assert.equal(w.document.getElementById('inspector-sub-changes').childNodes.length, 0, 'leaving Changes empties its row');
tabBtn('Changes').click(); await settle();
tabBtn('Timeline').click(); await settle();
assert.equal(w.eval('panelPrefWidth'), 420, 'leaving Changes restores the auto-widened panel');
tabBtn('Changes').click(); await settle();
assert.ok(w.eval('panelPrefWidth') >= 640);
// a width the reader chose (Wide, or the resizer) is kept when leaving the tab
wideBtn().click(); await settle();
wideBtn().click(); await settle();
const chosen = w.eval('panelPrefWidth');
assert.ok(chosen >= 640, 'Wide on again');
tabBtn('Files').click(); await settle();
assert.equal(w.eval('panelPrefWidth'), chosen, 'a chosen width survives leaving the tab');
assert.ok(wideBtn().classList.contains('is-active'), 'Wide shows on Files too');
wideBtn().click(); await settle();
assert.equal(w.eval('panelPrefWidth'), 420, 'and toggles the width from any tab');
assert.ok(!wideBtn().classList.contains('is-active'));
// a turn-based task: no tabs, no tab class, the Files chrome in Tier 2
const turn = state.tasks.find(t => !w.eval('isPlanTask')(t));
assert.ok(turn, 'the board has a turn-based task');
if (turn) {
  w.selectTask(turn.id); await settle();
  assert.deepEqual(rtClasses(), [], 'no rt-on-* class without the tabs');
  assert.ok(w.document.getElementById('right-tabs').classList.contains('hidden'));
  assert.ok(sub.querySelector('#file-tabs') && sub.querySelector('#inspector-picker'), 'Files chrome in Tier 2');
}
// a step below a root has no page: its URL is replaced by the root's (query kept) and its last card flashes
{
  const plan = state.tasks.find(t => t.id === 't_plan');
  const saved = { items: plan.items.slice(), entries: plan.turns[0].entries.slice() };
  const child = 'audit/review';
  plan.items.push({ key: child, title: 'Review the audit', role: 'reviewer', state: 'done', stored: 'done', parent: 'audit', by: 'audit', after: [] });
  for (const [n, word] of [[901, 'first'], [902, 'second']]) {
    plan.turns[0].entries.push({ id: 't1.' + n, seq: n, timestamp: 1760000900 + n, kind: 'msg', action: 'REPORT', author: 'r', item: child, summary: { title: word + ' pass', points: [] } });
  }
  const wait = () => new Promise(r => setTimeout(r, 60));
  const flashed = win => [...win.document.querySelectorAll('#view-item .flash')];
  const checkRedirected = (win, what) => {
    assert.equal(win.eval('currentItemKey'), 'audit', what + ': the root page');
    assert.equal(win.location.hash, '#t_plan/audit?tab=files', what + ': the URL names the root, query kept');
    const cards = [...win.document.querySelectorAll('#view-item [data-child="' + child + '"]')];
    assert.equal(cards.length, 2);
    assert.deepEqual(flashed(win), [cards[1]], what + ': the last card of the step flashes');
  };
  // on first load
  let v = await open('#t_plan/audit%2Freview?tab=files'); await wait();
  checkRedirected(v, 'load');
  // from a hash change: Back goes to where we were, without bouncing
  v = await open('#t_plan'); await wait();
  const depth = v.history.length;
  v.location.hash = '#t_plan/audit%2Freview?tab=files'; await settle(); await wait();
  checkRedirected(v, 'hashchange');
  assert.equal(v.history.length, depth + 1, 'the redirect adds no history entry');
  v.history.back(); await wait(); await settle();
  assert.equal(v.location.hash, '#t_plan');
  assert.equal(v.eval('currentItemKey'), null);
  // openItem writes the root's route at once
  v.openItem(child); await settle(); await wait();
  assert.equal(v.location.hash.split('?')[0], '#t_plan/audit');
  assert.match(flashed(v)[0].textContent, /second pass/i);
  assert.equal(v.document.querySelector('#item-dock [data-target]'), null, 'opening a step does not retarget the composer');
  plan.items = saved.items; plan.turns[0].entries = saved.entries;
}
console.log('ROUTE OK'); process.exit(0);
