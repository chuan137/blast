import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';
const dom = new JSDOM('<div id="c"></div>');
globalThis.window = dom.window; globalThis.document = dom.window.document;
for (const k of ['Node','Element','HTMLElement','Text','MouseEvent','Event']) globalThis[k] = dom.window[k];
const S = process.env.STATIC;
await import(S + '/app/index.js');   // sets window.blastUI (window here is the jsdom one)
const ui = globalThis.window.blastUI;
assert.ok(ui && ui.renderTasksList, 'blastUI.renderTasksList is registered');

const c = document.getElementById('c');
const calls = [];
const base = (rows, extra = {}) => ({ rows, empty: '', toggle: null, onSelect: id => calls.push(['select', id]),
  onToggleAll: v => calls.push(['all', v]), shortAge: ts => ts + 's', ...extra });
const row = (id, o = {}) => ({ id, number: 0, title: 'Title ' + id, tip: 'tip ' + id, dot: 'dot-x', active: false,
  alert: false, waitsTitle: '', runningTitle: '', last: 0, ...o });
const tick = () => new Promise(r => setTimeout(r, 0));

// 1. renders rows with all the badges
ui.renderTasksList(c, base([row('a', {number: 3, active: true, alert: true, waitsTitle: 'Waits for you: x', runningTitle: 'planner running', last: 42}), row('b')]));
await tick();
const items = c.querySelectorAll('.nav-item');
assert.equal(items.length, 2);
assert.ok(items[0].classList.contains('is-active') && !items[1].classList.contains('is-active'));
assert.equal(items[0].getAttribute('title'), 'tip a');
assert.equal(items[0].querySelector('.mono').textContent, 't3');
assert.equal(items[0].querySelector('.label').textContent, 'Title a');
const asides = [...items[0].querySelectorAll('.aside')].map(e => e.textContent);
assert.deepEqual(asides, ['t3', '!', '?', '●', '42s']);
assert.match(items[0].querySelector('[title="Process alert"]').getAttribute('style'), /var\(--accent-amber\)/);
assert.equal(items[1].querySelectorAll('.aside').length, 0);

// 2. click calls back with the id
items[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['select', 'b']);

// 3. a refresh reuses the DOM nodes (this is what keeps scroll/selection/hover alive)
ui.renderTasksList(c, base([row('a', {title: 'Renamed a', number: 3, last: 50}), row('b', {active: true})]));
await tick();
const after = c.querySelectorAll('.nav-item');
assert.equal(after[0], items[0], 'row a keeps its DOM node');
assert.equal(after[1], items[1], 'row b keeps its DOM node');
assert.equal(after[0].querySelector('.label').textContent, 'Renamed a');
assert.ok(after[1].classList.contains('is-active') && !after[0].classList.contains('is-active'));

// 4. reordering moves nodes instead of recreating them (keys work)
ui.renderTasksList(c, base([row('b', {active: true}), row('a', {title: 'Renamed a'})]));
await tick();
const re = c.querySelectorAll('.nav-item');
assert.equal(re[0], items[1]); assert.equal(re[1], items[0]);

// 5. show-all toggle
ui.renderTasksList(c, base([row('a')], { toggle: { label: 'Show all 12', showAll: true } }));
await tick();
const btn = c.querySelector('button');
assert.equal(btn.textContent.trim(), 'Show all 12');
btn.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(calls.pop(), ['all', true]);

