// The served dashboard (JSDOM) against a running blast-server: what the CLI ticked shows in the Workspace and the
// Inbox, and ticks made there are stored. test_buddy_surfaces.py runs it and reads the board with `bb show`.
// env: STATIC, URL (the server), STEP ('tick' | 'finish' | 'finding' | 'dispatch' | 'phone').
import { JSDOM } from 'jsdom';
import assert from 'node:assert/strict';

const { STATIC, URL: BASE, STEP } = process.env;
const real = globalThis.fetch;
const served = (url, opts) => real(new URL(url, BASE), opts);
const htmlText = await (await served('/')).text();
globalThis.window = {};
await import(STATIC + '/app/index.js');
const blastUI = globalThis.window.blastUI;
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const dom = new JSDOM(body, { url: BASE + '/?project=p', runScripts: 'dangerously', pretendToBeVisual: true,
  beforeParse(w) {
    globalThis.window = w; globalThis.document = w.document;
    if (STEP === 'phone') Object.defineProperty(w, 'innerWidth', { value: 390 });
    for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
    w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
    w.EventSource = class { close() {} };
    w.fetch = served;
  } });
const w = dom.window;
w.blastUI = blastUI; Object.assign(w, blastUI.lib);
globalThis.fetch = served;
const sleep = () => new Promise((r) => setTimeout(r, 20));
const until = async (what, ok) => { for (let i = 0; i < 500; i++) { if (ok()) return; await sleep(); } assert.fail('never: ' + what); };
const $ = (s) => w.document.querySelector(s), $$ = (s) => [...w.document.querySelectorAll(s)];
const ticked = () => $$('#view-pinned .qc-check input').filter((i) => i.checked).map((i) => i.name);
const left = () => $$('#view-inbox [data-todo]').map((e) => e.dataset.todo);

await until('the page booted', () => typeof w.switchViewMode === 'function' && $$(STEP === 'phone' ? '#phone-home *' : '#view-thread *').length > 0);
for (const k of Object.getOwnPropertyNames(w)) if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
if (STEP === 'tick' || STEP === 'finish') await until('the pinned to-dos', () => !!$('#view-pinned [data-progress]'));

if (STEP === 'tick') {
  assert.deepEqual(ticked(), ['d'], 'the CLI tick shows in the Workspace');
  $('#view-pinned input[name="a"]').click();
  await until('a stored', () => ticked().includes('a') && $('#view-pinned [data-progress]').textContent === '2/4');

  w.switchViewMode('INBOX');
  await until('the Inbox lists only what is still unticked', () => left().join() === 'b,c');
  $('#view-inbox input[name="b"]').click();
  await until('b stored', () => left().join() === 'c');

  w.switchViewMode('THREAD');
  await until('b in the Workspace', () => ticked().includes('b'));
  const box = $('#item-dock textarea');
  box.value = 'what is left?'; box.dispatchEvent(new w.Event('input', { bubbles: true }));
  await sleep();
  $('#item-dock [data-act="ask"]').click();
  await until('the answer in the stream', () => /STUB-ANSWER/.test($('#view-thread').textContent));
  assert.match($('#view-thread').textContent, /what is left\?/);
} else if (STEP === 'phone') {
  const row = '#phone-home [data-col="waiting"] [data-kind="buddy"]';
  await until('the finding in Needs you', () => !!$(row));
  assert.match($(row).textContent, /Doc lags behind/);
  $(row + ' [data-act="dismiss"]').click();
  await until('the row is gone', () => !$(row));
} else if (STEP === 'dispatch') {
  await until('the proposal in the stream', () => !!$('#view-thread [data-act="dispatch"]'));
  $('#view-thread [data-act="dispatch"]').click();
  await until('dispatched', () => $('#view-thread [data-act="dispatch"]').textContent.includes('已派工'));
} else if (STEP === 'finding') {
  const row = '#view-inbox [data-kind="buddy"]';
  w.switchViewMode('INBOX');
  await until('the finding of the closed task in the Inbox', () => !!$(row));
  assert.equal($$(row).length, 1);
  assert.match($(row).textContent, /Doc lags behind/);
  assert.ok($(row + ' [data-act="dismiss"]'));
  $(row).click();
  await until('its card in the Workspace', () => !!$('#view-thread [data-finding]'));
  const card = $('#view-thread [data-finding]').closest('.msg');
  assert.match(card.textContent, /巡检/);
  assert.deepEqual([...card.querySelectorAll('button[data-act]')].map((b) => b.dataset.act).filter((a) => ['dispatch', 'todos', 'task', 'dismiss'].includes(a)), ['dismiss', 'task']);
  card.querySelector('[data-act="task"]').click();
  await until('the finding settled', () => !$('#view-thread [data-finding] [data-act="dismiss"]'));
  w.switchViewMode('INBOX');
  await until('the Inbox row is gone', () => !$(row));
} else {
  assert.deepEqual(ticked(), ['a', 'b', 'd']);
  w.switchViewMode('INBOX');
  await until('the inbox row', () => left().join() === 'c');
  $('#view-inbox input[name="c"]').click();
  await until('the to-do row is gone', () => !$('#view-inbox [data-kind="ask"]'));   // a git project then asks to merge
  w.switchViewMode('THREAD');
  await until('nothing pinned', () => !$('#view-pinned [data-progress]'));
}
console.log('SURFACES OK');
process.exit(0);
