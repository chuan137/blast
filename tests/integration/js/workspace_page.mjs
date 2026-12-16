// The page around the Task Buddy Workspace (dashboard.html): the to-dos in the thread, ticks from there
// and from the inbox, the dock that asks Buddy or dispatches to the planner, and the ? that tags it.
import { JSDOM } from 'jsdom';
import fs from 'node:fs';
import assert from 'node:assert/strict';

const S = process.env.STATIC;
const box = (name) => ({ name, type: 'boolean', label: 'Do ' + name, fill: 'input', required: true });
const values = {};
const state = { files: {}, tasks: [{ id: 't1', number: 1, label: 't1', title: 'Release', goal: 'ship', kind: 'plan', run: 'running', tags: [],
  constraints: [], refs: [], files: [], events: [], runs: [], blocked: [], waiting_on_person: ['todos'], director: 'planner',
  overview_section: 'waiting', inbox_completion: [],
  items: [{ key: 'todos', title: 'To-dos', role: 'human', state: 'waiting', stored: 'open', waits_for: 'answer', after: [], parent: null,
    attempts: 0, turns: 0, cost_usd: 0, yields: 0, form: { fields: [box('a'), box('b'), box('c')], values } }],
  turns: [{ entries: [{ id: 't1.1', seq: 1, timestamp: 100, kind: 'msg', action: 'ITEM', author: 'claude-planner', item: 'todos', key: 'todos', title: 'To-dos', role: 'human' },
    { id: 't1.2', seq: 2, timestamp: 300, kind: 'msg', action: 'CHECKPOINT', author: 'claude-planner', summary: { title: 'Later checkpoint', points: [] } }] }] }] };
const posts = [];
const turns = [{ id: 'b1', ts: 200, kind: 'chat', question: 'status?', answer: 'Between the two records.', proposals: [] }];

const htmlText = fs.readFileSync(S + '/dashboard.html', 'utf8');
globalThis.window = {};
await import(S + '/app/index.js');
const blastUI = globalThis.window.blastUI;
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });
const dom = new JSDOM(body, { url: 'http://localhost/?project=demo#t1', runScripts: 'dangerously', pretendToBeVisual: true,
  beforeParse(w) {
    globalThis.window = w; globalThis.document = w.document;
    for (const k of ['Node', 'Element', 'HTMLElement', 'Text', 'MouseEvent', 'Event']) globalThis[k] = w[k];
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
    w.Element.prototype.scrollTo = function () {}; w.Element.prototype.scrollIntoView = function () {};
    w.ResizeObserver = class { observe() {} disconnect() {} }; w.IntersectionObserver = class { observe() {} disconnect() {} };
    w.EventSource = class { constructor() {} close() {} };
    w.fetch = (url, opts) => {
      if (opts && opts.method === 'POST') {
        const b = JSON.parse(opts.body);
        posts.push([url, b]);
        if (url === '/api/items/check') { Object.assign(values, b.form); return json({ settled: false, form_values: values }); }
        return json(url === '/api/tasks/buddy' ? { ...b, id: 'chat-' + posts.length, ts: 400, kind: 'chat', question: b.question, answer: 'Answered.', proposals: [] } : {});
      }
      if (/api\/tasks\/buddy/.test(url)) return json({ turns, running: null });
      if (/api\/projects/.test(url)) return json({ projects: [{ id: 'demo', name: 'demo' }] });
      if (/api\/state/.test(url)) return json(state);
      return Promise.reject(new Error('unexpected fetch ' + url));
    };
  } });
const w = dom.window;
w.blastUI = blastUI; Object.assign(w, blastUI.lib);
globalThis.fetch = w.fetch;   // the modules run in this realm; in a browser it is the page's fetch
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setTimeout(r, 2)); };
await settle(); await settle();
for (const k of Object.getOwnPropertyNames(w)) if (!(k in globalThis) && ['function', 'object'].includes(typeof w[k])) globalThis[k] = w[k];
const $ = (s) => w.document.querySelector(s), $$ = (s) => [...w.document.querySelectorAll(s)];
const click = async (el) => { el.click(); await settle(); };
const type = async (el, v) => { el.value = v; el.dispatchEvent(new w.Event('input', { bubbles: true })); await settle(); };

