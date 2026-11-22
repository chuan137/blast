// One commit-style Result card for every resolved task (docs/design/step-outputs-and-diff.md, Result card):
// a planner --close and a RESOLVE_TASK (a person's, or blast's) draw the same .sb-result at the bottom of
// the storyline. Summary → Changes row + "Review all changes" → Deliverables → chips → handoff last; no
// Changes row (and no +0) without a diff; the bare summary when there is nothing else.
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
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0)); };

// the task total of t_close (/api/diff): one file more than its steps recorded, so the card shows the total's list
const file = (path, status, added, deleted) => ({ path, status, binary: false, added, deleted,
  hunks: [{ header: '@@ -1 +1 @@', lines: [{ type: 'add', text: 'x', old: null, new: 1 }] }] });
const TOTAL = { task: 't_close', source: 'worktree', state: 'active', branch: 'blast/t_close', commit: null, added: 50, deleted: 6, items: [],
  files: [file('blast/cache.py', 'modified', 30, 5), file('tests/test_cache.py', 'added', 12, 0), file('docs/cache.md', 'added', 8, 1)] };
const NONE = { source: 'none', files: [], added: 0, deleted: 0, items: [] };
const asked = [];
async function open(hash) {
  const dom = new JSDOM(body, { url: 'http://localhost/?project=demo' + hash, runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) {
      globalThis.window = w; globalThis.document = w.document;
      for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
      w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
      w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
      w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
      w.EventSource = class { close() {} };
      w.fetch = url => (asked.push(url), 0) || /api\/projects/.test(url) ? json({ projects: [{ id: 'demo', name: 'demo' }] })
        : /api\/state/.test(url) ? json(state)
        : /api\/diff/.test(url) ? json(/task=t_close/.test(url) && !/item=/.test(url) ? TOTAL : NONE)
        : Promise.reject(new Error('unexpected fetch ' + url));
      w.console.error = (...a) => { console.error('[page error]', ...a); };
    } });
  const w = dom.window;
  w.blastUI = blastUI; Object.assign(w, blastUI.lib);
  await settle(); await settle(); await settle();
  return w;
}
const click = (w, el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
const text = el => el.textContent.replace(/\s+/g, ' ').trim();
// the storyline's blocks, and the one Result card: the last of them
function result(w, id) {
  assert.equal(w.eval('currentTaskId'), id);
  const stream = w.document.querySelector('#view-thread .stream');
  const cards = stream.querySelectorAll('.sb-result');
  assert.equal(cards.length, 1, id + ': one Result card');
  const blocks = [...stream.children].filter(c => c.matches('article, .evt, .msg, .sb-sep, .day-sep') || c.querySelector('article, .evt, .msg'));
  const last = blocks[blocks.length - 1];
  assert.ok(last === cards[0] || last.contains(cards[0]), id + ': the Result is the bottom of the storyline');
  assert.equal(text(cards[0].querySelector('.sb-title')), 'Result');
  return { card: cards[0], stream };
}

// ---- 1. planner --close with a reviewed diff ------------------------------------------------------------
{
  const w = await open('#t_close');
  const { card, stream } = result(w, 't_close');
  assert.ok(asked.some(u => /api\/diff\?.*task=t_close/.test(u) && !/item=/.test(u)), 'the viewed task fetches its total lazily');
  assert.ok(!stream.querySelector('.msg') || ![...stream.querySelectorAll('.msg')].some(m => /cache now fits/.test(m.textContent)),
    'the close is not a second, plain message');
  const parts = [...card.children].map(c => c.className.split(' ')[0]).filter(c => /^(sb-out|sr-)/.test(c));
  assert.deepEqual(parts, ['sb-out', 'sr-changes', 'sr-deliv', 'sr-chips', 'sr-handoff'], 'summary → changes → deliverables → chips → handoff');
  assert.match(text(card.querySelector('.sb-out')), /Tree-pair diffs for every step/);
  const ch = text(card.querySelector('.sr-changes'));
  assert.match(ch, /\+50 −6 · 3 files · blast\/t_close · unmerged/, 'the Changes row reads the task total: ' + ch);
  // each stat is a whole segment (nowrap), so a narrow pane wraps between segments, never inside one
  assert.deepEqual([...card.querySelectorAll('.sr-changes .sr-stat > .sr-seg')].map(text), ['+50 −6', '· 3 files', '· blast/t_close', '· unmerged']);
  // Deliverables: the same files as the Changes tab at task scope, each an anchor into the task diff
  const files = [...card.querySelectorAll('.sr-deliv .sr-file')].map(b => b.dataset.path);
  assert.deepEqual(files, TOTAL.files.map(f => f.path));
  assert.equal(card.querySelector('.sr-deliv .file-link'), null, 'step handoffs stay out of Deliverables when there is a diff');
  const chips = [...card.querySelectorAll('.sr-chip')].map(text);
  assert.deepEqual(chips, ['review: pass']);
  assert.ok(card.querySelector('.sr-chip.is-review.is-pass'));
  assert.deepEqual([...card.querySelectorAll('.sr-handoff .file-link')].map(text), ['refs/t_close.32-handoff.md'], 'its own handoff, last');
  assert.equal(card.querySelector('.sb-head .sb-files'), null, 'no file icons on the head: the handoff is at the bottom');
  // a file anchor opens the task diff at that file
  click(w, card.querySelector('.sr-file[data-path="tests/test_cache.py"]')); await settle();
  assert.equal(w.eval('rightTab'), 'changes');
  assert.equal(w.eval('CHANGES.t_close.source'), '', 'the task total');
  assert.equal(w.eval('CHANGES.t_close.focus.path'), 'tests/test_cache.py');
  const tab = [...w.document.querySelectorAll('#right-panel-body .dv-file, .dv-file')].map(s => s.dataset.path);
  assert.deepEqual(tab, files, "Result's file list matches the Changes tab at task scope");
  // "Review all changes" opens the whole task diff
  const calls = [], real = w.openDiff;
  w.openDiff = (src, path) => { calls.push([src, path]); real(src, path); };
  w.eval("CHANGES.t_close.source = 'impl'");
  click(w, w.document.querySelector('.sb-result .sr-review')); await settle();
  assert.deepEqual(calls, [['', undefined]], 'openDiff(task total), no file');
  assert.equal(w.eval('CHANGES.t_close.source'), '');
}

// ---- 1b. while the total loads: the steps' recorded summaries ---------------------------------------------
{
  const L = blastUI.lib;
  const t = state.tasks.find(x => x.id === 't_close');
  const r = L.resultParts(t, null, [], 'RESOLVED');
  assert.equal(r.changes.files, '2 files');
  assert.equal(r.changes.added, 42); assert.equal(r.changes.deleted, 5); assert.equal(r.changes.branch, 'blast/t_close');
  assert.deepEqual(r.deliverables.map(d => d.path), ['blast/cache.py', 'tests/test_cache.py']);
  const merged = L.resultParts({ ...t, merge: { commit: 'abcdef1234567', branch: 'blast/t_close' } }, null, [], 'RESOLVED');
  assert.deepEqual(merged.chips.map(c => c.label + (c.sha ? ' ' + c.sha : '')), ['merged abcdef1', 'review: pass']);
  assert.equal(merged.changes.state, 'merged');
  const big = L.resultParts(t, { ...TOTAL, files: Array.from({ length: 11 }, (_, i) => file('f' + i + '.py', 'modified', 1, 0)) }, [], 'RESOLVED');
  assert.equal(big.deliverables.filter(d => d.kind === 'diff').length, L.RESULT_TOP_FILES);
  assert.equal(big.more, 11 - L.RESULT_TOP_FILES, 'the rest behind "+N more" (the task diff)');
}

// ---- 2. a person resolved a research task: no diff ----------------------------------------------------------
{
  const w = await open('#t_docs');
  const { card, stream } = result(w, 't_docs');
  assert.ok(![...stream.querySelectorAll('.msg')].some(m => /Go with ARC/.test(m.textContent)), 'RESOLVE_TASK is not a plain message');
  assert.match(text(card.querySelector('.sb-out')), /Go with ARC; the survey settles it/, 'the resolve text is the summary');
  assert.equal(card.querySelector('.sr-changes'), null, 'no Changes row without a diff');
  assert.equal(card.querySelector('.sr-review'), null, 'no "Review all changes"');
  assert.ok(!/\+0/.test(card.textContent), 'no +0 −0');
  const deliv = card.querySelector('.sr-deliv');
  assert.ok(deliv, 'Deliverables');
  const field = deliv.querySelector('.sr-field');
  assert.equal(text(field.querySelector('.sr-flabel')), 'Findings · proceed', 'the findings move up into Deliverables');
  assert.equal(text(field.querySelector('.sr-fval')), 'ARC 91% vs LRU 84% on the trace');
  assert.deepEqual([...field.children].map(c => c.className), ['sr-flabel', 'sr-fval'], 'a stacked mini-block: label, then the text');
  assert.equal(deliv.firstElementChild.className, 'sr-label', 'the heading above the list');
  assert.deepEqual([...deliv.querySelectorAll('.file-link')].map(text), ['refs/t_docs.12-handoff.md'], 'and the handoff doc');
  assert.equal(card.querySelector('.sr-handoff'), null, 'promoted, not repeated at the bottom');
  assert.equal(card.querySelector('.sr-chips'), null);
}

// ---- 3. nothing but the words: the summary alone ------------------------------------------------------------
{
  const w = await open('#t_bare');
  const { card } = result(w, 't_bare');
  assert.match(text(card.querySelector('.sb-out')), /Already done upstream/);
  assert.equal(card.querySelectorAll('[class^="sr-"]').length, 0, 'no Changes, Deliverables, chips or handoff');
}
console.log('RESULT OK'); process.exit(0);
