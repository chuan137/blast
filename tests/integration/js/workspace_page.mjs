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
// A legacy browser preference must never hide work on a newly opened page.
blastUI.store.expand.set('buddy:only', true);
const appScript = [...htmlText.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((m) => m[1]).pop();
const body = htmlText.replace(/<script[\s\S]*?<\/script>/g, '').replace('</body>', () => '<script>' + appScript.replace(/<\/script>/g, '<\\/script>') + '</script></body>');
const json = (b) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(JSON.stringify(b))) });
let releaseAnswer;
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
        if (url === '/api/items/retry') {
          const item = state.tasks[0].items.find(i => i.key === b.item);
          Object.assign(item, { state: 'open', review_state: null });
        }
        if (b.question === 'what is left?') return new Promise(resolve => {
          releaseAnswer = () => resolve(json({ ...b, id: 'first', ts: 400, answer: 'Answered.' }));
        });
        return json(url === '/api/tasks/buddy' ? { ...b, id: 'chat-' + posts.length, ts: 400, kind: 'chat', question: b.question, answer: 'Answered.', proposals: [] } : {});
      }
      if (/api\/tasks\/buddy/.test(url)) return json({ turns: url.includes('task=t2') ? [] : turns, running: null });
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
assert.ok($('#view-thread [data-progress]'));

// Switch task while filtering. A task without Buddy history still shows its work.
const other = structuredClone(state.tasks[0]);
other.id = other.label = 't2';
other.number = 2;
state.tasks.push(other);
await w.loadLiveState(); await settle();
await click($('#item-dock [data-filter="buddy"]'));
w.selectTask('t2'); await settle();
assert.doesNotMatch($('#view-thread').textContent, /No entries yet/);
assert.ok($('#view-thread [data-progress]'));
w.selectTask('t1'); await settle();
assert.ok($('#view-thread [data-progress]'));
state.tasks.pop();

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
assert.equal($('#view-item [data-act="ask-buddy"]'), null);
await type($('#item-dock textarea'), 'reply draft');
await click($('#item-dock [data-recipient="buddy"]'));
assert.equal($('#item-dock textarea').value, '');
await type($('#item-dock textarea'), 'what is left?');
await click($('#item-dock [data-act="ask"]'));
const [url, asked] = posts.at(-1);
assert.equal(url, '/api/tasks/buddy');
assert.deepEqual([asked.question, asked.anchor_item, asked.target], ['what is left?', 'todos', { kind: 'item', item: 'todos' }]);
assert.ok(asked.conversation_id);
assert.equal($(here).dataset.topic, asked.conversation_id);
assert.equal($(here + ' .msg-title').textContent, asked.question);
assert.equal($(here + ' .is-buddy [role=status]').textContent, '思考中…');
assert.equal($('#item-dock textarea').value, '');
assert.doesNotMatch($('#item-dock').textContent, /what is left|thinking/);
releaseAnswer(); await settle();
assert.equal($(here + ' [role=status]'), null);
assert.equal($$(here + '[data-topic]').length, 1);
assert.match($(here).textContent, /Answered\./);
assert.equal($(here + ' textarea'), null);
await type($('#item-dock textarea'), 'why?');
await click($('#item-dock [data-act="ask"]'));
assert.equal(posts.at(-1)[1].conversation_id, asked.conversation_id);
assert.equal($$(here + '[data-topic]').length, 2);
assert.equal($$(here + ' [data-act="topic-reply"]').length, 0);
await click($('#item-dock [data-recipient="worker"]'));
assert.equal($('#item-dock textarea').value, 'reply draft');
w.closeItem(); await settle();
assert.doesNotMatch($('#view-thread').textContent, /Answered\./);
assert.equal($('#item-dock textarea').value, 'save for later');

// dispatch goes to the planner; the quick-add line to the to-dos
await type($('#item-dock textarea'), 'ship it');
await click($('#item-dock [data-recipient="dispatch"]'));
await click($('#item-dock [data-act="send"]'));
assert.deepEqual([posts.at(-1)[0], posts.pop()[1].text], ['/api/tasks/message', 'ship it']);
await click($('#item-dock [data-act="add-todo"]'));
await type($('#item-dock input[name="todo"]'), 'verify prod');
await click($('#item-dock .bd-add button'));
const added = posts.pop();
assert.deepEqual([added[0], added[1].todos], ['/api/tasks/todos', [{ text: 'verify prod' }]]);

// A blocked review on a role-less branch has its own action alongside replyable children.
state.tasks[0].items.push(
  { key: 'unify', role: null, title: 'Unify', state: 'blocked', review_state: 'human' },
  { key: 'core', role: 'implementer', parent: 'unify', title: 'Core', state: 'done' },
  { key: 'unify/review', role: 'reviewer', parent: 'unify', title: 'Review', state: 'staged' });
await w.loadLiveState(); await settle();
w.openItem('unify'); await settle();
const decision = selector => $('#view-item [data-review="unify"] ' + selector);
assert.equal($('#item-dock [data-act="retry"]'), null);
assert.match(decision('.review-heading').textContent, /待你决定/);
const count = posts.length;
await click(decision('[data-act=drop]'));
assert.match(decision('p').textContent, /确认放弃/);
await click(decision('[data-act=cancel]'));
await click(decision('.review-heading'));
assert.equal(decision('[data-act=retry]'), null);
w.closeItem(); await settle();
w.openItem('unify'); await settle();
await click($('#item-dock [data-recipient=buddy]'));
await type($('#item-dock textarea'), 'keep my chat draft');
await click(decision('[data-act=retry]'));
assert.ok(decision('[data-act=confirm]').disabled);
assert.equal(posts.length, count);
await type(decision('textarea'), 'Recheck the adapter');
await click(decision('.review-heading'));
await click(decision('.review-heading'));
assert.equal(decision('textarea').value, 'Recheck the adapter');
await click(decision('[data-act=confirm]'));
assert.equal($('#item-dock textarea').value, 'keep my chat draft');
assert.equal(decision('.review-heading'), null);
assert.deepEqual(posts.pop(), ['/api/items/retry', { project: 'demo', task: 't1', item: 'unify', author: 'human', note: 'Recheck the adapter' }]);
w.closeItem(); await settle();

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