// 6. empty state replaces the list; markup-looking titles are text, not HTML
ui.renderTasksList(c, base([], { empty: 'No matches' }));
await tick();
assert.equal(c.textContent.trim(), 'No matches');
ui.renderTasksList(c, base([row('x', { title: '<img src=x onerror=alert(1)>', tip: '"><b>' })]));
await tick();
assert.equal(c.querySelector('img'), null);
assert.equal(c.querySelector('.label').textContent, '<img src=x onerror=alert(1)>');
// --- files list
const fc = document.createElement('div');
const opened = [];
const frows = [{ key: 'refs/a.md', name: 'a.md', lines: 12, active: true }, { key: "refs/it's.md", name: "it's.md", lines: '', active: false }];
ui.renderFilesList(fc, { rows: frows, empty: '', onOpen: k => opened.push(k) });
await tick();
const fi = fc.querySelectorAll('.nav-item');
assert.equal(fi.length, 2);
assert.ok(fi[0].classList.contains('is-active') && !fi[1].classList.contains('is-active'));
assert.equal(fi[0].getAttribute('title'), 'refs/a.md');
assert.equal(fi[0].querySelector('.label').textContent, 'a.md');
assert.equal(fi[0].querySelector('.aside').textContent, '12');
assert.equal(fi[1].querySelector('.aside').textContent, '');
assert.ok(fi[0].querySelector('svg path').getAttribute('d').startsWith('M13.5'));
fi[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(opened, ["refs/it's.md"], 'a quote in a file name no longer breaks the click');
ui.renderFilesList(fc, { rows: frows.slice().reverse(), empty: '', onOpen() {} });
await tick();
assert.equal(fc.querySelectorAll('.nav-item')[0], fi[1], 'keyed reorder reuses nodes');
ui.renderFilesList(fc, { rows: [], empty: 'No files', onOpen() {} });
await tick();
assert.equal(fc.textContent.trim(), 'No files');
// --- timeline
const tc = document.createElement('div');
const jumped = [];
const groups = [{ title: 'Plan', count: 2, rows: [
  { id: 'e1', kind: 'report', headHtml: 'Did <b>it</b>', author: 'explorer' },
  { id: 'e2', kind: 'decider · stop', headHtml: '', author: '' }] }];
ui.renderTimeline(tc, { groups, onJump: id => jumped.push(id) });
await tick();
assert.equal(tc.querySelector('.tl-head b').textContent, 'Plan');
assert.equal(tc.querySelector('.tl-head span').textContent, '2 entries');
const trows = tc.querySelectorAll('.nav-item');
assert.equal(trows.length, 2);
assert.equal(trows[0].querySelector('.label').innerHTML, 'Did <b>it</b>', 'head is inline HTML');
assert.equal(trows[0].querySelector('.tl-kind').textContent, 'report');
assert.equal(trows[0].querySelector('.aside').textContent, 'explorer');
trows[1].dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(jumped, ['e2']);
ui.renderTimeline(tc, { groups: [{ ...groups[0], count: 1, rows: [{ ...groups[0].rows[0], author: 'x' }] }], onJump() {} });
await tick();
assert.equal(tc.querySelectorAll('.nav-item')[0], trows[0], 'timeline row keeps its node');
assert.equal(tc.querySelector('.tl-head span').textContent, '1 entry');
ui.renderTimeline(tc, { groups: [], onJump() {} });
await tick();
assert.equal(tc.innerHTML, '');

// --- audit
const ac = document.createElement('div');
const picked = [];
ui.renderAudit(ac, { stats: { tasks: 3, entries: 9 }, alerts: [], onSelect: t => picked.push(t) });
await tick();
assert.deepEqual([...ac.querySelectorAll('.num')].map(e => e.textContent), ['3', '9', '0']);
assert.equal(ac.querySelector('.num[style]'), null);
assert.equal(ac.querySelector('.audit-row'), null);
assert.match(ac.textContent, /None detected\./);
ui.renderAudit(ac, { stats: { tasks: 3, entries: 9 }, onSelect: t => picked.push(t),
  alerts: [{ task: 't_1', label: '<i>stalled</i>', severity: 'warning' }] });
await tick();
assert.equal(ac.querySelector('.num[style]').textContent, '1');
assert.equal(ac.querySelectorAll('.audit-row').length, 1);
assert.equal(ac.querySelector('.audit-row i'), null, 'labels are text, not HTML');
ac.querySelector('.audit-row button').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
assert.deepEqual(picked, ['t_1']);

// --- clear
ui.clear(ac);
assert.equal(ac.innerHTML, '');
ui.renderAudit(ac, { stats: { tasks: 1, entries: 1 }, alerts: [], onSelect() {} });
await tick();
assert.equal(ac.querySelectorAll('.num').length, 3, 'renders again after clear');
console.log('ALL OK');
process.exit(0);