// the actionable form appears once in the main thread
assert.equal($('#view-thread [data-progress]').textContent, '0/3');
assert.equal($$('input[name="a"]').length, 1, 'one copy of the form on the page');
assert.equal($('#view-pinned'), null);
assert.equal($('#side-btn'), null);

// Buddy's turn sits between the board's records by time, and the filter leaves only the turns
const text = $('#view-thread').textContent;
assert.ok(text.includes('Between the two records.') && text.indexOf('Between the two records.') < text.indexOf('Later checkpoint'), 'woven in by time');
await click($('#item-dock [data-filter="buddy"]'));
assert.doesNotMatch($('#view-thread').textContent, /Later checkpoint/);
assert.match($('#view-thread').textContent, /Between the two records/);
await click($('#item-dock [data-filter="all"]'));

// a tick posts at once, and the board read back holds it
await click($('#view-thread input[name="a"]'));
assert.deepEqual(posts.pop(), ['/api/items/check', { project: 'demo', author: 'human', task: 't1', item: 'todos', form: { a: true } }]);
assert.equal($('#view-thread [data-progress]').textContent, '1/3');

// The Inbox inbox ticks the same list in place.
await click($('#inbox-btn'));
await click($('#view-inbox .ib-todo input[name="b"]'));
assert.deepEqual(posts.pop()[1].form, { b: true });
assert.deepEqual($$('#view-inbox [data-todo]').map((e) => e.dataset.todo), ['c']);
w.selectTask('t1'); await settle();

// Ask from the checklist, then follow up without moving or touching the new-topic draft.
const here = '#view-item [data-about="todos"]';
assert.equal($('#view-thread [data-act="ask-buddy"]'), null);
await type($('#item-dock textarea'), 'save for later');
w.openItem('todos'); await settle();
await click($(here + ' [data-act="ask-buddy"]'));
await type($(here + ' textarea'), 'what is left?');
await click($(here + ' [data-act="ask"]'));
const [url, asked] = posts.at(-1);
assert.equal(url, '/api/tasks/buddy');
assert.deepEqual([asked.question, asked.anchor_item, asked.target], ['what is left?', 'todos', { kind: 'item', item: 'todos' }]);
assert.ok(asked.conversation_id);
assert.match($(here).textContent, /Answered\./);
assert.equal($(here + ' textarea'), null);
await click($(here + ' [data-act="ask-buddy"]'));
await type($(here + ' textarea'), 'why?');
await click($(here + ' [data-act="ask"]'));
assert.equal(posts.at(-1)[1].conversation_id, asked.conversation_id);
assert.equal($$(here + ' [data-topic]').length, 2);
assert.equal($$(here + ' [data-act="topic-reply"]').length, 0);
w.closeItem(); await settle();
assert.doesNotMatch($('#view-thread').textContent, /Answered\./);
assert.equal($('#item-dock textarea').value, 'save for later');

// dispatch goes to the planner; the quick-add line to the to-dos
await type($('#item-dock textarea'), 'ship it');
await click($('#item-dock [data-recipient="planner"]'));
await click($('#item-dock [data-act="send"]'));
assert.deepEqual([posts.at(-1)[0], posts.pop()[1].text], ['/api/tasks/message', 'ship it']);
await click($('#item-dock [data-act="add-todo"]'));
await type($('#item-dock input[name="todo"]'), 'verify prod');
await click($('#item-dock .bd-add button'));
const added = posts.pop();
assert.deepEqual([added[0], added[1].todos], ['/api/tasks/todos', [{ text: 'verify prod' }]]);

// one column: the list ticks the same to-dos, and what it opens still shows the checklist and the dock
const resize = async (width) => { w.innerWidth = width; w.dispatchEvent(new w.Event('resize')); await settle(); };
await resize(390);
assert.ok(w.document.body.classList.contains('is-phone'));
w.phoneUp(); await settle(); await settle();
assert.ok(w.document.body.classList.contains('phone-list'));
await click($('#phone-inbox .ib-todo input[name="c"]'));
assert.deepEqual(posts.pop()[1].form, { c: true });
await click($('#phone-inbox .ib-row'));
assert.ok(!w.document.body.classList.contains('phone-list'));
assert.ok($('#view-thread [data-progress]'));
assert.ok($('#item-dock textarea'));
w.toggleViewMenu(); await settle();
assert.ok(!$('#view-menu').classList.contains('hidden'));
w.phoneUp(); await settle();
console.log('WORKSPACE OK'); process.exit(0);
