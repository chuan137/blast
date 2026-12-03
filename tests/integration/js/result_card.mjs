// One commit-style Result card for every resolved task (docs/design/step-outputs-and-diff.md, Result card):
// a planner --close and a RESOLVE_TASK (a person's, or blast's) draw the same .msg.is-result at the bottom of
// the storyline, in three parts: header (RESULT + status chips + time), summary, one compact footer (diff stat +
// the diff stat that opens the task diff, file links). N=0 and nothing to link renders no footer.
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
  const cards = stream.querySelectorAll('.msg.is-result');
  assert.equal(cards.length, 1, id + ': one Result card');
  const blocks = [...stream.children].filter(c => c.matches('article, .evt, .msg, .day-sep') || c.querySelector('article, .evt, .msg'));
  const last = blocks[blocks.length - 1];
  assert.ok(last === cards[0] || last.contains(cards[0]), id + ': the Result is the bottom of the storyline');
  assert.ok(text(cards[0].querySelector('.msg-title')), 'the Result has a title: its headline, or "Result"');
  return { card: cards[0], stream };
}

// ---- 1. planner --close with a reviewed diff ------------------------------------------------------------
{
  const w = await open('#t_close');
  const { card, stream } = result(w, 't_close');
  assert.ok(asked.some(u => /api\/diff\?.*task=t_close/.test(u) && !/item=/.test(u)), 'the viewed task fetches its total lazily');
  assert.ok(![...stream.querySelectorAll('.msg:not(.is-result)')].some(m => /cache now fits/.test(m.textContent)),
    'the close is not a second, plain message');
  const parts = [...card.querySelector('.msg-main').children].map(c => c.className.split(' ')[0]).filter(c => /^(msg-head|msg-title|msg-text|msg-attach)/.test(c));
  assert.deepEqual(parts, ['msg-head', 'msg-title', 'msg-attach'], 'header → headline (this close has no points) → attachments (the one footer)');
  assert.match(text(card.querySelector('.msg-main')), /Tree-pair diffs for every step/);
  assert.deepEqual([...card.querySelectorAll('.msg-head .msg-chip:not(.is-tag)')].map(text), ['review: pass', 'unmerged'], 'chips sit in the header');
  assert.ok(card.querySelector('.msg-head .msg-chip.is-review.is-pass'));
  assert.ok(card.querySelector('.msg-head .msg-time'), 'timestamp in the header');
  const foot = card.querySelector('.sr-foot');
  const stat = text(foot.querySelector('.sr-stat'));
  assert.match(stat, /±\s*3 files\s*blast\/t_close\s*\+50 −6/, 'compact stat reads the task total: ' + stat);
  assert.equal(foot.querySelector('.sr-review'), null, 'no separate Review changes button: the stat opens the diff');
  for (const gone of ['.sr-changes', '.sr-deliv', '.sr-file', '.sr-field', '.sr-handoff', '.sr-label', '.sr-more']) assert.equal(card.querySelector(gone), null, gone + ' is gone');
  assert.deepEqual([...foot.querySelectorAll('.file-link')].map(text), ['refs/t_close.32-handoff.md'], 'its own handoff, inline');
  assert.equal(card.querySelector('.msg-head .file-link'), null, 'no file links on the head');
  // the stat opens the task diff
  click(w, foot.querySelector('.sr-stat')); await settle();
  assert.equal(w.eval('rightTab'), 'changes');
  assert.equal(w.eval('CHANGES.t_close.source'), '', 'the task total');
  // the stat opens the whole task diff
  const calls = [], real = w.openDiff;
  w.openDiff = (src, path) => { calls.push([src, path]); real(src, path); };
  w.eval("CHANGES.t_close.source = 'impl'");
  click(w, w.document.querySelector('.msg.is-result .sr-stat')); await settle();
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
  assert.deepEqual(r.chips.map(c => c.label), ['review: pass']);
  assert.deepEqual(Object.keys(r).sort(), ['changes', 'chips', 'files']);
  const merged = L.resultParts({ ...t, merge: { commit: 'abcdef1234567', branch: 'blast/t_close' } }, null, [], 'RESOLVED');
  assert.deepEqual(merged.chips.map(c => c.label + (c.sha ? ' ' + c.sha : '')), ['review: pass', 'merged abcdef1']);
  assert.equal(merged.changes.state, 'merged');
}

// ---- 2. a person resolved a research task: no diff ----------------------------------------------------------
{
  const w = await open('#t_docs');
  const { card, stream } = result(w, 't_docs');
  assert.ok(![...stream.querySelectorAll('.msg:not(.is-result)')].some(m => /Go with ARC/.test(m.textContent)), 'RESOLVE_TASK is not a plain message');
  assert.match(text(card.querySelector('.msg-main')), /Go with ARC; the survey settles it/, 'the resolve text is the summary');
  assert.equal(card.querySelector('.sr-stat'), null, 'no diff stat without a diff');
  assert.equal(card.querySelector('.sr-review'), null, 'no "Review changes"');
  assert.ok(!/\+0/.test(card.textContent), 'no +0 −0');
  assert.equal(card.querySelector('.sr-field'), null, 'no findings stack');
  assert.deepEqual([...card.querySelectorAll('.sr-foot .file-link')].map(text), ['refs/t_docs.12-handoff.md'], 'the footer is just the doc links');
  assert.equal(card.querySelector('.sr-foot .msg-btn'), null);
}

// ---- 3. nothing but the words: the summary alone ------------------------------------------------------------
{
  const w = await open('#t_bare');
  const { card } = result(w, 't_bare');
  assert.match(text(card.querySelector('.msg-main')), /Already done upstream/);
  assert.equal(card.querySelectorAll('[class^="sr-"]').length, 0, 'N=0 and nothing to link: no footer, no chips');
}
// ---- 4. closed after a merge: the merge card stays, read-only, after the Result ----------------------------
{
  const t = state.tasks.find(x => x.id === 't_close');
  t.merge = { commit: 'abcdef1234567', branch: 'blast/t_close', base: 'main' };
  const live = { ...TOTAL };
  Object.assign(TOTAL, { source: 'commit', state: 'merged', commit: 'abcdef1234567', base: 'dev' });
  const w = await open('#t_close');
  const stream = w.document.querySelector('#view-thread .stream');
  assert.equal(stream.querySelectorAll('.msg.is-result').length, 1);
  const card = stream.querySelector('[data-changes-card="t_close"]');
  assert.ok(card, 'the merge card stays on a closed task');
  assert.match(text(card), /Merged into main/);
  assert.match(text(card), /abcdef1/);
  assert.ok(card.querySelector('[data-act="review"]'));
  for (const act of ['close', 'commit', 'merge']) assert.equal(card.querySelector(`[data-act="${act}"]`), null, 'read-only: no ' + act);
  assert.ok(stream.querySelector('.msg.is-result').compareDocumentPosition(card) & w.Node.DOCUMENT_POSITION_FOLLOWING, 'Result first');
  delete t.merge; Object.assign(TOTAL, live); delete TOTAL.base;
}
console.log('RESULT OK'); process.exit(0);
